"""Idle snapshot placement. Python never handles VM page faults.

Only private checkpoint increments are managed. Original template pages remain
on the native mapping path. Restores allocate private local VM memory in C.
"""
from __future__ import annotations

from collections import Counter, OrderedDict, deque
from contextlib import ExitStack, contextmanager
from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache
from heapq import nsmallest
import ctypes as C
from dataclasses import dataclass, asdict, replace
from threading import BoundedSemaphore, Condition, RLock, Event, Thread, local
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

from .fault_profile import FaultEpoch, PROFILE
from .snapshot_qos import SnapshotQoS
from clawbox.experiments.snapshot_pool import WarmCapacityError
from .snapshot_lineage import (PreparedPages, fault_layers, fault_lookup, layer_path, page_lookup,
                               planning_document)

BLOCK = 65536
TIER_LEVEL = {'shared_raw': 0, 'shared_compressed': 1, 'local_compressed': 1, 'ssd': 6}
ALIGN = 4096
CODEC_CONCURRENCY = 4
# Native checkpoint writes are foreground work.  One background lineage
# encoder preserves profitable compaction without letting a checkpoint wave
# compete with four simultaneous full-memory scans and SSD writers.
BACKGROUND_ENCODE_CONCURRENCY = 1
ENCODE_QUEUE_LIMIT = 8
# Fixed setup includes walking sparse extents, writing the index and fsync.
# Normalize by at least one small increment so tiny objects cannot poison
# the service estimate for the next multi-GiB checkpoint.
MIN_ENCODE_WORK = 16 * 1024**2
INITIAL_ENCODE_RATE = 64 * 1024**2
RUNTIME_LATE_PRIOR = 256 * 1024**2
CONFIG_PATH = Path('/run/clawbox-snapshot-store.json')


@dataclass(frozen=True, slots=True)
class _Plan:
    hints: bytes
    pages: PreparedPages
    metrics: dict


