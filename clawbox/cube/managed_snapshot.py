"""Idle snapshot placement. Python never handles VM page faults.

Only private checkpoint increments are managed. Original template pages remain
on the native mapping path. Restores allocate private local VM memory in C.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
import ctypes as C
from dataclasses import dataclass, asdict, replace
from threading import RLock
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

BLOCK = 65536
ALIGN = 4096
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
        self.lib.cb_store_open.argtypes = [C.c_char_p]
        self.lib.cb_store_open.restype = C.c_void_p
        self.lib.cb_store_close.argtypes = [C.c_void_p]

    def check(self, result):
        if result:
            raise RuntimeError(self.lib.cb_store_error().decode())

    def pack(self, source, destination, compress, node=-1):
        with bind_memory(node):
            self.check(self.lib.cb_store_pack(os.fsencode(source), os.fsencode(destination), compress))

    def repack(self, source, destination, compress, node=-1):
        with bind_memory(node):
            self.check(self.lib.cb_store_repack(os.fsencode(source), os.fsencode(destination), compress))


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


class SnapshotStore:
    @classmethod
    def for_experiment(cls, resources, artifact_root, run_id, *, pool, emit):
        settings = resources.managed_snapshot
        if not (resources.warm_snapshot_root and resources.cold_snapshot_root
                and resources.warm_numa_node is not None and resources.warm_memory_capacity_mib >= 4):
            raise ValueError('snapshots require tmpfs warm_snapshot_root, disk cold_snapshot_root, '
                             'warm_numa_node and warm_memory_capacity_mib >= 4; apply the host layout')
        nodes = [n.numa_node for n in resources.compute_nodes] or [resources.local_numa_node]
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
        kind = subprocess.check_output(['findmnt', '-n', '-o', 'FSTYPE', '--target',
            str(Path(resources.cold_snapshot_root).resolve(strict=True))], text=True).strip()
        if kind in {'tmpfs', 'ramfs'}:
            raise ValueError('cold_snapshot_root must be disk backed')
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
            restore_rate=settings.ssd_restore_mib_per_second*1024**2)
        result.attach_tracker(resources.cubelet_storage_root, settings.access_sample_every,
                              settings.access_sample_pages, settings.access_max_windows)
        return result

    def __init__(self, *, library, root, shared_root, cold_root, shared_node,
                 capacity_bytes, pool=None, emit=lambda _: None, local_roots=None,
                 local_capacity_bytes=0, high=.9, low=.75,
                 reclaim_rate=1024*1024**2, restore_rate=512*1024**2):
        self.native = NativeStore(library)
        self.root, self.shared, self.cold = map(Path, (root, shared_root, cold_root))
        self.registry = self.root/'objects'
        self.local_roots = {int(n): Path(p) for n, p in (local_roots or {}).items()}
        for path in (self.registry, self.shared, self.cold, *self.local_roots.values()):
            path.mkdir(parents=True, exist_ok=False)
        self.shared_node, self.capacity, self.pool = shared_node, capacity_bytes, pool
        self.local_capacity = local_capacity_bytes
        self.high, self.low = high, low
        if not 0 < low < high < 1:
            raise ValueError('snapshot watermarks require 0 < low < high < 1')
        self.reclaim_rate, self.restore_rate = reclaim_rate, restore_rate
        self.emit, self.lock = emit, RLock()
        # One low-frequency codec operation at a time bounds temporary memory.
        # No VM fault takes this lock or communicates with this controller.
        self.operations = RLock()
        self.workspace = min(16*1024**2, capacity_bytes//4)
        self.records, self.charges, self.owners, self.forecasts = {}, {}, {}, {}
        self.pending = 0
        self.guard = None
        self.config_path = None
        if pool is not None:
            pool.set_managed_store_charge(self.workspace)
            pool.managed_store_reclaim = self.reclaim_for_borrow
        import psutil
        atomic_json(self.root/'store.json', dict(
            owner=dict(pid=os.getpid(), create_time=psutil.Process().create_time()),
            directories=[str(p.resolve()) for p in (self.shared, self.cold, *self.local_roots.values())]))

    @property
    def used(self):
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
    def _allocation(self, tier, amount):
        reserve = amount if tier.startswith('shared_') else 0
        with self.lock:
            if reserve > self.headroom():
                raise RuntimeError('shared snapshot reservation no longer fits')
            if self.pool is not None:
                self.pool.set_managed_store_charge(self.used+self.pending+reserve)
            self.pending += reserve
        try:
            yield
        finally:
            with self.lock:
                self.pending -= reserve
                self._account()

    def start(self, config_path=CONFIG_PATH):
        import fcntl
        self.guard = open('/run/clawbox-snapshot-store.lock', 'a')
        try:
            fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if config_path.exists():
                raise RuntimeError(f'{config_path} already exists; stop owned VMs and clean the previous run')
            atomic_json(config_path, dict(library=self.native.path, registry=str(self.registry.resolve())))
            self.config_path = config_path
        except BaseException:
            self.guard.close(); self.guard = None
            raise

    def _destination(self, key, tier, home_node):
        if tier.startswith('shared_'):
            return self.shared/(key+'-'+uuid.uuid4().hex+'.pack'), self.shared_node
        if tier == 'local_compressed':
            return self.local_roots[home_node]/(key+'-'+uuid.uuid4().hex+'.pack'), home_node
        if tier == 'ssd':
            return self.cold/(key+'-'+uuid.uuid4().hex+'.pack'), -1
        raise ValueError('unknown snapshot tier')

    def _fits(self, tier, size, home_node):
        if tier.startswith('shared_'):
            return size <= self.headroom()
        if tier == 'local_compressed':
            return home_node in self.local_roots and size <= self.local_capacity-sum(
                allocated(r.container) for r in self.records.values()
                if r.tier == tier and r.home_node == home_node)
        return tier == 'ssd'

    def register(self, source, *, home_node=None, next_use=None):
        path = Path(source)
        with self.operations:
            key = source_key(path)
            if key in self.records:
                return self.records[key]
            if len(key) == 32 and '-' not in key:
                raise RuntimeError('unknown managed snapshot generation')
            size = path.stat().st_size
            if not size or size % ALIGN:
                raise ValueError('RAM increment must be nonempty and 4 KiB aligned')
            if 2*(ALIGN+((size+BLOCK-1)//BLOCK*24+ALIGN-1)//ALIGN*ALIGN)+3*BLOCK > self.workspace:
                raise ValueError('snapshot index exceeds codec workspace; increase shared capacity')
            key = uuid.uuid4().hex
            # Small/soon-returning deltas avoid compression if memory fits.
            upper = size+ALIGN+((size+BLOCK-1)//BLOCK*24+ALIGN-1)//ALIGN*ALIGN
            remaining = None if next_use is None else max(0., next_use-time.monotonic())
            raw = remaining is not None and remaining < size/self.reclaim_rate+size/self.restore_rate
            tier = 'shared_raw' if raw and self._fits('shared_raw', upper, home_node) else 'ssd'
            target, node = self._destination(key, tier, home_node)
            with self._allocation(tier, upper):
                self.native.pack(path, target, tier != 'shared_raw', node)
                record = ObjectRecord(key, str(target.resolve()), size, tier,
                                      'raw' if tier == 'shared_raw' else 'zstd', str(path.resolve()), home_node, next_use)
                # Publish representation before replacing staging data with its tag.
                (self.registry/(key+'.lease')).touch()
                atomic_json(self.registry/(key+'.json'), asdict(record))
                os.setxattr(path, 'user.clawbox.object', key.encode())
                with self.lock:
                    self.records[key] = record
            lib = C.CDLL(None, use_errno=True)
            lib.fallocate.argtypes = [C.c_int, C.c_int, C.c_longlong, C.c_longlong]
            with path.open('r+b', buffering=0) as stream:
                if lib.fallocate(stream.fileno(), 3, 0, size):
                    raise OSError(C.get_errno(), 'release committed staging pages')
            if tier == 'ssd' and next_use is not None:
                for candidate in ('shared_compressed', 'local_compressed'):
                    if self.transition(record, candidate):
                        break
            self.emit(dict(event='snapshot_object_committed', **asdict(record), shared_bytes=self.used))
            return record

    def transition(self, record, tier):
        import fcntl
        if tier not in {'ssd', 'shared_raw', 'shared_compressed', 'local_compressed'}:
            raise ValueError('unknown snapshot tier')
        with self.operations:
            if record.tier == tier:
                return True
            # Readers keep the lease through VM destruction. No live-page reclaim
            # or backing unlink can charge hidden pinned memory after relocation.
            with (self.registry/(record.object_id+'.lease')).open('r+b') as lease:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                estimate = (record.logical_bytes+2*ALIGN+((record.logical_bytes+BLOCK-1)//BLOCK*24)
                            if tier == 'shared_raw' else allocated(record.container))
                if not self._fits(tier, estimate, record.home_node):
                    return False
                target, node = self._destination(record.object_id, tier, record.home_node)
                with self._allocation(tier, estimate):
                    self.native.repack(record.container, target, tier != 'shared_raw', node)
                    updated = replace(record, container=str(target.resolve()), tier=tier,
                                      encoding='raw' if tier == 'shared_raw' else 'zstd')
                    atomic_json(self.registry/(record.object_id+'.json'), asdict(updated))
                    previous, previous_tier = Path(record.container), record.tier
                    record.__dict__.update(updated.__dict__)
                    previous.unlink()
                self.emit(dict(event='snapshot_object_tier_changed', object_id=record.object_id,
                               tier_from=previous_tier, tier_to=tier, shared_bytes=self.used))
                return True

    def register_lineage(self, snapshot, *, owner=None, **placement):
        with self.operations:
            document = json.loads(Path(str(snapshot)+'.lineage.json').read_text())
            result = []
            for layer in document['layers']:
                source = Path(layer['external_path']) if layer.get('external_path') else Path(str(snapshot)+'.layers')/layer['name']
                key = source_key(source)
                if key in self.records:
                    result.append(self.records[key])
                elif not layer.get('external_path'):
                    result.append(self.register(source, **placement))
                # Untagged external files are original templates, never converted.
                elif len(key) == 32 and '-' not in key:
                    raise RuntimeError('snapshot lineage references an unknown managed generation')
            if owner is not None:
                with self.lock:
                    self.owners[owner] = {r.object_id for r in result}
                    self.forecasts[owner] = (placement.get('next_use'), None)
                self.collect()
            self.make_room(0)
            return result

    def update_next_use(self, owner, deadline, expires_at):
        with self.lock:
            self.forecasts[owner] = (deadline, expires_at)

    def _deadline(self, key):
        now = time.monotonic()
        with self.lock:
            values = [deadline for owner, keys in self.owners.items() if key in keys
                for deadline, expiry in [self.forecasts.get(owner, (None, None))]
                if deadline is not None and (expiry is None or expiry > now)]
        return min(values) if values else None

    def make_room(self, amount):
        with self.operations:
            if self.headroom() >= amount and self.used <= self.capacity*self.high:
                return 0
            before = self.used
            candidates = sorted(list(self.records.values()),
                key=lambda r: self._deadline(r.object_id) or float('inf'), reverse=True)
            for record in candidates:
                if not record.tier.startswith('shared_'):
                    continue
                deadline = self._deadline(record.object_id)
                cost = allocated(record.container)/self.reclaim_rate+record.logical_bytes/self.restore_rate
                if deadline is not None and deadline-time.monotonic() <= cost:
                    continue
                if record.tier == 'shared_raw':
                    self.transition(record, 'shared_compressed')
                if self.headroom() < amount or self.used > self.capacity*self.low:
                    if not self.transition(record, 'local_compressed'):
                        self.transition(record, 'ssd')
                if self.headroom() >= amount and self.used <= self.capacity*self.low:
                    break
            return max(0, before-self.used)

    def reclaim_for_borrow(self, amount):
        return self.make_room(amount)

    def collect(self):
        import fcntl
        with self.operations:
            with self.lock:
                referenced = set().union(*self.owners.values()) if self.owners else set()
            for key, record in list(self.records.items()):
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
                        del self.records[key]
            self._account()

    def release_owner(self, owner):
        with self.lock:
            self.owners.pop(owner, None); self.forecasts.pop(owner, None)
        self.collect()

    def attach_tracker(self, storage, sample_every=8, sample_pages=4096, max_windows=8):
        from types import SimpleNamespace
        from clawbox.experiments.tool_access import ToolAccessHistory, LinuxAccessBackend, BackgroundAccessHistory
        tracker = ToolAccessHistory(SimpleNamespace(access_history_steps=3,
            access_sample_every=sample_every, access_max_windows=max_windows), self.emit,
            backend=LinuxAccessBackend(Path(storage)/'xfs', max_pages=sample_pages))
        self.tracker = BackgroundAccessHistory(tracker, self.emit)

    def prefetch(self, vm, budget_bytes):
        # Publish GPA hints only; native code batches decode before vCPUs resume.
        hot = self.tracker.profile(vm)
        path = vm._replica_memory_path
        if not path:
            return
        from clawbox.experiments.page_prefetch import resolve_lineage_ranges
        ranges, _ = resolve_lineage_ranges(Path(path), chunk_bytes=BLOCK,
            candidate_gpas=sorted({gpa//BLOCK*BLOCK for gpa in hot}))
        selected, loaded = [], 0
        for item in ranges:
            if source_key(item.path) not in self.records:
                continue
            if loaded+item.length > budget_bytes:
                break
            selected.append((item.gpa, item.length)); loaded += item.length
        atomic_json(Path(path+'.managed-hot.json'), selected)
        self.emit(dict(event='snapshot_hot_prefetch_planned', sandbox_id=vm.sandbox_id,
                       hot_pages=len(hot), planned_bytes=loaded))

    def check(self):
        if hasattr(self, 'tracker'):
            self.tracker.check()

    def close(self):
        import fcntl, shutil
        from contextlib import ExitStack
        if hasattr(self, 'tracker'):
            self.tracker.close()
        with self.operations, ExitStack() as stack:
            for path in self.registry.glob('*.lease'):
                lease = stack.enter_context(path.open('r+b'))
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError('stop owned VMs before closing snapshot storage') from exc
            if self.config_path:
                self.config_path.unlink(missing_ok=True)
            for path in (self.shared, self.cold, *self.local_roots.values()):
                shutil.rmtree(path)
            self.records.clear(); self.charges.clear()
            if self.pool is not None:
                self.pool.set_managed_store_charge(0); self.pool.managed_store_reclaim = None
            if self.guard:
                self.guard.close(); self.guard = None
