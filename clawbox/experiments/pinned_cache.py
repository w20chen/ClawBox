"""Bounded, zero-copy retention of SSD page-cache pages on shared NUMA.

There is no tmpfs copy and no alternate restore manifest. Native MAP_PRIVATE
restores use the same inode/page-cache pages and retain ordinary CoW semantics.
"""
from __future__ import annotations

from collections import OrderedDict
import ctypes as C
import os
import time
from pathlib import Path
from threading import RLock

from .snapshot_cache import identity


class FileMapping:
    def __init__(self, path, offset, length, node):
        self.length, self.offset = length, offset
        self.path = Path(path)
        self.fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        stat = os.fstat(self.fd)
        self.identity = stat.st_dev, stat.st_ino
        self.lib = C.CDLL(None, use_errno=True)
        self.lib.mmap.argtypes = [C.c_void_p, C.c_size_t, C.c_int, C.c_int, C.c_int, C.c_longlong]
        self.lib.mmap.restype = C.c_void_p
        for name in ('mlock', 'munlock', 'munmap'):
            getattr(self.lib, name).argtypes = [C.c_void_p, C.c_size_t]
        self.lib.madvise.argtypes = [C.c_void_p, C.c_size_t, C.c_int]
        self.lib.mincore.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p]
        self.address = self.lib.mmap(None, length, 1, 1, self.fd, offset)  # READ, SHARED
        if self.address == C.c_void_p(-1).value:
            os.close(self.fd)
            raise OSError(C.get_errno(), 'read-only page-cache mmap failed')
        self.locked = False
        try:
            os.posix_fadvise(self.fd, offset, length, os.POSIX_FADV_RANDOM)
            if self.lib.madvise(self.address, length, 1):  # MADV_RANDOM
                raise OSError(C.get_errno(), 'MADV_RANDOM failed')
            self.resident_before = self.resident_bytes()
            if self.lib.mlock(self.address, length):
                raise OSError(C.get_errno(), 'mlock failed; use root/CAP_IPC_LOCK and sufficient memlock limit')
            self.locked = True
            self.page = os.sysconf('SC_PAGE_SIZE')
            self.pages = (C.c_void_p * (length // self.page))(
                *(self.address + i for i in range(0, length, self.page)))
            self.numa = C.CDLL('libnuma.so.1', use_errno=True)
            self.numa.numa_move_pages.argtypes = [C.c_int, C.c_ulong, C.c_void_p,
                                                C.c_void_p, C.c_void_p, C.c_int]
            status = (C.c_int * len(self.pages))()
            nodes = (C.c_int * len(self.pages))(*([node] * len(self.pages)))
            self._place_pages(nodes, status, node)
            self.node = node
            os.close(self.fd)
            self.fd = None  # the mapping retains the inode; no per-extent FD
        except BaseException:
            self.close()
            raise

    def _place_pages(self, nodes, status, node):
        # Page locks/writeback can briefly prevent migration. Always query the
        # final location: a failed move is harmless only if already on target.
        for attempt in range(3):
            result = self.numa.numa_move_pages(0, len(self.pages), self.pages, nodes, status, 4)
            moved = sorted(set(status))
            queried = self.numa.numa_move_pages(0, len(self.pages), self.pages, None, status, 0)
            if queried == 0 and all(value == node for value in status):
                return
            if attempt < 2 and result >= 0 and all(value >= 0 or value in {-16, -11} for value in moved):
                time.sleep(.01 * (attempt + 1))
                continue
            raise RuntimeError(f'cannot place pinned file pages on NUMA {node}: return={result}, '
                f'move_statuses={moved}, query_return={queried}, locations={sorted(set(status))}; '
                'require CAP_SYS_NICE and allowed cpuset.mems; busy pages may require a quiet host')

    def resident_bytes(self):
        page = os.sysconf('SC_PAGE_SIZE')
        bits = (C.c_ubyte * (self.length // page))()
        if self.lib.mincore(self.address, self.length, bits):
            raise OSError(C.get_errno(), 'mincore failed')
        return sum(value & 1 for value in bits) * page

    def close(self, *, discard=True):
        if self.locked:
            if self.lib.munlock(self.address, self.length):
                raise OSError(C.get_errno(), 'munlock failed')
            self.locked = False
        if self.lib.munmap(self.address, self.length):
            raise OSError(C.get_errno(), 'munmap failed')
        fd = self.fd
        if fd is None:
            try:
                fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
            except FileNotFoundError:
                return  # native GC already removed the unreferenced inode name
        try:
            # Advisory cleanup only. Other VMs may still map these pages.
            stat = os.fstat(fd)
            if discard and (stat.st_dev, stat.st_ino) == self.identity:
                os.posix_fadvise(fd, self.offset, self.length, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
            self.fd = None


class PinnedPageCache:
    def __init__(self, capacity, node, pool, *, max_mappings=4096, mapping_factory=FileMapping):
        if capacity <= 0:
            raise ValueError('pinned page cache needs a positive capacity')
        self.capacity, self.node, self.pool = capacity, node, pool
        self.factory = mapping_factory
        self.max_mappings = max_mappings
        self._lock = RLock()
        self._entries = OrderedDict()
        self.used = 0
        self.evicted = 0
        self.owner = 'pinned-page-cache'
        pool.reserve_cache(self.owner, capacity)

    def hold(self, item):
        source = {k: v for k, v in identity(item.path).items() if k in {'dev', 'ino', 'size'}}
        key = (source['dev'], source['ino'], item.offset, item.length)
        with self._lock:
            from .page_prefetch import _uncovered
            covered = []
            for previous, (stamp, mapping) in list(self._entries.items()):
                if previous[:2] != key[:2]:
                    continue
                if stamp != source:
                    self._drop(previous)
                    continue
                covered.append((mapping.offset, mapping.offset + mapping.length))
            missing = _uncovered(item.offset, item.offset + item.length, sorted(covered))
            if not missing:
                for previous in tuple(self._entries):
                    if previous[:2] == key[:2]:
                        self._entries.move_to_end(previous)
                return dict(hit=True, resident_before_bytes=item.length)
            if item.length > self.capacity:
                return None
            needed = sum(end - start for start, end in missing)
            while self._entries and (self.used + needed > self.capacity
                                     or len(self._entries) + len(missing) > self.max_mappings):
                self._drop(next(iter(self._entries)))
                covered = [(m.offset, m.offset + m.length) for k, (stamp, m) in self._entries.items()
                           if k[:2] == key[:2] and stamp == source]
                missing = _uncovered(item.offset, item.offset + item.length, sorted(covered))
                needed = sum(end - start for start, end in missing)
            # Unlocked but still resident SSD cache is part of physical shared
            # usage. Do not pretend advisory eviction freed it.
            if (self.pool.accounted_bytes > self.pool.capacity_bytes
                    or not self.pool.physical_cache_fits()):
                return None
            resident_before = item.length - needed
            for start, end in missing:
                mapped = self.factory(item.path, start, end - start, self.node)
                if {k: v for k, v in identity(item.path).items() if k in source} != source:
                    mapped.close()
                    raise RuntimeError('snapshot inode changed while pinning its hot pages')
                self._entries[(*key[:2], start, end - start)] = (source, mapped)
                self.used += end - start
                resident_before += mapped.resident_before
            return dict(hit=False, resident_before_bytes=resident_before)

    def _drop(self, key):
        _, mapped = self._entries[key]
        mapped.close()
        self.used -= mapped.length
        self.evicted += mapped.length
        del self._entries[key]

    def metrics(self):
        return dict(cache_capacity_bytes=self.capacity, cache_pinned_bytes=self.used,
                    cache_used_bytes=self.used, cache_evicted_bytes=self.evicted,
                    cache_blocks=len(self._entries), cache_max_mappings=self.max_mappings, cache_copied_bytes=0,
                    cache_backing='same_ssd_inode', cache_numa_node=self.node)

    def close(self):
        with self._lock:
            for key in tuple(self._entries):
                self._drop(key)
            self.pool.release_cache(self.owner)