def _identity(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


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


def increment_bytes(path):
    """Bytes in 64 KiB blocks intersecting sparse data, including a short tail."""
    import errno
    size, covered, total = path.stat().st_size, 0, 0
    with path.open('rb', buffering=0) as stream:
        offset = 0
        while offset < size:
            try:
                start = os.lseek(stream.fileno(), offset, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break
                raise
            end = min(size, os.lseek(stream.fileno(), start, os.SEEK_HOLE))
            first, last = start//BLOCK*BLOCK, min(size, (end+BLOCK-1)//BLOCK*BLOCK)
            total += max(0, last-max(covered, first))
            covered, offset = last, end
    return total


def index_bytes(size):
    return ALIGN+((size+BLOCK-1)//BLOCK*24+ALIGN-1)//ALIGN*ALIGN


def file_resident_bytes(path):
    """Observe cached file pages without reading/faulting their contents."""
    import mmap
    size = Path(path).stat().st_size
    if not size:
        return 0
    with open(path, 'rb') as stream, mmap.mmap(stream.fileno(), size,
            flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ | mmap.PROT_WRITE) as view:
        # Bound monitoring workspace even for very large SSD objects.
        chunk = 64*1024**2
        present = (C.c_ubyte*(chunk//ALIGN))()
        address = C.addressof(C.c_char.from_buffer(view))
        lib = C.CDLL(None, use_errno=True)
        lib.mincore.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p]
        total = 0
        for offset in range(0, size, chunk):
            length = min(chunk, size-offset)
            if lib.mincore(address+offset, length, present):
                raise OSError(C.get_errno(), 'snapshot cache residency')
            total += sum(present[index] & 1 for index in range((length+ALIGN-1)//ALIGN))*ALIGN
        return total


def release_file_cache(path):
    """Release clean cache for one owned SSD object after durable publication."""
    if not hasattr(os, 'posix_fadvise'):
        return
    with open(path, 'rb', buffering=0) as stream:
        os.fsync(stream.fileno())
        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def atomic_json(path: Path, value, *, sync: bool = True):
    temporary = path.with_name(path.name + '.pending')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        if sync:
            os.fsync(stream.fileno())
    os.replace(temporary, path)


def managed_key(path: Path):
    try:
        key = os.getxattr(path, 'user.clawbox.object').decode('ascii')
    except OSError as exc:
        import errno
        if exc.errno not in (errno.ENODATA, errno.EOPNOTSUPP, errno.ENOTSUP):
            raise
        return None
    if len(key) != 32 or any(c not in '0123456789abcdef' for c in key):
        raise RuntimeError('invalid managed snapshot object identity')
    return key


def source_key(path: Path):
    key = managed_key(path)
    if key is not None:
        return key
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


class _PackCancelled(Exception):
    """The caller still owns its original private increment."""


class NativeStore:
    def __init__(self, library):
        self.path = str(Path(library).resolve(strict=True))
        self.lib = C.CDLL(self.path, use_errno=True)
        self.lib.cb_store_error.restype = C.c_char_p
        self.lib.cb_store_pack.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
        try:
            self.lib.cb_store_pack_limit.argtypes = [C.c_char_p, C.c_char_p, C.c_int, C.c_uint64]
            self.lib.cb_store_pack_interruptible.argtypes = [
                C.c_char_p, C.c_char_p, C.c_int, C.c_uint64, C.POINTER(C.c_uint)]
            self.lib.cb_store_cancel_pack.argtypes = [C.POINTER(C.c_uint)]
        except AttributeError as exc:
            raise RuntimeError('snapshot library lacks interruptible bounded packing; rebuild with '
                'bash scripts/build-snapshot-store.sh OUTPUT, install the matching library, '
                'and run experiment qualify before launch') from exc
        self.lib.cb_store_copy.argtypes = [C.c_char_p, C.c_char_p]
        self.lib.cb_store_repack.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
        try:
            self.lib.cb_store_foreground_begin.argtypes = []
            self.lib.cb_store_foreground_end.argtypes = []
        except AttributeError as exc:
            raise RuntimeError('snapshot library lacks foreground checkpoint priority; '
                'rebuild with bash scripts/build-snapshot-store.sh OUTPUT, install the '
                'matching library, and run experiment qualify before launch') from exc
        self.lib.cb_store_open.argtypes = [C.c_char_p]
        self.lib.cb_store_open.restype = C.c_void_p
        self.lib.cb_store_size.argtypes = [C.c_void_p]
        self.lib.cb_store_size.restype = C.c_uint64
        self.lib.cb_store_close.argtypes = [C.c_void_p]

    def verify(self, path, logical_bytes):
        handle = self.lib.cb_store_open(os.fsencode(path))
        if not handle:
            raise RuntimeError(self.lib.cb_store_error().decode())
        try:
            if self.lib.cb_store_size(handle) != logical_bytes:
                raise RuntimeError('peer pack logical size mismatch')
        finally:
            self.lib.cb_store_close(handle)

    def check(self, result):
        if result:
            raise RuntimeError(self.lib.cb_store_error().decode())

    def enable_tiered_encoding(self):
        try:
            self.lib.cb_store_pack_level_v1.argtypes = self.lib.cb_store_pack_interruptible.argtypes
            self.lib.cb_store_repack_level_v1.argtypes = [C.c_char_p, C.c_char_p, C.c_int, C.c_uint64]
        except AttributeError as exc:
            raise RuntimeError('tiered_encoding requires snapshot store level_v1 support') from exc

    def pack(self, source, destination, compress, node=-1, limit=0, stop=None, *, level=None):
        with bind_memory(node):
            pack = self.lib.cb_store_pack_interruptible if level is None else self.lib.cb_store_pack_level_v1
            result = pack(os.fsencode(source), os.fsencode(destination),
                          compress if level is None else level, limit, stop)
            if result == 2:
                raise _PackCancelled
            if result == 1:
                return False
            self.check(result)
            return True

    def copy(self, source, destination, node=-1):
        with bind_memory(node):
            self.check(self.lib.cb_store_copy(os.fsencode(source), os.fsencode(destination)))

    def repack(self, source, destination, compress, node=-1, *, level=None, limit=0):
        with bind_memory(node):
            if level is None:
                self.check(self.lib.cb_store_repack(os.fsencode(source), os.fsencode(destination), compress))
            else:
                result = self.lib.cb_store_repack_level_v1(
                    os.fsencode(source), os.fsencode(destination), level, limit)
                if result == 1:
                    return False
                self.check(result)
            return True

    @contextmanager
    def foreground_checkpoint(self):
        self.check(self.lib.cb_store_foreground_begin())
        try:
            yield
        finally:
            self.check(self.lib.cb_store_foreground_end())


@dataclass
class ObjectRecord:
    object_id: str
    container: str
    logical_bytes: int
    tier: str
    encoding: str
    source: str
    home_node: int | None = None
    next_use: float | None = None
    data_bytes: int = 0


class SnapshotStore:
    @classmethod
    def for_experiment(cls, resources, artifact_root, run_id, *, pool, emit, snapshots_enabled=True,
                       peer_nodes=()):
        settings = resources.managed_snapshot
        storage = getattr(resources, 'snapshot_scheduling_storage', None)
        peer = storage is not None and storage.topology == 'peer-local-ssd'
        if not (resources.warm_snapshot_root and (resources.cold_snapshot_root or peer)
                and resources.warm_numa_node is not None and resources.warm_memory_capacity_mib >= 4):
            raise ValueError('snapshots require tmpfs warm_snapshot_root, disk cold_snapshot_root, '
                             'warm_numa_node and warm_memory_capacity_mib >= 4; apply the host layout')
        compute = peer_nodes or resources.compute_nodes
        nodes = [n.numa_node for n in compute] or [resources.local_numa_node]
        if None in nodes:
            raise ValueError('snapshots require explicit local NUMA placement')
        roots = [resources.warm_snapshot_root]
        if settings.local_compressed_mib:
            roots.append(settings.local_root)
        for root in roots:
            kind = subprocess.check_output(['findmnt', '-n', '-o', 'FSTYPE', '--target',
                str(Path(root).resolve(strict=True))], text=True).strip()
            if kind != 'tmpfs':
                raise ValueError(f'{root} must be tmpfs; apply the host memory layout')
        # Peer VMs write raw increments below their own node root.
        cold_roots = storage.local_roots.values() if peer else [resources.cold_snapshot_root]
        for root in cold_roots:
            path = Path(root).resolve(strict=True)
            kind = subprocess.check_output(['findmnt', '-n', '-o', 'FSTYPE', '--target',
                str(path)], text=True).strip()
            if kind in {'tmpfs', 'ramfs'}:
                raise ValueError('cold_snapshot_root must be disk backed')
            if peer:
                (path / 'cold').mkdir(exist_ok=True)
        suffix = 'clawbox-pages-'+uuid.uuid4().hex
        domains = {}
        if peer and settings.private_storage == 'predictive':
            domains = {n.node_id: n.numa_node for n in compute}
            if set(domains) != set(storage.local_roots) or len(set(nodes)) != len(domains):
                raise ValueError('predictive peer storage needs a distinct NUMA node per SSD')
        runtime_history = bool(settings.runtime_hot_prefetch_mib)
        if settings.restore_fault_history or runtime_history:
            lib = C.CDLL(settings.library)
            if (not hasattr(lib, 'cb_packed_fault_window_bytes')
                    or lib.cb_packed_fault_window_bytes() != 1032 * 8
                    or lib.cb_fault_window_bytes() != 1030 * 8):
                raise RuntimeError('restore_fault_history requires rebuilding the configured library '
                                   'with bash scripts/build-snapshot-store.sh OUTPUT')
        result = cls(library=settings.library, root=Path(artifact_root)/suffix,
            shared_root=Path(resources.warm_snapshot_root)/suffix,
            cold_root=None if peer else Path(resources.cold_snapshot_root)/suffix,
            peer_nodes=domains,
            peer_cold_roots={numa: Path(storage.local_roots[name])/'cold'/suffix
                             for name, numa in domains.items()},
            shared_node=resources.warm_numa_node,
            capacity_bytes=resources.warm_memory_capacity_mib*1024**2,
            local_roots={node: Path(settings.local_root)/(suffix+'-node'+str(node)) for node in nodes}
                if settings.local_compressed_mib else {},
            local_capacity_bytes=settings.local_compressed_mib*1024**2,
            high=settings.shared_high, low=settings.shared_low, pool=pool, emit=emit,
            reclaim_rate=settings.reclaim_mib_per_second*1024**2,
            restore_rate=settings.ssd_restore_mib_per_second*1024**2,
            metrics_interval=settings.metrics_interval_seconds,
            placement_interval=settings.placement_interval_seconds,
            tiered_encoding=settings.tiered_encoding)
        result.private_storage = settings.private_storage
        result.encoded_placement = settings.encoded_placement
        result.tool_warm_seconds = settings.tool_warm_seconds
        result.runtime_warm_admission = settings.runtime_warm_admission
        result.runtime_warm_promotion = settings.runtime_warm_promotion
        result.restore_fault_history = settings.restore_fault_history
        result.async_uffd_prefetch = settings.async_uffd_prefetch
        result.runtime_history = runtime_history
        if snapshots_enabled and (settings.hot_prefetch_mib or runtime_history):
            result.attach_tracker(resources.cubelet_storage_root, settings.access_sample_every,
                                  settings.access_sample_pages, settings.access_max_windows,
                                  settings.access_window_seconds)
        return result

    def __init__(self, *, library, root, shared_root, cold_root, shared_node,
                 capacity_bytes, pool=None, emit=lambda _: None, local_roots=None,
                 local_capacity_bytes=0, high=.9, low=.75,
                 reclaim_rate=1024*1024**2, restore_rate=512*1024**2, metrics_interval=5.,
                 placement_interval=1., peer_nodes=None, peer_cold_roots=None, tiered_encoding=False):
        self.native = NativeStore(library)
        self.tiered_encoding = tiered_encoding
        if tiered_encoding:
            self.native.enable_tiered_encoding()
        self.private_storage = 'predictive'
        self.encoded_placement = 'next-use'
        self.restore_fault_history = False
        self.async_uffd_prefetch = False
        self.runtime_history = False
        self.runtime_warm_admission = self.runtime_warm_promotion = False
        self._runtime_late = deque(maxlen=32)
        self._layer_late = {}
        self._bucket_late = {}
        self._boot_history = {}
        self._fault_windows = {}
        self._fault_epochs = {}
        self._plans = OrderedDict()
        self._plan_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='snapshot-plan')
        self._plan_slots = BoundedSemaphore(8)
        self.root, self.shared = Path(root), Path(shared_root)
        self.cold = Path(cold_root) if cold_root else None
        self.registry = self.root/'objects'
        self.local_roots = {int(n): Path(p) for n, p in (local_roots or {}).items()}
        self.peer_nodes = dict(peer_nodes or {})
        self.peer_cold_roots = {n: Path(p) for n, p in (peer_cold_roots or {}).items()}
        self._store_dirs = tuple(p for p in (self.shared, self.cold, *self.local_roots.values(),
                                             *self.peer_cold_roots.values()) if p)
        for path in (self.registry, *self._store_dirs):
            path.mkdir(parents=True, exist_ok=False)
        self.shared_node, self.capacity, self.pool = shared_node, capacity_bytes, pool
        self.local_capacity = local_capacity_bytes
        self.high, self.low = high, low
        if not 0 < low < high < 1:
            raise ValueError('snapshot watermarks require 0 < low < high < 1')
        self.reclaim_rate, self.restore_rate = reclaim_rate, restore_rate
        self.emit, self.lock = emit, RLock()
        self.qos = SnapshotQoS()
        self._promoting = {}
        self._qos_idle = Condition(self.lock)
        # Packing and tier migration are independent across snapshot objects.
        # Keep a small fixed bound so a checkpoint wave does not become a
        # single-file queue, while retaining a deterministic memory ceiling.
        self._codec_slots = BoundedSemaphore(CODEC_CONCURRENCY)
        self._lifecycle = Condition(RLock())
        self._active_operations = 0
        self._closing = False
        self._operation_state = local()
        self._queue_delay = (0., 0.)
        self._object_locks = {}
        # Native pause has already published a complete raw incremental
        # lineage on SSD.  Compact those private layers away from the
        # checkpoint caller, then fence restore/cleanup on the owner-specific
        # future.  The fixed worker count is also the codec memory bound.
        self._lineage_pool = ThreadPoolExecutor(
            max_workers=BACKGROUND_ENCODE_CONCURRENCY,
            thread_name_prefix='snapshot-encode',
        )
        self._pending_lineages = {}
        self._lineage_queue = {}
        self._lineage_draining = False
        self._lineage_active_owner = None
        self._encode_seconds_per_byte = deque(maxlen=32)
        self._encode_savings = deque(maxlen=32)
        self._promotion_seconds_per_byte = deque(maxlen=16)
        self._boot_read_bytes = deque(maxlen=32)
        self._bucket_reads = {}
        self._object_reads = {}
        self._object_roles = {}
        self._lineage_accepting = True
        self._lineage_error = None
        self._lineage_pins = {}
        self._placement_lock = RLock()
        self._forecast_revisions = {}
        self._stop = Event()
        self._policy_thread, self._policy_error = None, None
        self._metrics_interval, self._metrics_at = metrics_interval, 0.
        self._placement_interval = placement_interval
        self.codec_workspace = min(16*1024**2,
                                   capacity_bytes//(4*CODEC_CONCURRENCY))
        self.workspace = self.codec_workspace*CODEC_CONCURRENCY
        self.records, self.charges, self.owners, self.forecasts = {}, {}, {}, {}
        self.pending = 0
        self.local_pending = {node: 0 for node in self.local_roots}
        self.guard = None
        self.config_path = None
        if pool is not None:
            pool.set_managed_store_charge(self.workspace)
            pool.managed_store_reclaim = self.reclaim_for_borrow
            if self.qos.enabled:
                pool.managed_store_pressure = self.set_node_pressure
        import psutil
        atomic_json(self.root/'store.json', dict(
            owner=dict(pid=os.getpid(), create_time=psutil.Process().create_time()),
            directories=[str(p.resolve()) for p in self._store_dirs]))

    @contextmanager
    def _operation(self):
        depth = getattr(self._operation_state, 'depth', 0)
        if not depth:
            with self._lifecycle:
                if self._closing:
                    raise RuntimeError('snapshot storage is closing')
                self._active_operations += 1
        self._operation_state.depth = depth+1
        try:
            yield
        finally:
            self._operation_state.depth = depth
            if not depth:
                with self._lifecycle:
                    self._active_operations -= 1
                    if not self._active_operations:
                        self._lifecycle.notify_all()

    def foreground_checkpoint(self):
        """Let native checkpoint writes preempt background packing I/O."""
        return self.native.foreground_checkpoint()

    foreground_restore = foreground_checkpoint

    @contextmanager
    def emergency_reclaim(self):
        if not self.qos.enabled:
            yield
            return
        token = 'reclaim-' + uuid.uuid4().hex
        try:
            self.set_node_pressure(token, True)
            yield
        finally:
            self.set_node_pressure(token, False)

    def set_node_pressure(self, node, high):
        with self.lock:
            if not self.qos.enabled or high == (node in self.qos.high):
                return
            if high:
                self.qos.high.add(node)
                pending = self._pending_lineages.get(self._lineage_active_owner)
                if pending and not pending['future'].done():
                    job = pending['timing']
                    job['reason'] = 'qos_high'
                    self.native.check(self.native.lib.cb_store_cancel_pack(job['stop']))
                    self.qos.shed += 1
                for target, cancel in self._promoting.items():
                    if cancel.is_set():
                        continue
                    cancel.set()
                    target.unlink(missing_ok=True)
                    self.qos.shed += 1
            else:
                self.qos.high.remove(node)
                self._qos_idle.notify_all()
            event = dict(event='snapshot_qos_pressure', compute_node=node, **self.qos.metrics())
        self.emit(event)

    @contextmanager
    def _codec(self):
        started = time.monotonic()
        self._codec_slots.acquire()
        try:
            delay = time.monotonic()-started
            with self.lock:
                if delay > .001:
                    self._queue_delay = (delay, time.monotonic())
            self.emit(dict(event='snapshot_operation_queue', wait_seconds=delay,
                           concurrency=CODEC_CONCURRENCY))
            yield
        finally:
            self._codec_slots.release()

    def _object_lock(self, key):
        with self.lock:
            return self._object_locks.setdefault(key, RLock())

    def _pin_existing(self, key, token):
        """Return a published object while keeping collection from removing it."""
        with self._object_lock(key):
            with self.lock:
                record = self.records.get(key)
                if record is not None and token is not None:
                    self._lineage_pins.setdefault(token, set()).add(key)
                return record

    def tool_return_soon(self, deadline, expiry, now):
        if deadline is not None and expiry is not None and now < expiry:
            return deadline - now <= self.tool_warm_seconds, 'forecast'
        return False, 'unknown'

    def _cost(self, stored, data):
        with self.lock:
            delay, observed = self._queue_delay
        return stored/self.reclaim_rate+data/self.restore_rate + (
            delay if time.monotonic()-observed < 5 else 0)

    def _runtime_late_bytes(self):
        with self.lock:
            samples = sorted(self._runtime_late)
        return samples[len(samples)//2] if samples else RUNTIME_LATE_PRIOR

    def runtime_late_seconds(self):
        return self._runtime_late_bytes() / self.restore_rate

    def runtime_warm_candidate(self, private_bytes, deadline, expiry):
        """Price expected late reads per private byte; reserve the full bound separately."""
        now = time.monotonic()
        known = deadline is not None and (expiry is None or expiry > now)
        reuse = 1 / (1 + max(0., deadline-now)/30.) if known else .5
        private = max(1, private_bytes or RUNTIME_LATE_PRIOR)
        benefit = reuse * min(private, self._runtime_late_bytes()) / private
        tight = self.headroom() <= (1-self.low)*self.capacity
        return benefit >= (1/8 if tight else 1/32)

    def _promotion_estimate(self, record):
        """Return transfer bytes and seconds for explicit tier promotion."""
        stored = allocated(record.container)
        with self.lock:
            copies = sorted(self._promotion_seconds_per_byte)
            role = self._object_roles.get(record.object_id)
            history = self._object_reads.get(record.object_id)
            bucket = self._bucket_reads.get((role, stored.bit_length()), ())
            reads = sorted(map(sum, history) if history else (bucket if role else self._boot_read_bytes))
            proactive = self.runtime_warm_promotion and role == 'runtime'
            if proactive:
                late = sorted(self._layer_late.get(record.object_id)
                              or self._bucket_late.get(stored.bit_length(), ()))
        useful = min(stored, reads[len(reads)//2]) if history or len(reads) >= 4 else stored
        if proactive:
            verified = reads[len(reads)//2] if reads else 0
            extra = late[len(late)//2] if late else min(self._runtime_late_bytes(), stored*3//4)
            useful = min(stored, verified + extra)
        cost = stored/self.reclaim_rate
        if proactive and copies:
            cost = copies[(3*len(copies)-1)//4] * max(stored, 1024**2)
        elif len(copies) >= 4:
            cost = max(cost, copies[(3*len(copies)-1)//4] * max(stored, 1024**2))
        return dict(stored=stored, copy_seconds=cost,
                    saved_seconds=useful/self.restore_rate)

    def _promotion_due(self, record, deadline, *, copied=False):
        estimate = self._promotion_estimate(record)
        # Aim to finish copying before restore admission. Include one placement
        # tick so a small object does not miss its entire opportunity.
        remaining = deadline-time.monotonic()
        window = self._placement_interval + max(self._cost(estimate['stored'], record.data_bytes),
                                                estimate['copy_seconds'])
        if self.runtime_warm_promotion and self._object_roles.get(record.object_id) == 'runtime':
            window = max(window, 2*self._placement_interval + estimate['copy_seconds']
                         + estimate['saved_seconds'])
        return (record.tier == 'ssd' and estimate['saved_seconds'] > estimate['copy_seconds']
                and (0. if copied else estimate['copy_seconds']) < remaining <= window)

    @property
    def used(self):
        with self.lock:
            return self.workspace+sum(self.charges.values())

    def _account(self):
        with self.lock:
            self.charges = {k: allocated(r.container) if r.tier.startswith('shared_') else 0
                            for k, r in self.records.items()}
            if self.pool is not None:
                self.pool.set_managed_store_charge(self.used+self.pending)

    def headroom(self):
        with self.lock:
            available = self.capacity-self.used-self.pending
            if self.pool is not None:
                available = min(available, self.pool.capacity_bytes-self.pool.accounted_bytes)
            return max(0, available)

    @contextmanager
    def _allocation(self, tier, amount, home_node=None):
        reserve = amount if tier.startswith('shared_') else 0
        local_reserve = amount if tier == 'local_compressed' else 0
        with self.lock:
            if reserve > self.headroom():
                raise WarmCapacityError('shared snapshot reservation no longer fits')
            if local_reserve > self._local_headroom(home_node):
                raise RuntimeError('local snapshot reservation no longer fits')
            if self.pool is not None:
                self.pool.set_managed_store_charge(self.used+self.pending+reserve)
            self.pending += reserve
            if local_reserve:
                self.local_pending[home_node] += local_reserve
        try:
            yield
        finally:
            with self.lock:
                self.pending -= reserve
                if local_reserve:
                    self.local_pending[home_node] -= local_reserve
                self._account()

    def start(self, config_path=CONFIG_PATH, *, lock_path=Path('/run/clawbox-snapshot-store.lock')):
        import fcntl
        self.guard = open(lock_path, 'a')
        try:
            fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if config_path.exists():
                raise RuntimeError(f'{config_path} already exists; stop owned VMs and clean the previous run')
            atomic_json(config_path, dict(library=self.native.path, registry=str(self.registry.resolve())))
            self.config_path = config_path
            self._policy_thread = Thread(target=self._policy_loop, name='snapshot-placement', daemon=True)
            self._policy_thread.start()
        except BaseException:
            self.guard.close(); self.guard = None
            raise

    def _destination(self, key, tier, home_node):
        if tier.startswith('shared_'):
            return self.shared/(key+'-'+uuid.uuid4().hex+'.pack'), self.shared_node
        if tier == 'local_compressed':
            return self.local_roots[home_node]/(key+'-'+uuid.uuid4().hex+'.pack'), home_node
        if tier == 'ssd':
            root = self.cold or self.peer_cold_roots.get(home_node)
            if root is None:
                raise RuntimeError('peer-local-ssd has no SSD for this snapshot owner')
            return root/(key+'-'+uuid.uuid4().hex+'.pack'), -1
        raise ValueError('unknown snapshot tier')

    def _fits(self, tier, size, home_node):
        if tier.startswith('shared_'):
            return size <= self.headroom()
        if tier == 'local_compressed':
            return size <= self._local_headroom(home_node)
        return tier == 'ssd'

    def _local_headroom(self, home_node):
        with self.lock:
            if home_node not in self.local_roots:
                return 0
            used = sum(allocated(r.container) for r in self.records.values()
                       if r.tier == 'local_compressed' and r.home_node == home_node)
            return max(0, self.local_capacity-used-self.local_pending[home_node])

    def register(self, source, *, home_node=None, next_use=None, _pin=None, _stop=None):
        path = Path(source)
        with self._operation():
            source_identity = source_key(path)
            with self._object_lock(source_identity):
                existing_key = source_key(path)
                with self.lock:
                    existing = self.records.get(existing_key)
                    if existing is not None:
                        if _pin is not None:
                            self._lineage_pins.setdefault(_pin, set()).add(existing_key)
                        return existing
                if len(existing_key) == 32 and '-' not in existing_key:
                    raise RuntimeError('unknown managed snapshot generation')
                size = path.stat().st_size
                if not size or size % ALIGN:
                    raise ValueError('RAM increment must be nonempty and 4 KiB aligned')
                # Initial packing holds one index and two three-block runs.
                # Repack holds two indexes and two individual input blocks.
                # Both also need an aligned zstd output buffer.
                index = index_bytes(size)
                required = max(index+6*BLOCK, 2*index+2*BLOCK)+BLOCK+ALIGN
                if required > self.codec_workspace:
                    raise ValueError('snapshot index exceeds codec workspace; increase shared capacity')
                key = uuid.uuid4().hex
                # Unknown or safely distant returns use SSD. Memory is reserved for
                # objects whose cold round trip no longer fits before their return.
                data = increment_bytes(path)
                upper = data+index_bytes(size)
                remaining = None if next_use is None else max(0., next_use-time.monotonic())
                raw = remaining is not None and remaining < self._cost(data, data)
                candidates = []
                cold_is_safe = remaining is None or remaining > self._cost(upper, data)
                # Background work must not strand a whole raw object in RAM
                # when the forecast shortens while earlier layers are packed.
                if _stop is not None or cold_is_safe or self.encoded_placement == 'ssd':
                    candidates.append(('ssd', upper))
                else:
                    if raw and self._fits('shared_raw', upper, home_node):
                        candidates.append(('shared_raw', upper))
                    candidates.extend([('shared_compressed', min(upper, self.headroom(),
                                           max(0, int(self.capacity*self.high)-self.used))),
                                       ('local_compressed', min(upper, self._local_headroom(home_node))),
                                       ('ssd', upper)])
                record = None
                cpu_start = time.thread_time()
                for tier, limit in candidates:
                    if limit < index_bytes(size):
                        continue
                    target, node = self._destination(key, tier, home_node)
                    lease_path = self.registry/(key+'.lease')
                    metadata_path = self.registry/(key+'.json')
                    tagged = False
                    publication_lock = None
                    try:
                        with self._allocation(tier, limit, home_node):
                            with self._codec():
                                packed = self.native.pack(
                                    path, target, tier != 'shared_raw', node, limit=limit, stop=_stop,
                                    level=TIER_LEVEL[tier] if self.tiered_encoding else None)
                            if not packed:
                                target.unlink(missing_ok=True)
                                continue
                            record = ObjectRecord(
                                key, str(target.resolve()), size, tier,
                                'raw' if tier == 'shared_raw' else 'zstd',
                                str(path.resolve()), home_node, next_use, data)
                            if tier == 'ssd':
                                release_file_cache(target)
                            if _stop is not None:
                                self.native.verify(target, size)
                                if _stop.value:
                                    raise _PackCancelled
                            publication_lock = self._object_lock(key)
                            publication_lock.acquire()
                            lease_path.touch()
                            atomic_json(metadata_path, asdict(record))
                            os.setxattr(path, 'user.clawbox.object', key.encode())
                            tagged = True
                            lib = C.CDLL(None, use_errno=True)
                            lib.fallocate.argtypes = [C.c_int, C.c_int, C.c_longlong,
                                                     C.c_longlong]
                            with path.open('r+b', buffering=0) as stream:
                                if lib.fallocate(stream.fileno(), 3, 0, size):
                                    raise OSError(C.get_errno(),
                                                  'release committed staging pages')
                            # Make the object visible only after its representation,
                            # metadata, source tag and staging release are complete.
                            with self.lock:
                                self.records[key] = record
                                if _pin is not None:
                                    self._lineage_pins.setdefault(_pin, set()).add(key)
                            publication_lock.release()
                            publication_lock = None
                        break
                    except BaseException:
                        try:
                            with self.lock:
                                if key in self.records and self.records[key] is record:
                                    del self.records[key]
                                self.charges.pop(key, None)
                            if tagged:
                                try:
                                    if os.getxattr(path, 'user.clawbox.object') == key.encode():
                                        os.removexattr(path, 'user.clawbox.object')
                                except OSError:
                                    pass
                            metadata_path.unlink(missing_ok=True)
                            lease_path.unlink(missing_ok=True)
                            target.unlink(missing_ok=True)
                        finally:
                            if publication_lock is not None:
                                publication_lock.release()
                        raise
                if record is None:
                    raise RuntimeError('snapshot encoding exceeded sparse data bound')
                if (self.encoded_placement == 'next-use' and _stop is None
                        and not tier.startswith('shared_') and next_use is not None
                        and self._promotion_due(record, next_use)):
                    self._promote(record, next_use)
                stored = allocated(record.container)
                if _stop is not None and data and stored:
                    with self.lock:
                        self._encode_savings.append(1 - max(0, stored-index)/data)
                self.emit(dict(event='snapshot_object_committed', **asdict(record),
                               encode_cpu_seconds=time.thread_time()-cpu_start,
                               stored_bytes=stored,
                               shared_bytes=self.used))
                return record

    def transition(self, record, tier, *, forecast=False, speculative=False):
        import fcntl
        if tier not in {'ssd', 'shared_raw', 'shared_compressed', 'local_compressed'}:
            raise ValueError('unknown snapshot tier')
        with self._operation():
            with self._object_lock(record.object_id):
                with self.lock:
                    if self.records.get(record.object_id) is not record:
                        return False
                if record.tier == tier:
                    return True
                # Readers keep the lease through VM destruction. No live-page reclaim
                # or backing unlink can charge hidden pinned memory after relocation.
                with (self.registry/(record.object_id+'.lease')).open('r+b') as lease:
                    try:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return False
                    # The object lock serializes writers. Keep the original
                    # readable throughout the copy and only exclude readers
                    # while switching the descriptor. A new restore wins.
                    fcntl.flock(lease, fcntl.LOCK_UN)
                    started, cpu = time.monotonic(), time.thread_time()
                    estimate = (record.data_bytes+index_bytes(record.logical_bytes)
                                if tier == 'shared_raw' else allocated(record.container))
                    recode = self.tiered_encoding and TIER_LEVEL[record.tier] != TIER_LEVEL[tier]
                    if recode and tier in ('shared_compressed', 'local_compressed'):
                        available = (self.headroom() if tier == 'shared_compressed'
                                     else self._local_headroom(record.home_node))
                        estimate = min(record.data_bytes+index_bytes(record.logical_bytes), available)
                        if estimate < index_bytes(record.logical_bytes):
                            return False
                    if not self._fits(tier, estimate, record.home_node):
                        return False
                    target, node = self._destination(record.object_id, tier, record.home_node)
                    published = False
                    try:
                        with self._allocation(tier, estimate, record.home_node):
                            with self._codec():
                                if forecast and self.runtime_warm_promotion:
                                    deadline = self._deadline(record.object_id)
                                    if deadline is None or not self._promotion_due(record, deadline):
                                        return False
                                cancel = None
                                if speculative:
                                    with self.lock:
                                        if self.qos.blocked(promotion=True):
                                            return False
                                        cancel = self._promoting[target] = Event()
                                try:
                                    if recode:
                                        if not self.native.repack(record.container, target, tier != 'shared_raw',
                                                                  node, level=TIER_LEVEL[tier],
                                                                  limit=0 if tier == 'ssd' else estimate):
                                            return False
                                    elif record.encoding == 'zstd' and tier != 'shared_raw':
                                        self.native.copy(record.container, target, node)
                                    else:
                                        self.native.repack(record.container, target,
                                                           tier != 'shared_raw', node)
                                except RuntimeError:
                                    if cancel is None or not cancel.is_set():
                                        raise
                                finally:
                                    if cancel is not None:
                                        with self.lock:
                                            self._promoting.pop(target)
                                if cancel is not None and cancel.is_set():
                                    target.unlink(missing_ok=True)
                                    return False
                            if tier == 'ssd':
                                release_file_cache(target)
                            self.native.verify(target, record.logical_bytes)
                            moved = allocated(target)
                            abort = None
                            if speculative:
                                with self.lock:
                                    if self.qos.blocked(promotion=True):
                                        abort = 'qos_pressure'
                            if forecast:
                                deadline = self._deadline(record.object_id)
                                if deadline is None or not self._promotion_due(record, deadline, copied=True):
                                    abort = 'forecast_changed'
                                with self.lock:
                                    self._promotion_seconds_per_byte.append(
                                        (time.monotonic()-started) / max(moved, 1024**2))
                            try:
                                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                abort = 'reader'
                            if abort:
                                self.emit(dict(event='snapshot_object_move_aborted',
                                    object_id=record.object_id, reason=abort,
                                    moved_bytes=moved, cpu_seconds=time.thread_time()-cpu,
                                    seconds=time.monotonic()-started))
                                target.unlink()
                                return False
                            updated = replace(record, container=str(target.resolve()), tier=tier,
                                              encoding='raw' if tier == 'shared_raw' else 'zstd')
                            atomic_json(self.registry/(record.object_id+'.json'), asdict(updated))
                            previous, previous_tier = Path(record.container), record.tier
                            record.__dict__.update(updated.__dict__)
                            published = True
                            with self.lock:
                                if speculative:
                                    self.qos.promoted(record.object_id, time.monotonic()-started,
                                                      moved, deadline if forecast else time.monotonic())
                                elif tier == 'ssd':
                                    self.qos.feedback(record.object_id, 0, self.restore_rate)
                            previous.unlink()
                    except WarmCapacityError:
                        if not published and forecast and self.runtime_warm_promotion:
                            target.unlink(missing_ok=True)
                            return False
                        raise
                    except BaseException:
                        if not published:
                            target.unlink(missing_ok=True)
                        raise
                    self.emit(dict(event='snapshot_object_tier_changed',
                                   object_id=record.object_id, tier_from=previous_tier,
                                   moved_bytes=moved, cpu_seconds=time.thread_time()-cpu,
                                   seconds=time.monotonic()-started,
                                   tier_to=tier, shared_bytes=self.used))
                    return True

    def register_lineage(self, snapshot, *, owner=None, next_use_expires_at=None,
                         next_use_revision=0, _job=None, **placement):
        with self._operation():
            # Publish before slow I/O. Later forecast revisions must survive commit.
            if owner is not None:
                self.update_next_use(owner, placement.get('next_use'), next_use_expires_at,
                                     revision=next_use_revision)
            token = object()
            with self.lock:
                self._lineage_pins[token] = set()
            try:
                document = json.loads(Path(str(snapshot)+'.lineage.json').read_text())
                result = []
                for layer in document['layers']:
                    source = (Path(layer['external_path']) if layer.get('external_path')
                              else Path(str(snapshot)+'.layers')/layer['name'])
                    key = source_key(source)
                    existing = self._pin_existing(key, token)
                    if existing is not None:
                        result.append(existing)
                    elif not layer.get('external_path'):
                        if owner is not None:
                            with self.lock:
                                deadline, expiry = self.forecasts[owner]
                            placement['next_use'] = (deadline if expiry is None
                                                     or expiry > time.monotonic() else None)
                        # A cancel only discards the uncommitted object. Keep
                        # scanning to pin tagged parents and earlier commits.
                        if _job is not None and _job['stop'].value:
                            _job['cancelled'] = True
                            continue
                        try:
                            result.append(self.register(source, _pin=token,
                                _stop=_job['stop'] if _job is not None else None, **placement))
                        except _PackCancelled:
                            _job['cancelled'] = True
                    # Untagged external files are original templates, never converted.
                    elif len(key) == 32 and '-' not in key:
                        raise RuntimeError(
                            'snapshot lineage references an unknown managed generation')
                with self.lock:
                    if owner is not None:
                        self.owners[owner] = {r.object_id for r in result}
                        if isinstance(owner, tuple) and len(owner) == 2:
                            for record in result:
                                self._object_roles[record.object_id] = owner[1]
                    self._lineage_pins.pop(token, None)
                if owner is not None:
                    self.collect()
                if _job is None:
                    self.make_room(0)
                return result
            except BaseException:
                with self.lock:
                    self._lineage_pins.pop(token, None)
                self.collect()
                raise

    def _encode_estimate(self, work):
        samples = sorted(self._encode_seconds_per_byte)
        cost = samples[(9*len(samples)-1)//10] if samples else 0.
        if len(samples) < 4:
            cost = max(cost, 1/INITIAL_ENCODE_RATE)
        return work * max(cost, 1/self.restore_rate)

    def _drop_queued(self, owner, reason):
        pending = self._lineage_queue.pop(owner)
        self._pending_lineages.pop(owner)
        pending['timing'].update(cancelled=True, reason=reason)
        pending['future'].set_result([])

    def _queue_priority(self, pending, now):
        if self.qos.enabled and now - pending['submitted'] >= 1.:
            return (1, -pending['submitted'])
        return (0, *pending['priority'])

    def _drain_lineages(self):
        while True:
            with self.lock:
                self._lineage_active_owner = None
                while self._lineage_queue and self._lineage_accepting and self.qos.high:
                    self._qos_idle.wait()
                if not self._lineage_queue or not self._lineage_accepting:
                    self._lineage_draining = False
                    return
                now = time.monotonic()
                owner = max(self._lineage_queue, key=lambda key: self._queue_priority(self._lineage_queue[key], now))
                pending = self._lineage_queue[owner]
                placement = pending['placement']
                deadline = placement.get('next_use')
                expiry = placement.get('next_use_expires_at')
                if self._forecast_revisions.get(owner, -1) > placement.get('next_use_revision', 0):
                    deadline, expiry = self.forecasts[owner]
                now = time.monotonic()
                if (deadline is None or (expiry is not None and expiry <= now)
                        or deadline-now < self._encode_estimate(pending['work'])):
                    self._drop_queued(owner, 'window_expired')
                    continue
                self._lineage_queue.pop(owner)
                self._lineage_active_owner = owner
                future = pending['future']
                future.set_running_or_notify_cancel()
            try:
                result = pending['encode']()
            except BaseException as exc:
                with self.lock:
                    if self._lineage_error is None:
                        self._lineage_error = exc
                future.set_exception(exc)
            else:
                future.set_result(result)

    def register_lineage_async(self, snapshot, *, owner, owned_bytes, **placement):
        """Compact a durable native lineage without extending checkpoint time.

        Until publication completes the native files remain authoritative and
        unmodified; successful registration atomically tags each source before
        releasing its redundant staging blocks. Only queued work is replaceable.
        """
        if owner is None:
            raise ValueError('asynchronous lineage registration requires an owner')
        submitted = time.monotonic()
        with self.lock:
            if not self._lineage_accepting:
                raise RuntimeError('snapshot storage is closing')
            previous = self._pending_lineages.get(owner)
            if owner in self._lineage_queue:
                self._drop_queued(owner, 'superseded')
            elif previous is not None:
                raise RuntimeError('snapshot owner already has pending encoding')
            # Only owned, allocated layers are packed. Never price the
            # template, an external ancestor, or the sparse address space.
            work = max(owned_bytes, MIN_ENCODE_WORK)
            estimate = self._encode_estimate(work)
            savings = sorted(self._encode_savings)
            ratio = savings[len(savings)//2] if savings else .5
            priority = (owned_bytes * ratio - index_bytes(owned_bytes), -estimate)
            deadline = placement.get('next_use')
            expiry = placement.get('next_use_expires_at')
            remaining = None if deadline is None else deadline-submitted
            if deadline is None:
                reason = 'next_use_unknown'
            elif self.private_storage != 'predictive':
                reason = 'raw_only'
            elif expiry is not None and expiry <= submitted:
                reason = 'next_use_stale'
            elif not owned_bytes:
                reason = 'no_private_blocks'
            elif remaining < estimate:
                reason = 'idle_window_too_short'
            elif self.qos.blocked():
                reason = 'qos_pressure'
            else:
                reason = None
                if len(self._lineage_queue) >= ENCODE_QUEUE_LIMIT:
                    lowest = min(self._lineage_queue, key=lambda key: self._queue_priority(
                        self._lineage_queue[key], submitted))
                    if (0, *priority) <= self._queue_priority(self._lineage_queue[lowest], submitted):
                        reason = 'queue_full'
                    else:
                        self._drop_queued(lowest, 'lower_savings')
            if reason is not None:
                event = dict(event='snapshot_lineage_encode_skipped', owner=repr(owner),
                    snapshot=str(snapshot), reason=reason, owned_bytes=owned_bytes,
                    estimated_service_seconds=estimate,
                    next_use_remaining_seconds=max(0., remaining) if remaining is not None else None,
                    forecast_expires_in_seconds=(max(0., expiry-submitted)
                        if expiry is not None else None),
                    active_owner=(repr(self._lineage_active_owner)
                        if self._lineage_active_owner is not None else None))
                self.emit(event)
                return False
            timing = dict(stop=C.c_uint(0), cancelled=False)

            def encode():
                timing['started'] = time.monotonic()
                cpu = time.thread_time()
                try:
                    return self.register_lineage(snapshot, owner=owner, _job=timing, **placement)
                finally:
                    timing['cpu_seconds'] = time.thread_time()-cpu

            future = Future()
            pending = dict(future=future, timing=timing, encode=encode, priority=priority,
                           work=work, placement=placement, submitted=submitted)
            self._pending_lineages[owner] = self._lineage_queue[owner] = pending
            if not self._lineage_draining:
                self._lineage_draining = True
                try:
                    self._lineage_pool.submit(self._drain_lineages)
                except BaseException:
                    self._lineage_draining = False
                    self._drop_queued(owner, 'submit_failed')
                    raise

        def completed(done):
            completed_at = time.monotonic()
            elapsed = completed_at-submitted
            started = timing.get('started')
            queue_seconds = max(0., (started or completed_at)-submitted)
            service_seconds = (max(0., completed_at-started)
                               if started is not None else 0.)
            if done.cancelled() or (done.exception() is None and timing['cancelled']):
                self.emit(dict(event='snapshot_lineage_encode_cancelled',
                               owner=repr(owner), snapshot=str(snapshot),
                               reason=timing.get('reason', 'queued'),
                               cpu_seconds=timing.get('cpu_seconds', 0.),
                               queue_seconds=queue_seconds,
                               service_seconds=service_seconds, total_seconds=elapsed))
                return
            error = done.exception()
            if error is not None:
                self.emit(dict(event='snapshot_lineage_encode_failed', owner=repr(owner),
                               snapshot=str(snapshot), queue_seconds=queue_seconds,
                               service_seconds=service_seconds, total_seconds=elapsed,
                               error_type=type(error).__name__, error=str(error)))
                return
            records = done.result()
            with self.lock:
                self._encode_seconds_per_byte.append(service_seconds/work)
            self.emit(dict(event='snapshot_lineage_encode_ready', owner=repr(owner),
                           snapshot=str(snapshot), queue_seconds=queue_seconds,
                           service_seconds=service_seconds, total_seconds=elapsed,
                           object_count=len(records)))

        future.add_done_callback(completed)
        self.emit(dict(event='snapshot_lineage_encode_submitted', owner=repr(owner),
                       snapshot=str(snapshot), owned_bytes=owned_bytes,
                       concurrency=BACKGROUND_ENCODE_CONCURRENCY,
                       estimated_saved_bytes=priority[0],
                       estimated_service_seconds=estimate,
                       next_use_remaining_seconds=max(0., remaining)))
        return True

    def wait_lineage(self, owner, *, cancel_if_queued=False, reason='restore'):
        """Fence publication, or retain raw backing when restore beats encoding."""
        with self.lock:
            if (self.runtime_warm_promotion and cancel_if_queued and reason == 'restore'
                    and isinstance(owner, tuple) and owner[1] == 'runtime'):
                self.forecasts.pop(owner, None)
            pending = self._pending_lineages.get(owner)
            if cancel_if_queued and owner in self._lineage_queue:
                self._drop_queued(owner, reason)
        if pending is None:
            return []
        started = time.monotonic()
        status = 'ok'
        try:
            if cancel_if_queued and not pending['future'].done():
                job = pending['timing']
                job['reason'] = reason
                if reason in ('restore', 'release'):
                    self.native.check(self.native.lib.cb_store_cancel_pack(job['stop']))
            records = pending['future'].result()
            if pending['timing']['cancelled']:
                status = 'cancelled'
            return records
        except BaseException:
            status = 'error'
            raise
        finally:
            with self.lock:
                if self._pending_lineages.get(owner) is pending:
                    self._pending_lineages.pop(owner, None)
            self.emit(dict(event='snapshot_lineage_encode_wait', owner=repr(owner), reason=reason,
                           wait_seconds=time.monotonic()-started, status=status))

    def update_next_use(self, owner, deadline, expires_at, *, revision=None):
        with self.lock:
            if revision is None:
                revision = self._forecast_revisions.get(owner, -1)+1
            if revision < self._forecast_revisions.get(owner, -1):
                return
            if revision == self._forecast_revisions.get(owner):
                return
            self._forecast_revisions[owner] = revision
            self.forecasts[owner] = (deadline, expires_at)

    def _policy_loop(self):
        try:
            # Coalesce frequent GPU revisions. Periodic passes also expire old
            # forecasts; a signal burst must not cause repeated full-store scans.
            while not self._stop.wait(self._placement_interval):
                self.rebalance()
                if time.monotonic()-self._metrics_at >= self._metrics_interval:
                    self.emit(dict(event='snapshot_storage_usage', **self.storage_usage()))
                    self._metrics_at = time.monotonic()
        except BaseException as exc:
            self._policy_error = exc

    def _promote(self, record, deadline, *, deadlines=None, victims=None, blocked=None):
        import fcntl
        with self._object_lock(record.object_id):
            with self.lock:
                if self.records.get(record.object_id) is not record or self.qos.blocked(promotion=True):
                    return False
            estimate = self._promotion_estimate(record)
            amount = estimate['stored']
            if amount > int(self.capacity*self.high)-self.workspace:
                return False
            if not self._promotion_due(record, deadline):
                return False
            # Avoid displacing other snapshots for an object already in use.
            with (self.registry/(record.object_id+'.lease')).open('r+b') as lease:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
        self.make_room(amount, incoming_deadline=deadline, deadlines=deadlines, victims=victims,
                       blocked=blocked)
        if self.capacity-self.headroom()+amount > self.capacity*self.high:
            return False
        return self.transition(record, 'shared_compressed', forecast=deadlines is not None,
                               speculative=self.qos.enabled)

    def rebalance(self):
        """Earlier valid forecasts may replace later idle backing objects."""
        if self.encoded_placement == 'ssd':
            return
        with self._operation(), self._placement_lock:
            deadlines = self._deadlines()
            with self.lock:
                self.qos.expire(self.restore_rate)
                records = [] if self.qos.blocked(promotion=True) else list(self.records.values())
            if not records:
                self.make_room(0, deadlines=deadlines)
                return
            victims = sorted((r for r in records if r.tier.startswith('shared_')),
                             key=lambda r: deadlines.get(r.object_id, float('inf')), reverse=True)
            candidates = [(deadlines[r.object_id], r) for r in records
                          if r.tier == 'ssd' and r.object_id in deadlines]
            blocked = set()
            def priority(item):
                deadline, record = item
                if self.runtime_warm_promotion and self._object_roles.get(record.object_id) == 'runtime':
                    estimate = self._promotion_estimate(record)
                    gain = estimate['saved_seconds'] - estimate['copy_seconds']
                    return -gain / max(estimate['stored'], 1), deadline
                return 0., deadline

            ranked = sorted(candidates, key=priority)
            if self.qos.enabled:
                with self.lock:
                    groups = self.qos.fair_order(ranked, self.owners)
            else:
                groups = [(None, ranked)]
            for owner, group in groups:
                for deadline, record in group:
                    moved = self._promote(record, deadline, deadlines=deadlines, victims=victims, blocked=blocked)
                    if moved and self.qos.enabled:
                        self.qos.ages[owner] = 0
                        break
            self.make_room(0, deadlines=deadlines)

    def storage_usage(self):
        """Backing-only measurements; VM residency is reported by its cgroup."""
        import fcntl
        result = dict(shared_allocated_bytes=0, local_allocated_bytes=0, ssd_allocated_bytes=0,
                      ssd_cached_bytes=0, pinned_shared_bytes=0, pinned_local_bytes=0,
                      pinned_ssd_cached_bytes=0, workspace_reserved_bytes=self.workspace)
        with self._operation():
            with self.lock:
                records = list(self.records.values())
            for record in records:
                with self._object_lock(record.object_id):
                    with self.lock:
                        if self.records.get(record.object_id) is not record:
                            continue
                    size = allocated(record.container)
                    tier = 'shared' if record.tier.startswith('shared_') else (
                        'local' if record.tier == 'local_compressed' else 'ssd')
                    result[tier+'_allocated_bytes'] += size
                    cached = file_resident_bytes(record.container) if tier == 'ssd' else 0
                    result['ssd_cached_bytes'] += cached
                    with (self.registry/(record.object_id+'.lease')).open('r+b') as lease:
                        try:
                            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            result['pinned_'+tier+(
                                '_cached_bytes' if tier == 'ssd' else '_bytes')] += (
                                cached if tier == 'ssd' else size)
        if self.qos.enabled:
            with self.lock:
                result.update(self.qos.metrics())
        return result

    def _deadline(self, key):
        return self._deadlines().get(key)

    def _deadlines(self):
        now = time.monotonic()
        values = {}
        with self.lock:
            for owner, keys in self.owners.items():
                deadline, expiry = self.forecasts.get(owner, (None, None))
                if deadline is not None and (expiry is None or expiry > now):
                    for key in keys:
                        values[key] = min(values.get(key, float('inf')), deadline)
        return values

    def make_room(self, amount, *, incoming_deadline=None, deadlines=None, victims=None, blocked=None):
        with self._operation(), self._placement_lock:
            def over_capacity():
                return self.pool is not None and self.pool.accounted_bytes > self.pool.capacity_bytes
            def pressure_bytes():
                return self.capacity-self.headroom()
            def enough():
                return (self.headroom() >= amount and not over_capacity()
                        and (incoming_deadline is None or pressure_bytes()+amount <= self.capacity*self.high))
            if enough() and pressure_bytes() <= self.capacity*self.high:
                return 0
            before = self.used
            if blocked is None:
                blocked = set()
            if deadlines is None:
                deadlines = self._deadlines()
            if victims is not None:
                candidates = victims
            else:
                with self.lock:
                    records = list(self.records.values())
                candidates = sorted(records,
                    key=lambda r: deadlines.get(r.object_id, float('inf')), reverse=True)
            for record in candidates:
                if record.object_id in blocked or not record.tier.startswith('shared_'):
                    continue
                deadline = deadlines.get(record.object_id)
                if incoming_deadline is not None and deadline is not None and deadline <= incoming_deadline:
                    break  # Remaining candidates have an even earlier deadline.
                cost = self._cost(allocated(record.container), record.data_bytes)
                if deadline is not None and deadline-time.monotonic() <= cost:
                    blocked.add(record.object_id)
                    continue
                if record.tier == 'shared_raw':
                    self.transition(record, 'shared_compressed')
                if not enough() or (incoming_deadline is None and pressure_bytes() > self.capacity*self.low):
                    if not self.transition(record, 'local_compressed'):
                        if not self.transition(record, 'ssd'):
                            blocked.add(record.object_id)
                if enough() and (incoming_deadline is not None or pressure_bytes() <= self.capacity*self.low):
                    break
            return max(0, before-self.used)

    def reclaim_for_borrow(self, amount):
        return self.make_room(amount)

    def collect(self):
        import fcntl
        with self._operation():
            with self.lock:
                # Most objects remain referenced. Exclude these before
                # acquiring per-object locks (a migration may be in flight).
                # Recheck the rest under their lock before unlinking.
                referenced = set().union(*self.owners.values(), *self._lineage_pins.values())
                candidates = [(k, r) for k, r in self.records.items() if k not in referenced]
            for key, record in candidates:
                with self._object_lock(key):
                    with self.lock:
                        if self.records.get(key) is not record:
                            continue
                        referenced = set().union(*self.owners.values()) if self.owners else set()
                        if self._lineage_pins:
                            referenced.update(*self._lineage_pins.values())
                    if key in referenced:
                        continue
                    with (self.registry/(key+'.lease')).open('r+b') as lease:
                        try:
                            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            continue
                        Path(record.container).unlink()
                        (self.registry/(key+'.json')).unlink()
                        with self.lock:
                            if self.records.get(key) is record:
                                del self.records[key]
                                self._object_roles.pop(key, None)
                                self._object_reads.pop(key, None)
                                self._layer_late.pop(key, None)
                                self.qos.feedback(key, 0, self.restore_rate)
            self._account()

    def release_owner(self, owner):
        try:
            # Releasing an owner removes its snapshot immediately afterwards;
            # packing work that has not started has no value.
            self.wait_lineage(owner, cancel_if_queued=True, reason='release')
        finally:
            with self._operation():
                with self.lock:
                    self.owners.pop(owner, None); self.forecasts.pop(owner, None)
                    self._forecast_revisions.pop(owner, None)
                self.collect()

    def attach_tracker(self, storage, sample_every=8, sample_pages=4096, max_windows=8,
                       window_seconds=.1):
        from types import SimpleNamespace
        from clawbox.experiments.tool_access import ToolAccessHistory, LinuxAccessBackend, BackgroundAccessHistory
        post_restore = self.restore_fault_history
        tracker = ToolAccessHistory(SimpleNamespace(access_history_steps=3,
            runtime_history=self.runtime_history,
            access_sample_every=1 if post_restore else sample_every, access_max_windows=max_windows,
            access_window_seconds=window_seconds), self.emit,
            backend=LinuxAccessBackend(Path(storage)/'xfs', max_pages=sample_pages))
        self.tracker = BackgroundAccessHistory(tracker, self.emit, post_restore_only=post_restore)

    def _arm_fault_windows(self, vm, snapshot, layers):
        import fcntl
        windows = []
        self.discard_fault_epoch(vm)
        seen = set()
        with ExitStack() as cleanup:
            for layer in layers:
                if not layer.get('ranges'):
                    continue
                source = layer_path(snapshot, layer)
                key = managed_key(source) if self.private_storage == 'predictive' else None
                if key is not None:
                    # Pin the published container until the VM has opened it.
                    # A concurrent copy can finish but cannot switch descriptors.
                    lease = cleanup.enter_context((self.registry/(key+'.lease')).open('rb'))
                    fcntl.flock(lease, fcntl.LOCK_SH)
                    with self.lock:
                        source = Path(self.records[key].container)
                    size = self.native.lib.cb_packed_fault_window_bytes()
                elif layer.get('external_path'):
                    continue  # Never put a trace beside a shared template.
                else:
                    size = self.native.lib.cb_fault_window_bytes()
                path = Path(str(source) + '.fault-window')
                if path in seen:
                    continue
                seen.add(path)
                with path.open('xb') as f:
                    cleanup.callback(path.unlink, missing_ok=True)
                    f.truncate(size)
                profile = Path(str(path)+'.v1')
                with profile.open('xb') as stream:
                    cleanup.callback(profile.unlink, missing_ok=True)
                    stream.truncate(PROFILE.size)
                windows.append((path, layer['ranges'], key, allocated(source).bit_length()))
            self._fault_windows[vm.sandbox_id] = windows, cleanup.pop_all()

    def tracks_restore_faults(self, vm):
        return (self.restore_fault_history or (getattr(vm, 'role', None) == 'runtime' and self.runtime_history)
                or (self.private_storage == 'predictive' and self.qos.enabled))

    def observe_restore_faults(self, vm):
        if not self.tracks_restore_faults(vm):
            return
        pages = set()
        anchors = {} if hasattr(self, 'tracker') else None
        attached = 0
        counters = [0] * 8
        packed = 0
        windows, cleanup = self._fault_windows.pop(vm.sandbox_id, ([], ExitStack()))
        epoch = FaultEpoch(getattr(vm, '_generation', None))
        with cleanup, epoch.cleanup:
            for path, ranges, key, size_bucket in windows:
                # Offset+1 leaves zero as the sentinel for unused entries.
                words = epoch.attach(path)
                if words is None:
                    continue  # the layer can be completely superseded
                attached += 1
                epoch.keys.append(key)
                if vm.role == 'runtime' and self.runtime_warm_promotion:
                    epoch.runtime_layers.append((key, size_bucket, words[1026]))
                packed += len(words) == 1032
                if self.private_storage == 'predictive':
                    demand_bytes = words[1026]
                    with self.lock:
                        bucket = (vm.role, size_bucket)
                        self._bucket_reads.setdefault(bucket, deque(maxlen=32)).append(demand_bytes)
                        if key is not None:
                            self._object_roles[key] = vm.role
                            self._object_reads.setdefault(key, deque(maxlen=8)).append((demand_bytes, words[1029]))
                lookup = fault_lookup(ranges)
                for i, value in enumerate(words[1024:]):
                    counters[i] += value
                for word in words[1:1024]:
                    if not word:
                        break
                    offset = word - 1
                    gpa = lookup(offset)
                    pages.add(gpa)
                    if anchors is not None:
                        # The guest address of the file block need not be 64 KiB
                        # aligned. Keep a real faulting address as the hint.
                        anchors.setdefault(gpa - offset % BLOCK, gpa)
            verified = epoch.sample('verified')
            if attached:
                epoch.cleanup = epoch.cleanup.pop_all()
                with self.lock:
                    self._fault_epochs[vm.sandbox_id] = epoch
        if pages:
            with self.lock:
                if anchors:
                    self._boot_history.setdefault((vm.role, vm.template), deque(maxlen=8)).append(anchors)
                if self.private_storage == 'predictive':
                    self._boot_read_bytes.append(counters[2])
        self.emit(dict(event='restore_fault_sample', sandbox_id=vm.sandbox_id, role=vm.role,
                       private_layers=len(windows), attached_layers=attached, packed_layers=packed,
                       pages=len(pages), demand_decode_s=counters[6]/1e9, prefetch_decode_s=counters[7]/1e9,
                       demand_faults=counters[0], demand_service_s=counters[1]/1e9,
                       demand_read_bytes=counters[2], prefetch_ranges=counters[3],
                       prefetch_service_s=counters[4]/1e9, prefetch_read_bytes=counters[5], **verified))

    def discard_fault_epoch(self, vm):
        with self.lock:
            epoch = self._fault_epochs.pop(vm.sandbox_id, None)
            if epoch is not None:
                epoch.cleanup.close()

    def fault_stage(self, vm, stage):
        with self.lock:
            epoch = self._fault_epochs.get(vm.sandbox_id)
            if epoch is None:
                return {}
            if epoch.generation != vm._generation:
                self.discard_fault_epoch(vm)
                return {}
            if stage != 'steady' and (epoch.stage, stage) not in {('verified', 'relay'), ('relay', 'tool_q')}:
                return {}
            report = epoch.sample(stage)
            if stage == 'steady':
                for key, (legacy, _) in zip(epoch.keys, epoch.layers):
                    if key in self.qos.pending:
                        self.qos.feedback(key, memoryview(legacy).cast('Q')[1026], self.restore_rate)
                if vm.role == 'runtime':
                    self._runtime_late.append(max(0, epoch.previous['physical_read_bytes'] - epoch.verified_bytes))
                    for (legacy, _), (key, bucket, verified) in zip(epoch.layers, epoch.runtime_layers):
                        late = max(0, memoryview(legacy).cast('Q')[1026] - verified)
                        self._bucket_late.setdefault(bucket, deque(maxlen=32)).append(late)
                        if key in self.records:
                            self._layer_late.setdefault(key, deque(maxlen=8)).append(late)
                self.discard_fault_epoch(vm)
        self.emit(dict(event='snapshot_uffd_stage', sandbox_id=vm.sandbox_id, role=vm.role, **report))
        return report

    def prepare_prefetch(self, vm, path, budget_bytes):
        """Queue best-effort work; neither pause nor restore waits for its result."""
        if not path or not (budget_bytes or self.tracks_restore_faults(vm)):
            return None
        if not self._plan_slots.acquire(blocking=False):
            return None
        key = (vm.sandbox_id, vm._generation, str(path), budget_bytes)
        try:
            future = self._plan_pool.submit(self._prepare_prefetch, vm, key)
        except RuntimeError:
            self._plan_slots.release()
            return None
        future.add_done_callback(lambda _: self._plan_slots.release())
        return future

    def _prepare_prefetch(self, vm, key):
        sandbox, generation, path, budget = key
        sidecar = Path(path+'.lineage.json')
        try:
            identity = _identity(sidecar)
            if identity[-1] > 16 << 20 or budget > 128 << 20:
                return False
            document = planning_document(sidecar, prefetch=bool(budget))
            plans = {}
            if budget:
                latest = getattr(self.tracker, 'latest_profile_key', lambda _: None)(vm)
                for profile_key in dict.fromkeys((None, latest)):
                    plans[profile_key] = self._build_plan(vm, Path(path), document, budget, profile_key)
            if (vm.sandbox_id, vm._generation) != (sandbox, generation) or _identity(sidecar) != identity:
                return False
            layers = [layer for layer in document['layers'] if layer.get('ranges')]
            weight = identity[-1] + sum(128*len(plan.pages.selected) + len(plan.hints)
                                       for plan in plans.values())
            with self.lock:
                self._plans[key] = identity, layers, plans, weight
                self._plans.move_to_end(key)
                while len(self._plans) > 16 or sum(entry[3] for entry in self._plans.values()) > 64 << 20:
                    self._plans.popitem(last=False)
            return True
        except (OSError, ValueError, KeyError, RuntimeError):
            return False

    def _cached_plan(self, vm, path, budget, profile_key):
        generation = getattr(vm, '_generation', None)
        if generation is None:
            return None
        key = (vm.sandbox_id, generation, path, budget)
        with self.lock:
            entry = self._plans.get(key)
            if entry is None:
                return None
            self._plans.move_to_end(key)
        identity, layers, plans, _ = entry
        if _identity(Path(path+'.lineage.json')) != identity:
            return None
        if not budget:
            return layers, None
        source = self.tracker.profile_source(vm, profile_key)
        plan = plans.get(None if source == 'vm_history' else profile_key)
        if plan is None or plan.metrics['profile_source'] != source:
            return None
        return layers, plan

    def prefetch(self, vm, budget_bytes, profile_key=None):
        started = time.monotonic()
        path = vm._replica_memory_path
        if not path:
            return
        snapshot = Path(path)
        if not budget_bytes:
            Path(path+'.managed-hot.json').unlink(missing_ok=True)
            if self.tracks_restore_faults(vm):
                cached = self._cached_plan(vm, path, 0, None)
                layers = cached[0] if cached else fault_layers(Path(path+'.lineage.json'))
                self._arm_fault_windows(vm, snapshot, layers)
            return
        cpu_started = time.thread_time()
        cached = self._cached_plan(vm, path, budget_bytes, profile_key)
        if cached:
            layers, plan = cached
        else:
            document = planning_document(Path(path+'.lineage.json'), prefetch=True)
            layers = document['layers']
            plan = self._build_plan(vm, snapshot, document, budget_bytes, profile_key)
        hints = Path(path+'.managed-hot.json')
        temporary = hints.with_name(hints.name+'.pending')
        temporary.write_bytes(plan.hints)
        os.replace(temporary, hints)
        if self.tracks_restore_faults(vm):
            self._arm_fault_windows(vm, snapshot, layers)
        self.tracker.register_prefetch(vm, plan.pages, profile_key=profile_key,
                                       profile_source=plan.metrics['profile_source'])
        self.emit(dict(event='snapshot_hot_prefetch_planned', sandbox_id=vm.sandbox_id,
                       prefetch_profile='role', planning_s=time.monotonic()-started,
                       planning_cpu_s=time.thread_time()-cpu_started, plan_cache_hit=bool(cached),
                       role=getattr(vm, 'role', None), tool_profile_key=profile_key, **plan.metrics))

    def _build_plan(self, vm, snapshot, document, budget_bytes, profile_key):
        hot = self.tracker.profile(vm, profile_key)
        profile_source = self.tracker.profile_source(vm, profile_key)
        learned = {}
        validated = {}
        if self.tracks_restore_faults(vm):
            with self.lock:
                history = tuple(self._boot_history.get((vm.role, vm.template), ()))
            # The first fault anywhere in a block can populate its siblings.
            # Count independent restores, even when different pages faulted
            # first. Resolve the most recent real fault for each promising
            # block. Some hot blocks can be absent in the new generation.
            if len(history) >= 2:
                votes = Counter()
                latest = {}
                for sample in history:
                    votes.update(sample.keys())
                    latest.update(sample)
                limit = 4 * ((budget_bytes + BLOCK - 1) // BLOCK)
                learned = {latest[k]: (k, n) for k, n in votes.most_common(limit) if n >= 2}
        # Group even disjoint GPA hints
        # for the same open layer and file block together so no intervening
        # read can evict it. Charge the full read, including unused pages.
        lookup = page_lookup(snapshot, document) if hot or learned else None
        private = {}
        blocks = {}
        weights = {}
        private_hot_pages = set()
        candidates = hot.keys() | learned.keys() if learned else hot
        for gpa in candidates:
            if type(gpa) is not int or gpa < 0 or gpa % ALIGN:
                raise ValueError('candidate GPAs must be nonnegative chunk-aligned integers')
            location = lookup(gpa)
            if location is None:
                continue
            index, source, offset = location
            if index not in private:
                layer = document['layers'][index]
                private[index] = (not layer.get('external_path') or layer.get('managed')
                                  or source_key(source) in self.records)
            if not private[index]:
                continue
            key = (index, offset // BLOCK)
            weight = hot.get(gpa, 0)
            first = gpa - offset % BLOCK
            prior = learned.get(gpa)
            if prior and prior[0] == first:
                weight += prior[1]
                validated[gpa] = (key, prior[1])
            if not weight:
                continue
            private_hot_pages.add(gpa)
            if key not in blocks:
                blocks[key] = set()
            blocks[key].add(first)
            weights[key] = weights.get(key, 0) + weight

        # Rank accumulated evidence per read, then expand only the winners.
        # An intervening newer delta can own a hole in an older block.
        selected_pages = set()
        selected = []
        selected_blocks = read_bytes = 0
        logical = document['logical_bytes']
        def rank(k):
            return -weights[k], k
        # Full-sized reads all cost the same. With a short final block the
        # complete order is needed to find candidates fitting a residual budget.
        ranked = (nsmallest(budget_bytes // BLOCK, weights, key=rank)
                  if logical % BLOCK == 0 else sorted(weights, key=rank))
        for key in ranked:
            cost = min(BLOCK, logical - key[1] * BLOCK)
            if cost > budget_bytes - read_bytes:
                continue
            pages = set()
            for first in blocks[key]:
                for gpa in range(max(0, first), first + cost, ALIGN):
                    location = lookup(gpa)
                    if location and (location[0], location[2] // BLOCK) == key:
                        pages.add(gpa)
            # Aliased GPAs can consume more VM memory than the read itself.
            remaining = budget_bytes // ALIGN - len(selected_pages)
            if len(pages) > remaining:
                pages = sorted(pages, key=lambda g: (
                    -hot.get(g, 0) - validated.get(g, (None, 0))[1], g))[:remaining]
            selected_pages.update(pages)
            selected_blocks += 1
            read_bytes += cost
            runs = []
            for gpa in sorted(pages):
                if runs and runs[-1][0] + runs[-1][1] == gpa:
                    runs[-1] = (runs[-1][0], runs[-1][1] + ALIGN)
                else:
                    runs.append((gpa, ALIGN))
            selected.extend(runs)
            if read_bytes == budget_bytes or len(selected_pages) * ALIGN == budget_bytes:
                break
        predicted_pages = selected_pages & private_hot_pages
        pages = PreparedPages(frozenset(selected_pages), frozenset(predicted_pages),
                              frozenset(selected_pages-predicted_pages))
        metrics = dict(restore_fault_pages=len(selected_pages.intersection(validated)),
                       profile_source=profile_source,
                       hot_pages=len(candidates), private_hot_pages=len(private_hot_pages),
                       candidate_storage_blocks=len(weights),
                       recurring_fault_blocks=len({key for key, _ in validated.values()}),
                       fully_selected_storage_blocks=selected_blocks,
                       planned_pages=len(selected_pages),
                       predicted_planned_pages=len(predicted_pages),
                       spatial_prefetch_pages=len(pages.spatial),
                       planned_bytes=len(selected_pages)*ALIGN, planned_read_bytes=read_bytes,
                       budget_bytes=budget_bytes)
        hints = ([{'gpa': gpa, 'length': length, 'async': True} for gpa, length in selected]
                 if self.async_uffd_prefetch else selected)
        return _Plan(json.dumps(hints).encode(), pages, metrics)

    def clear_prefetch(self, vm):
        pending = self._fault_windows.pop(vm.sandbox_id, None)
        if pending is not None:
            pending[1].close()
        path = vm._replica_memory_path
        if path:
            Path(path+'.managed-hot.json').unlink(missing_ok=True)

    def check(self):
        if self._lineage_error is not None:
            raise RuntimeError('snapshot lineage encoding failed') from self._lineage_error
        if self._policy_error is not None:
            raise RuntimeError('snapshot placement failed') from self._policy_error
        if hasattr(self, 'tracker'):
            self.tracker.check()

    def close(self):
        import fcntl, shutil
        from contextlib import ExitStack
        self._plan_pool.shutdown(wait=True, cancel_futures=True)
        with self.lock:
            self._plans.clear()
            self._lineage_accepting = False
            self._qos_idle.notify_all()
            for owner in list(self._lineage_queue):
                self._drop_queued(owner, 'shutdown')
            pending = list(self._pending_lineages.values())
        lineage_error = None
        for item in pending:
            if item['future'].cancel():
                continue
            try:
                item['future'].result()
            except BaseException as exc:
                lineage_error = lineage_error or exc
        self._lineage_pool.shutdown(wait=True)
        with self.lock:
            for epoch in self._fault_epochs.values():
                epoch.cleanup.close()
            self._fault_epochs.clear()
            for _, cleanup in self._fault_windows.values():
                cleanup.close()
            self._fault_windows.clear()
            self._pending_lineages.clear()
        self._stop.set()
        with self._lifecycle:
            self._closing = True
            while self._active_operations:
                self._lifecycle.wait()
        if self._policy_thread is not None:
            self._policy_thread.join()
        if hasattr(self, 'tracker'):
            self.tracker.close()
        with ExitStack() as stack:
            for path in self.registry.glob('*.lease'):
                lease = stack.enter_context(path.open('r+b'))
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    with self._lifecycle:
                        self._closing = False
                    raise RuntimeError('stop owned VMs before closing snapshot storage') from exc
            if self.config_path:
                self.config_path.unlink(missing_ok=True)
            for path in self._store_dirs:
                shutil.rmtree(path)
            self.records.clear(); self.charges.clear(); self._lineage_pins.clear()
            self._object_locks.clear()
            if self.pool is not None:
                self.pool.set_managed_store_charge(0); self.pool.managed_store_reclaim = None
                self.pool.managed_store_pressure = None
            if self.qos.board is not None:
                self.qos.board.close()
            if self.guard:
                self.guard.close(); self.guard = None
        if lineage_error is not None:
            raise RuntimeError('snapshot lineage encoding failed during shutdown') from lineage_error
