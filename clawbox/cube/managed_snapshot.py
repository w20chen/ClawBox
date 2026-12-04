"""One authoritative block store and decoded-page service for an experiment.

The native VMM faults immutable shmem mappings; this host-side service allocates
and places decoded pages outside the VM's LOCAL-only cpuset. No SSD RAM files are
mapped into the VMM. Ownership is by immutable object version, not a filename.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from array import array
import ctypes as C
from dataclasses import dataclass, asdict
import json
import hashlib
import os
from pathlib import Path
import socket
import socketserver
import struct
import subprocess
import traceback
from threading import Condition, RLock, Thread
import time
import uuid

BLOCK = 65536
ALIGN = 4096
REQUEST = struct.Struct('=QQi2048s2048sI')
RESPONSE = struct.Struct('=i508s')
CONFIG_PATH = Path('/run/clawbox-snapshot-store.json')


def reserve_local_budget(resources):
    """Carve out host-owned compressed memory from VM admission budgets."""
    reserve = resources.managed_snapshot.local_compressed_mib
    nodes = resources.compute_nodes
    total = reserve * max(1, len(nodes))
    updates = {}
    for name in ('pool_memory_budget_mib', 'local_memory_capacity_mib',
                 'local_memory_low_watermark_mib', 'local_memory_high_watermark_mib'):
        value = getattr(resources, name)
        if value is not None:
            if value <= total:
                raise ValueError('local_compressed_mib leaves no VM admission capacity')
            updates[name] = value-total
    if nodes:
        updated = []
        for node in nodes:
            fields = {name: getattr(node, name)-reserve for name in
                      ('memory_capacity_mib', 'low_watermark_mib', 'high_watermark_mib')}
            if min(fields.values()) <= 0:
                raise ValueError('local_compressed_mib exceeds a compute node budget')
            updated.append(node.model_copy(update=fields))
        updates['compute_nodes'] = tuple(updated)
    return resources.model_copy(update=updates)


def allocated(path):
    try:
        return os.stat(path).st_blocks * 512
    except FileNotFoundError:
        return 0


def atomic_json(path: Path, value):
    temporary = path.with_name(path.name + '.pending')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def source_key(path: Path):
    try:
        return os.getxattr(path, 'user.clawbox.object').decode('ascii')
    except OSError as exc:
        import errno
        if exc.errno != errno.ENODATA:
            raise
    stat = path.stat()
    return f'{stat.st_dev:x}-{stat.st_ino:x}-{stat.st_size:x}-{stat.st_mtime_ns//10**9:x}-{stat.st_mtime_ns%10**9:x}'


@lru_cache(maxsize=1)
def _numa_library():
    return C.CDLL('libnuma.so.1', use_errno=True)


@contextmanager
def bind_memory(node):
    """Per-thread allocation policy; never change a VM's CPU/memory placement."""
    if node is None or node < 0:
        yield
        return
    lib = _numa_library()
    mode = C.c_int()
    mask = (C.c_ulong * 16)()
    if lib.get_mempolicy(C.byref(mode), mask, 1024, None, 0):
        raise OSError(C.get_errno(), 'get_mempolicy')
    target = (C.c_ulong * 16)()
    target[node // 64] = 1 << (node % 64)
    if lib.set_mempolicy(2, target, 1024):
        raise OSError(C.get_errno(), f'cannot allocate snapshot memory on NUMA {node}')
    try:
        yield
    finally:
        if lib.set_mempolicy(mode, mask if mode.value else None, 1024 if mode.value else 0):
            raise OSError(C.get_errno(), 'restore allocation policy')


class NativeStore:
    def __init__(self, library):
        self.path = str(Path(library).resolve(strict=True))
        self.lib = C.CDLL(self.path, use_errno=True)
        self.lib.cb_store_error.restype = C.c_char_p
        self.lib.cb_store_pack.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
        self.lib.cb_store_repack.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
        self.lib.cb_store_copy.argtypes = [C.c_char_p, C.c_char_p]
        self.lib.cb_store_open.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
        self.lib.cb_store_open.restype = C.c_void_p
        self.lib.cb_store_fill.argtypes = [C.c_void_p, C.c_uint64, C.c_uint64]
        self.lib.cb_store_discard.argtypes = [C.c_void_p, C.c_uint64, C.c_uint64]
        self.lib.cb_store_close.argtypes = [C.c_void_p]
        self.lib.cb_store_direct_mapping.argtypes = [C.c_void_p]
        self.lib.cb_store_mapping_offset.argtypes = [C.c_void_p]
        self.lib.cb_store_mapping_offset.restype = C.c_uint64

    def check(self, result):
        if result != 0:
            raise RuntimeError(self.lib.cb_store_error().decode())

    def pack(self, source, destination, compress, node=-1):
        with bind_memory(node):
            self.check(self.lib.cb_store_pack(os.fsencode(source), os.fsencode(destination), compress))

    def repack(self, source, destination, compress, node=-1):
        with bind_memory(node):
            self.check(self.lib.cb_store_repack(os.fsencode(source), os.fsencode(destination), compress))

    @contextmanager
    def open(self, record):
        handle = self.lib.cb_store_open(os.fsencode(record.container), os.fsencode(record.cache), record.numa_node)
        if not handle:
            raise RuntimeError(self.lib.cb_store_error().decode())
        try:
            yield handle
        finally:
            self.lib.cb_store_close(handle)


@dataclass
class ObjectRecord:
    object_id: str
    container: str
    cache: str
    numa_node: int
    logical_bytes: int
    tier: str
    encoding: str
    source: str
    last_used: float = 0.0
    next_use: float | None = None
    owned: bool = False
    home_node: int | None = None
    encoded_cache: str | None = None
    persistent: bool = False


class _Server(socketserver.UnixStreamServer):
    request_queue_size = 4096

    def __init__(self, address, handler, workers=16):
        super().__init__(address, handler)
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='snapshot-fill')

    def process_request(self, request, address):
        self.executor.submit(self._serve_request, request, address)

    def _serve_request(self, request, address):
        try:
            self.finish_request(request, address)
        finally:
            self.shutdown_request(request)

    def server_close(self):
        super().server_close()
        self.executor.shutdown(wait=True)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        store = self.server.store
        try:
            self.request.settimeout(60)
            peer = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _pid, uid, _gid = struct.unpack('3i', peer)
            if uid != os.geteuid():
                raise PermissionError('snapshot page service requires the experiment owner UID')
            data = bytearray()
            while len(data) < REQUEST.size:
                chunk = self.request.recv(REQUEST.size - len(data))
                if not chunk:
                    return  # A dying client must not poison other VMs.
                data.extend(chunk)
            offset, length, node, container, cache, _ = REQUEST.unpack(data)
        except (OSError, ValueError, PermissionError):
            return
        try:
            store.fault(container.split(b'\0', 1)[0].decode(),
                cache.split(b'\0', 1)[0].decode(), node, offset, length, read_ahead=True)
            reply = RESPONSE.pack(0, b'')
        except Exception as exc:
            with store.lock:
                if store.error is None:
                    store.error = exc
                    store.emit(dict(event='snapshot_service_failed', error=str(exc),
                                    error_type=type(exc).__name__, traceback=traceback.format_exc()))
            reply = RESPONSE.pack(1, str(exc).encode()[:507])
        try:
            self.request.sendall(reply)
        except OSError:
            pass  # Data/load errors above remain fatal; disconnects do not.


class SnapshotStore:
    @classmethod
    def for_experiment(cls, resources, artifact_root, run_id, *, pool, emit):
        settings = resources.managed_snapshot
        if not (resources.warm_snapshot_root and resources.cold_snapshot_root
                and resources.warm_numa_node is not None and resources.warm_memory_capacity_mib >= 4):
            raise ValueError('managed snapshots require warm_snapshot_root on tmpfs, cold_snapshot_root on SSD, '
                             'warm_numa_node and warm_memory_capacity_mib >= 4; apply the host memory layout first')
        nodes = [n.numa_node for n in resources.compute_nodes] or [resources.local_numa_node]
        if None in nodes:
            raise ValueError('managed snapshots require explicit local NUMA placement')
        roots = [resources.warm_snapshot_root]
        if settings.local_compressed_mib:
            roots.append(settings.local_root)
        for root in roots:
            kind = subprocess.check_output(
                ['findmnt', '-n', '-o', 'FSTYPE', '--target', str(Path(root).resolve(strict=True))],
                text=True).strip()
            if kind != 'tmpfs':
                raise ValueError(f'snapshot memory root {root} must be tmpfs; configure/apply the host memory layout')
        cold_kind = subprocess.check_output(
            ['findmnt', '-n', '-o', 'FSTYPE', '--target', str(Path(resources.cold_snapshot_root).resolve(strict=True))],
            text=True).strip()
        if cold_kind in {'tmpfs', 'ramfs'}:
            raise ValueError('cold_snapshot_root must be disk backed, not a memory filesystem')
        if settings.template_cache_root:
            Path(settings.template_cache_root).mkdir(parents=True, exist_ok=True)
            kind = subprocess.check_output(['findmnt', '-n', '-o', 'FSTYPE', '--target', settings.template_cache_root], text=True).strip()
            if kind in {'tmpfs', 'ramfs'}:
                raise ValueError('template_cache_root must be disk backed')
        suffix = 'clawbox-pages-'+uuid.uuid4().hex
        result = cls(library=settings.library, root=Path(artifact_root)/suffix,
            shared_root=Path(resources.warm_snapshot_root)/suffix,
            cold_root=Path(resources.cold_snapshot_root)/suffix,
            shared_node=resources.warm_numa_node,
            capacity_bytes=resources.warm_memory_capacity_mib*1024**2,
            local_roots={node: Path(settings.local_root)/(suffix+'-node'+str(node)) for node in nodes}
                if settings.local_compressed_mib else {},
            local_capacity_bytes=settings.local_compressed_mib*1024**2,
            high=settings.shared_high, low=settings.shared_low, pool=pool, emit=emit,
            reclaim_rate=settings.reclaim_mib_per_second*1024**2,
            restore_rate=settings.ssd_restore_mib_per_second*1024**2,
            template_cache=Path(settings.template_cache_root or resources.cold_snapshot_root)/'template-blocks-v1',
            service_workers=settings.service_workers,
            read_ahead_bytes=settings.demand_read_ahead_kib*1024,
            reclaim_batch_bytes=settings.reclaim_batch_mib*1024**2)
        result.attach_tracker(resources.cubelet_storage_root, settings.access_sample_every,
                              settings.access_sample_pages, settings.access_max_windows)
        return result

    def __init__(self, *, library, root, shared_root, cold_root, shared_node,
                 capacity_bytes, pool=None, emit=lambda _: None, local_roots=None,
                 local_capacity_bytes=0, high=0.9, low=0.75,
                 reclaim_rate=1024*1024**2, restore_rate=512*1024**2,
                 template_cache=None, service_workers=16, read_ahead_bytes=1024*1024,
                 reclaim_batch_bytes=16*1024**2):
        self.native = NativeStore(library)
        self.root, self.shared, self.cold = map(Path, (root, shared_root, cold_root))
        self.registry = self.root / 'objects'
        for path in (self.registry, self.shared, self.cold):
            path.mkdir(parents=True, exist_ok=False)
        self.shared_node, self.capacity, self.pool = shared_node, capacity_bytes, pool
        self.local_roots = {int(node): Path(path) for node, path in (local_roots or {}).items()}
        for path in self.local_roots.values():
            path.mkdir(parents=True, exist_ok=False)
        self.emit = emit
        self.lock = RLock()
        self.changed = Condition(self.lock)
        self.registration_lock = RLock()
        self.object_locks = {}
        self.by_cache = {}
        self.ready_fds = {}
        self.protected = {}
        self.recency = {}
        self.templates = {}
        self.template_cache = Path(template_cache) if template_cache else None
        if self.template_cache:
            self.template_cache.mkdir(parents=True, exist_ok=True)
        self.service_workers = service_workers
        self.read_ahead_bytes = read_ahead_bytes
        self.reclaim_batch_bytes = reclaim_batch_bytes
        self.reclaiming = False
        self.reclaims_inflight = 0
        self.decoded_allocations = {}
        self.records: dict[str, ObjectRecord] = {}
        self.handles = OrderedDict()
        self.charges: dict[str, int] = {}
        self.pending = 0
        # Serialized codec work retains this headroom even when live borrowing
        # consumes the rest, so SSD demotion can always make progress.
        self.workspace = min(16*1024**2 + service_workers*2*BLOCK, capacity_bytes//4)
        self.service_workers = min(service_workers, max(1, self.workspace//(4*BLOCK)))
        if self.workspace < 4*BLOCK:
            raise ValueError('shared snapshot capacity must be at least 4 MiB')
        if pool is not None:
            pool.set_managed_store_charge(self.workspace)
            pool.managed_store_reclaim = self.reclaim_for_borrow
        self.local_capacity = local_capacity_bytes
        self.high, self.low = high, low
        self.reclaim_rate, self.restore_rate = reclaim_rate, restore_rate
        if not 0 < low < high < 1:
            raise ValueError('snapshot watermarks require 0 < low < high < 1')
        self.owners = {}
        self.forecasts = {}
        self.error = None
        self.server = None
        self.thread = None
        self.guard = None
        self.fault_requests = self.decoded_bytes = 0
        self.fault_seconds = 0.0
        self.last_report = 0.0
        # Unix socket paths have a small kernel limit; use a unique /run name.
        self.socket = Path('/run') / ('cb-pages-' + uuid.uuid4().hex[:16] + '.sock')
        import psutil
        atomic_json(self.root/'store.json', dict(
            owner=dict(pid=os.getpid(), create_time=psutil.Process().create_time()),
            socket=str(self.socket), directories=[str(p.resolve()) for p in
                (self.shared, self.cold, *self.local_roots.values())]))

    @property
    def used(self):
        return self.workspace + sum(self.charges.values())

    def _charge(self, record):
        decoded = allocated(record.cache)
        self.decoded_allocations[record.object_id] = decoded
        total = decoded + allocated(record.cache + '.ready')
        if record.encoded_cache and record.tier == 'shared_compressed':
            total += allocated(record.encoded_cache)
        if record.object_id in self.handles:
            total += self.metadata_bytes(record.logical_bytes)
        total += len(self.recency.get(record.object_id, ())) * 8
        return total

    def _drop_handle(self, record):
        handle = self.handles.pop(record.object_id, None)
        if handle is not None:
            self.native.lib.cb_store_close(handle)
            self._update(record)

    def _update(self, record):
        self.charges[record.object_id] = self._charge(record)
        if self.pool is not None:
            self.pool.set_managed_store_charge(self.used + self.pending)

    def _reserve(self, amount):
        deadline = time.monotonic()+60
        while True:
            progress = self.make_room(amount)
            with self.lock:
                if self.headroom() >= amount:
                    if self.pool is not None:
                        self.pool.set_managed_store_charge(self.used+self.pending+amount)
                    self.pending += amount
                    return
                if progress:
                    continue
                if (not self.pending and not self.reclaims_inflight) or time.monotonic() >= deadline:
                    raise RuntimeError('snapshot cache cannot reclaim enough space; metadata and external occupancy exceed the shared budget')
                self.changed.wait(timeout=.05)

    def _release(self, amount):
        self.pending -= amount
        if self.pool is not None:
            self.pool.set_managed_store_charge(self.used + self.pending)
        self.changed.notify_all()

    def start(self, config_path=CONFIG_PATH):
        import fcntl
        self.guard = open('/run/clawbox-snapshot-store.lock', 'a')
        try:
            fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if config_path.exists():
                raise RuntimeError(f'previous snapshot service configuration exists: {config_path}; verify old VMs are stopped before cleanup')
            self.server = _Server(str(self.socket), _Handler, self.service_workers)
            self.server.store = self
            os.chmod(self.socket, 0o600)
            self.thread = Thread(target=self.server.serve_forever, name='snapshot-page-service', daemon=True)
            self.thread.start()
            atomic_json(config_path, dict(library=self.native.path, registry=str(self.registry.resolve()), socket=str(self.socket)))
            self.config_path = config_path
        except BaseException:
            if self.server is not None:
                if self.thread is not None and self.thread.is_alive():
                    self.server.shutdown();self.thread.join()
                self.server.server_close()
                self.server = None
                self.socket.unlink(missing_ok=True)
            self.guard.close()
            self.guard = None
            raise

    def register(self, source, *, tier=None, owned=False, home_node=None, next_use=None):
        """Commit the new immutable representation before punching owned staging data."""
        path = Path(source)
        with self.registration_lock:
            key = source_key(path)
            if key in self.records:
                return self.records[key]
            stat = path.stat()
            if not stat.st_size or stat.st_size % ALIGN:
                raise ValueError('RAM object must be nonempty and 4 KiB aligned')
            if 2*self.metadata_bytes(stat.st_size)+3*BLOCK > self.workspace:
                raise ValueError('snapshot index exceeds reserved codec workspace; increase shared capacity')
            key = uuid.uuid4().hex if owned else key
            # Immutable SSD backing is independent of the evictable DRAM
            # representation, including while VMs still map decoded pages.
            persistent = not owned and self.template_cache is not None
            if persistent:
                identity = dict(format='CBSNAP01-zstd-1', source=str(path.resolve()),
                    device=stat.st_dev, inode=stat.st_ino, size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns, ctime_ns=stat.st_ctime_ns)
                cache_key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
                target = self.template_cache/(cache_key+'.pack')
            else:
                target = self.cold/(key+'.pack')
            reused = target.exists()
            if persistent:
                import fcntl
                with (self.template_cache/(cache_key+'.lock')).open('a') as guard:
                    fcntl.flock(guard, fcntl.LOCK_EX)
                    reused = target.exists()
                    if not reused:
                        temporary = target.with_name(target.name+'.'+uuid.uuid4().hex+'.pending')
                        self.native.pack(path, temporary, True, self.shared_node)
                        after = path.stat()
                        if any(getattr(after, field) != getattr(stat, field) for field in
                               ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')):
                            temporary.unlink()
                            raise RuntimeError('immutable template changed during conversion')
                        os.replace(temporary, target)
            else:
                self.native.pack(path, target, True, self.shared_node)
            count = (stat.st_size+BLOCK-1)//BLOCK
            reservation = self.metadata_bytes(stat.st_size) + count*8 + ALIGN + ((count+ALIGN-1)//ALIGN)*ALIGN
            self._reserve(reservation)
            try:
                record = ObjectRecord(key, str(target.resolve()), str((self.shared/(key+'.pages')).resolve()),
                    self.shared_node, stat.st_size, 'ssd', 'zstd', str(path.resolve()),
                    time.monotonic(), next_use, owned, home_node, persistent=persistent)
                Path(record.cache+'.lease').touch()
                (self.registry/(key+'.lease')).touch()
                # Establish the ready bitmap on the shared node before any
                # VMM (whose allocation policy is local-only) opens it.
                with bind_memory(self.shared_node):
                    recency = array('d', [0.])*count
                    handle = self.native.lib.cb_store_open(os.fsencode(record.container), os.fsencode(record.cache), self.shared_node)
                    if not handle:
                        raise RuntimeError(self.native.lib.cb_store_error().decode())
                atomic_json(self.registry/(key+'.json'), asdict(record))
                if owned:
                    os.setxattr(path, 'user.clawbox.object', key.encode())
                    lib = C.CDLL(None, use_errno=True)
                    lib.fallocate.argtypes = [C.c_int, C.c_int, C.c_longlong, C.c_longlong]
                    with path.open('r+b', buffering=0) as source_stream:
                        if lib.fallocate(source_stream.fileno(), 3, 0, stat.st_size):
                            raise OSError(C.get_errno(), 'release committed raw staging pages')
                with self.lock:
                    self.records[key] = record
                    self.object_locks[key] = RLock()
                    self.by_cache[record.cache] = record
                    self.recency[key] = recency
                    self.handles[key] = handle
                    self.ready_fds[key] = os.open(record.cache+'.ready', os.O_RDONLY | os.O_CLOEXEC)
                    self.charges[key] = self._charge(record)
            finally:
                with self.lock:
                    self._release(reservation)
            self.emit(dict(event='snapshot_object_committed', **asdict(record), shared_bytes=self.charges[key],
                           reused_conversion=reused))
            if tier and tier != 'ssd':
                if not self.transition(record, tier):
                    raise RuntimeError('requested snapshot tier does not fit its memory budget')
            elif owned and tier is None:
                self._admit_compressed(record)
            return record

    @staticmethod
    def metadata_bytes(size):
        return ALIGN + ((size+BLOCK-1)//BLOCK*24+ALIGN-1)//ALIGN*ALIGN

    def headroom(self):
        available = self.capacity-self.used-self.pending
        if self.pool is not None:
            available = min(available, self.pool.capacity_bytes-self.pool.accounted_bytes)
        return max(0, available)

    def _admit_compressed(self, record, *, allow_shared=True):
        size = allocated(record.container)
        if allow_shared and size + 3*BLOCK + self.metadata_bytes(record.logical_bytes) < self.headroom() - int(self.capacity*(1-self.high)):
            self.transition(record, 'shared_compressed')
        elif record.home_node in self.local_roots:
            local_used = sum(allocated(r.encoded_cache) for r in self.records.values()
                             if r.tier == 'local_compressed' and r.home_node == record.home_node)
            if local_used + size + self.workspace < self.local_capacity:
                self.transition(record, 'local_compressed')

    def transition(self, record, tier, *, discard_decoded=True):
        """Move only expendable encoded replicas; VM backing identity is stable."""
        if tier not in {'ssd', 'shared_raw', 'shared_compressed', 'local_compressed'}:
            raise ValueError('unknown snapshot tier')
        if tier == 'shared_raw':
            with self.lock:
                if record.logical_bytes > self.headroom():
                    return False
            self.fault(record.container, record.cache, record.numa_node, 0, record.logical_bytes)
        with self.lock:
            if any(item[0] == record.object_id for item in self.protected.values()):
                return False
            guard = self.object_locks[record.object_id]
            if not guard.acquire(blocking=False):
                return False
            try:
                old_tier = record.tier
                if tier == 'ssd' and discard_decoded:
                    self._discard(record, 0, record.logical_bytes)
                if record.encoded_cache:
                    self._replace_handle(record, record.container)
                    Path(record.encoded_cache).unlink()
                    record.encoded_cache = None
                    record.tier = 'ssd'
                    self._update(record)
                    atomic_json(self.registry/(record.object_id+'.json'), asdict(record))
                if tier in {'shared_compressed', 'local_compressed'}:
                    size = allocated(record.container)
                    if tier == 'shared_compressed':
                        if size > self.headroom():
                            return False
                        target_root, node = self.shared, self.shared_node
                    else:
                        if record.home_node not in self.local_roots:
                            return False
                        local_used = sum(allocated(r.encoded_cache) for r in self.records.values()
                            if r.encoded_cache and r.tier == tier and r.home_node == record.home_node)
                        if local_used + size + self.workspace > self.local_capacity:
                            return False
                        target_root, node = self.local_roots[record.home_node], record.home_node
                    target = target_root/(record.object_id+'.encoded.pack')
                    with bind_memory(node):
                        self.native.check(self.native.lib.cb_store_copy(os.fsencode(record.container), os.fsencode(target)))
                    record.encoded_cache = str(target)
                    self._replace_handle(record, record.encoded_cache)
                record.tier = tier
                self._update(record)
                atomic_json(self.registry/(record.object_id+'.json'), asdict(record))
                self.emit(dict(event='snapshot_object_tier_changed', object_id=record.object_id,
                               tier_from=old_tier, tier_to=tier, shared_bytes=self.used))
                return True
            finally:
                guard.release()

    def _replace_handle(self, record, source):
        # Caller excludes fills/reclamation for this object. VMMs keep their
        # immutable SSD descriptor and do not open the encoded replica.
        with bind_memory(self.shared_node):
            handle = self.native.lib.cb_store_open(os.fsencode(source), os.fsencode(record.cache), self.shared_node)
        if not handle:
            raise RuntimeError(self.native.lib.cb_store_error().decode())
        old = self.handles.pop(record.object_id, None)
        if old is not None:
            self.native.lib.cb_store_close(old)
        self.handles[record.object_id] = handle

    def _discard(self, record, offset, length):
        before = allocated(record.cache)
        self.native.check(self.native.lib.cb_store_discard(self.handles[record.object_id], offset, length))
        self._update(record)
        released = before - allocated(record.cache)
        if released:
            self.emit(dict(event='snapshot_blocks_reclaimed', object_id=record.object_id,
                           offset=offset, length=length, released_bytes=released))
        return released

    def register_lineage(self, snapshot, *, owner=None, **placement):
        # Commit ownership before another checkpoint can collect new deltas.
        with self.registration_lock:
            return self._register_lineage(snapshot, owner=owner, **placement)

    def _register_lineage(self, snapshot, *, owner=None, **placement):
        snapshot = Path(snapshot)
        document = json.loads(Path(str(snapshot)+'.lineage.json').read_text())
        result = []
        for layer in document['layers']:
            source = Path(layer['external_path']) if layer.get('external_path') else Path(str(snapshot)+'.layers')/layer['name']
            # Existing template files are never modified; a native private delta
            # has no external template reference, or carries our immutable tag.
            owned = not layer.get('external_path')
            result.append(self.register(source, owned=owned, **placement))
        if owner is not None:
            with self.lock:
                self.owners[owner] = {r.object_id for r in result}
                self.forecasts.setdefault(owner, (placement.get('next_use'), None))
                self._refresh_forecasts()
                self._collect()
        return result

    def update_next_use(self, owner, deadline, expires_at):
        with self.lock:
            self.forecasts[owner] = (deadline, expires_at)
            self._refresh_forecasts()

    def _refresh_forecasts(self):
        now = time.monotonic()
        deadlines = {}
        for owner, keys in self.owners.items():
            deadline, expiry = self.forecasts.get(owner, (None, None))
            if deadline is None or (expiry is not None and expiry <= now):
                continue
            for key in keys:
                deadlines[key] = min(deadline, deadlines.get(key, float('inf')))
        for key, record in self.records.items():
            record.next_use = deadlines.get(key)

    def register_template(self, storage, template):
        storage = Path(storage)/'xfs'
        catalog = json.loads((storage/'snapshots'/template/'metadata/catalog.json').read_text())
        if catalog['snapshot_id'] != template or catalog['memory_kind'] != 'volume':
            raise RuntimeError('managed snapshots require native volume template metadata')
        volume = catalog['memory_vol']
        if Path(volume).name != volume:
            raise ValueError('invalid template memory volume')
        record = self.register(storage/'objects/volumes'/volume/volume)
        self.templates[template] = record.object_id
        return record

    def prefetch(self, vm, budget_bytes):
        """Resolve the latest immutable owner of each sampled hot guest page."""
        from clawbox.experiments.page_prefetch import resolve_lineage_ranges
        hot = self.tracker.profile(vm)
        if not hot or not vm._replica_memory_path:
            return
        ranges, _ = resolve_lineage_ranges(Path(vm._replica_memory_path), chunk_bytes=BLOCK,
                                          candidate_gpas=sorted({gpa//BLOCK*BLOCK for gpa in hot}))
        loaded = 0
        private = []
        selected = set()
        for item in ranges:
            record = self.records[source_key(item.path)]
            blocks = {(record.object_id, i) for i in range(item.offset//BLOCK,
                      (item.offset+item.length+BLOCK-1)//BLOCK)}
            new_bytes = sum(min(BLOCK, record.logical_bytes-i*BLOCK) for _, i in blocks-selected)
            if loaded+new_bytes > budget_bytes:
                break
            self.fault(record.container, record.cache, record.numa_node, item.offset, item.length)
            if record.owned:
                private.append((item.gpa, item.length))
            selected.update(blocks)
            loaded += new_bytes
        atomic_json(Path(vm._replica_memory_path+'.managed-hot.json'), private)
        self.emit(dict(event='snapshot_hot_prefetch', sandbox_id=vm.sandbox_id,
                       hot_pages=len(hot), prefetched_bytes=loaded))

    def attach_tracker(self, storage, sample_every=8, sample_pages=4096, max_windows=8):
        from types import SimpleNamespace
        from clawbox.experiments.tool_access import ToolAccessHistory, LinuxAccessBackend
        self.tracker = ToolAccessHistory(SimpleNamespace(access_history_steps=3,
            access_sample_every=sample_every, access_max_windows=max_windows), self.emit,
            backend=LinuxAccessBackend(Path(storage)/'xfs', max_pages=sample_pages), on_sample=self.touch_hot)

    def touch_hot(self, vm, hot):
        """Translate measured guest addresses to the current immutable blocks."""
        started = time.monotonic()
        selected = {}
        snapshot = getattr(vm, '_replica_memory_path', None)
        if snapshot:
            from clawbox.experiments.page_prefetch import resolve_lineage_ranges
            ranges, _ = resolve_lineage_ranges(Path(snapshot), chunk_bytes=BLOCK,
                candidate_gpas=sorted({gpa//BLOCK*BLOCK for gpa in hot}))
            for item in ranges:
                key = source_key(item.path)
                selected.setdefault(key, set()).update(range(item.offset//BLOCK,
                    (item.offset+item.length+BLOCK-1)//BLOCK))
        else:
            key = self.templates.get(vm.template)
            if key is None:
                return
            layout = self.tracker.backend.layouts[vm.template]
            for _, _, _, ranges in layout.values():
                for item in ranges:
                    selected.setdefault(key, set()).update(
                        (item.file_offset+gpa-item.gpa)//BLOCK for gpa in hot
                        if item.gpa <= gpa < item.gpa+item.end_offset-item.file_offset)
        touched = 0
        with self.lock:
            now = time.monotonic()
            for key, indices in selected.items():
                times = self.recency.get(key)
                if times is None:
                    continue
                for index in indices:
                    if index < len(times):
                        times[index] = now
                        touched += 1
                if indices:
                    self.records[key].last_used = now
        self.emit(dict(event='snapshot_hot_blocks_touched', sandbox_id=vm.sandbox_id,
                       blocks=touched, service_seconds=time.monotonic()-started))

    def collect(self):
        with self.registration_lock, self.lock:
            self._collect()

    def _collect(self):
        import fcntl
        referenced = set().union(*self.owners.values()) if self.owners else set()
        for key, record in list(self.records.items()):
            if not record.owned or key in referenced or any(item[0] == key for item in self.protected.values()):
                continue
            object_guard = self.object_locks[key]
            if not object_guard.acquire(blocking=False):
                continue
            try:
                self._drop_handle(record)
                with open(record.cache+'.lease', 'a') as guard:
                    try:
                        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self._replace_handle(record, record.encoded_cache or record.container)
                        self._update(record)
                        continue
                    for path in (record.container, record.cache, record.cache+'.ready', self.registry/(key+'.json'), record.encoded_cache):
                        if path:
                            Path(path).unlink(missing_ok=True)
                    del self.records[key], self.charges[key], self.recency[key], self.by_cache[record.cache], self.decoded_allocations[key]
                    os.close(self.ready_fds.pop(key))
                    del self.object_locks[key]
            finally:
                object_guard.release()
        if self.pool is not None:
            self.pool.set_managed_store_charge(self.used+self.pending)

    def release_owner(self, owner):
        with self.registration_lock, self.lock:
            self.owners.pop(owner, None)
            self.forecasts.pop(owner, None)
            self._collect()

    def fault(self, container, cache, node, offset, length, *, read_ahead=False):
        started = time.monotonic()
        with self.lock:
            self.check()
            record = self.by_cache.get(cache)
            if record is None or (record.container, record.numa_node) != (container, node):
                raise RuntimeError('fault request does not match a committed snapshot object')
            if offset < 0 or length <= 0 or offset+length > record.logical_bytes:
                raise ValueError('fault request outside immutable snapshot')
            first, last = offset//BLOCK, (offset+length+BLOCK-1)//BLOCK
            # Protect ready blocks before waiting for admission, so the exact
            # missing-byte reservation stays valid without holding an object
            # lock. Pending native fills still carry their own reservation.
            token = object()
            self.protected[token] = (record.object_id, first, last)
            guard = self.object_locks[record.object_id]
        # Serialize this object's requests before computing missing bytes. A
        # queued duplicate must observe the preceding fill, not reserve it twice.
        guard.acquire()
        reservation = 0
        try:
            with self.lock:
                if read_ahead:
                    # Amortize service/RPC overhead across adjacent blocks.
                    # Speculation uses only currently free capacity; reclamation
                    # remains available for the demanded block itself.
                    ahead = min(self.read_ahead_bytes//BLOCK, self.headroom()//BLOCK)
                    end = min(record.logical_bytes, max(offset+length, (first+ahead)*BLOCK))
                    length = end-first*BLOCK
                    offset = first*BLOCK
                    last = (end+BLOCK-1)//BLOCK
                    self.protected[token] = (record.object_id, first, last)
                bits = os.pread(self.ready_fds[record.object_id], last-first, ALIGN+first)
                if len(bits) != last-first:
                    raise RuntimeError('short decoded readiness bitmap')
                missing = sum(min(BLOCK, record.logical_bytes-i*BLOCK)
                              for i, bit in zip(range(first, last), bits) if bit != 1)
            self._reserve(missing)
            reservation = missing
            before = allocated(record.cache)
            if reservation:
                with bind_memory(node):
                    self.native.check(self.native.lib.cb_store_fill(self.handles[record.object_id], offset, length))
            decoded = max(0, allocated(record.cache)-before)
            with self.lock:
                now = time.monotonic()
                record.last_used = now
                times = self.recency[record.object_id]
                for index in range(first, last):
                    times[index] = now
                self.fault_requests += 1
                self.decoded_bytes += decoded
                self.fault_seconds += now-started
        finally:
            with self.lock:
                self.charges[record.object_id] = self._charge(record)
                del self.protected[token]
                # Make the object reclaimable before waking budget waiters.
                guard.release()
                self._release(reservation)
                self.report()

    def report(self, force=False):
        now = time.monotonic()
        if force or now-self.last_report >= 1:
            self.last_report = now
            self.emit(dict(event='snapshot_blocks_loaded', aggregate=True,
                requests=self.fault_requests, decoded_bytes=self.decoded_bytes,
                service_seconds=self.fault_seconds, shared_bytes=self.used,
                local_compressed_bytes=sum(allocated(r.encoded_cache) for r in self.records.values()
                                           if r.encoded_cache and r.tier == 'local_compressed')))

    def make_room(self, amount):
        """One bounded reclaim batch; native hole punching never holds the global lock."""
        import numpy as np
        selected_record = None
        with self.lock:
            available = self.headroom()
            total = self.capacity-available
            if total <= self.capacity*self.low:
                self.reclaiming = False
            if total+amount > self.capacity*self.high:
                self.reclaiming = True
            goal = amount
            if self.reclaiming:
                goal = max(goal, available+min(self.reclaim_batch_bytes,
                    max(0, int(total-self.capacity*self.low))))
            if available >= goal:
                return False
            self._refresh_forecasts()
            now = time.monotonic()
            ordered = sorted(self.records.values(), key=lambda r:
                (r.next_use is not None and r.next_use-now < r.logical_bytes/self.restore_rate
                    + self.decoded_allocations.get(r.object_id, 0)/self.reclaim_rate,
                 -(r.next_use or float('inf')), r.last_used))
            for record in ordered:
                if not self.decoded_allocations.get(record.object_id, 0):
                    continue
                guard = self.object_locks[record.object_id]
                if not guard.acquire(blocking=False):
                    continue
                try:
                    bitmap = np.frombuffer(os.pread(self.ready_fds[record.object_id],
                        len(self.recency[record.object_id]), ALIGN), dtype=np.uint8)
                    candidates = np.flatnonzero(bitmap == 1)
                    for protected in self.protected.values():
                        if record.object_id == protected[0]:
                            candidates = candidates[(candidates < protected[1]) | (candidates >= protected[2])]
                    if not len(candidates):
                        continue
                    times = np.frombuffer(self.recency[record.object_id], dtype=np.float64)
                    count = min(len(candidates), max(1, min(self.reclaim_batch_bytes,
                        goal-available)+BLOCK-1)//BLOCK)
                    chosen = np.sort(candidates[np.argsort(times[candidates], kind='stable')[:count]])
                    ranges = []
                    begin = previous = int(chosen[0])
                    for index in [*map(int, chosen[1:]), -1]:
                        if index != previous+1:
                            stop = min((previous+1)*BLOCK, record.logical_bytes)
                            ranges.append((begin*BLOCK, stop-begin*BLOCK))
                            begin = index
                        previous = index
                    selected_record = record
                    handle = self.handles[record.object_id]
                    self.reclaims_inflight += 1
                    break
                finally:
                    if selected_record is None:
                        guard.release()
            if selected_record is None:
                # Encoded replicas are expendable too. This path is only
                # needed when decoded blocks cannot satisfy the request.
                before = self.headroom()
                for record in ordered:
                    if record.encoded_cache and record.tier == 'shared_compressed':
                        self.transition(record, 'local_compressed' if record.home_node in self.local_roots else 'ssd', discard_decoded=False)
                        if record.tier == 'shared_compressed':
                            self.transition(record, 'ssd', discard_decoded=False)
                        if self.headroom() > before:
                            return True
                return False
        started = time.monotonic()
        before = allocated(selected_record.cache)
        try:
            for offset, length in ranges:
                self.native.check(self.native.lib.cb_store_discard(handle, offset, length))
        finally:
            with self.lock:
                try:
                    self._update(selected_record)
                    released = before-self.decoded_allocations[selected_record.object_id]
                finally:
                    guard.release()
                    self.reclaims_inflight -= 1
                    self.changed.notify_all()
        if released:
            self.emit(dict(event='snapshot_blocks_reclaimed', object_id=selected_record.object_id,
                blocks=len(chosen), range_count=len(ranges), released_bytes=released,
                service_seconds=time.monotonic()-started))
        return released > 0

    def reclaim_for_borrow(self, amount):
        while True:
            progress = self.make_room(amount)
            with self.lock:
                if self.headroom() >= amount or not progress:
                    return

    def check(self):
        if self.error is not None:
            raise RuntimeError('snapshot page service failed: '+str(self.error)) from self.error

    def close(self):
        import fcntl
        import shutil
        self.report(force=True)
        if self.server is not None:
            self.server.shutdown();self.server.server_close();self.thread.join()
            self.socket.unlink(missing_ok=True)
            self.config_path.unlink()
            self.guard.close()
            self.server = None
        # Caller has already destroyed its VMs. Refuse to remove live backing.
        for record in self.records.values():
            self._drop_handle(record)
            os.close(self.ready_fds.pop(record.object_id))
            with open(record.cache+'.lease', 'a') as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError('stop all managed VMs before closing the snapshot store') from exc
        if hasattr(self, 'tracker'):
            self.tracker.close()
        for path in (self.shared, self.cold, *self.local_roots.values()):
            shutil.rmtree(path)
        self.recency.clear()
        self.decoded_allocations.clear()
        self.charges.clear()
        if self.pool is not None:
            self.pool.set_managed_store_charge(0)
            self.pool.managed_store_reclaim = None
        self.check()
