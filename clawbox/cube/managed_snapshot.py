"""One authoritative block store and decoded-page service for an experiment.

The native VMM faults immutable shmem mappings; this host-side service allocates
and places decoded pages outside the VM's LOCAL-only cpuset. No SSD RAM files are
mapped into the VMM. Ownership is by immutable object version, not a filename.
"""
from __future__ import annotations

from contextlib import contextmanager
from collections import OrderedDict
import ctypes as C
from dataclasses import dataclass, asdict
import json
import os
from pathlib import Path
import socket
import socketserver
import struct
import subprocess
from threading import RLock, Thread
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
        return Path(path).stat().st_blocks * 512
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


@contextmanager
def bind_memory(node):
    """Per-thread allocation policy; never change a VM's CPU/memory placement."""
    if node is None or node < 0:
        yield
        return
    lib = C.CDLL('libnuma.so.1', use_errno=True)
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
        self.lib.cb_store_open.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
        self.lib.cb_store_open.restype = C.c_void_p
        self.lib.cb_store_fill.argtypes = [C.c_void_p, C.c_uint64, C.c_uint64]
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


class _Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = False
    block_on_close = True


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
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
                    raise RuntimeError('short snapshot fault request')
                data.extend(chunk)
            offset, length, node, container, cache, _ = REQUEST.unpack(data)
            self.server.store.fault(container.split(b'\0', 1)[0].decode(),
                cache.split(b'\0', 1)[0].decode(), node, offset, length)
            reply = RESPONSE.pack(0, b'')
        except Exception as exc:
            self.server.store.error = exc
            reply = RESPONSE.pack(1, str(exc).encode()[:507])
        self.request.sendall(reply)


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
        result.attach_tracker(resources.cubelet_storage_root, settings.access_sample_every)
        return result

    def __init__(self, *, library, root, shared_root, cold_root, shared_node,
                 capacity_bytes, pool=None, emit=lambda _: None, local_roots=None,
                 local_capacity_bytes=0, high=0.9, low=0.75,
                 reclaim_rate=1024*1024**2, restore_rate=512*1024**2):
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
        self.records: dict[str, ObjectRecord] = {}
        self.handles = OrderedDict()
        self.charges: dict[str, int] = {}
        self.pending = 0
        # Serialized codec work retains this headroom even when live borrowing
        # consumes the rest, so SSD demotion can always make progress.
        self.workspace = min(16*1024**2, capacity_bytes//16)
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

    @property
    def used(self):
        return self.workspace + sum(self.charges.values())

    def _charge(self, record):
        total = allocated(record.cache) + allocated(record.cache + '.ready')
        if record.tier.startswith('shared'):
            total += allocated(record.container)
        if record.object_id in self.handles:
            total += self.metadata_bytes(record.logical_bytes)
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

    def _reserve(self, amount, *, exclude=None):
        self.make_room(amount, exclude=exclude)
        if self.used + self.pending + amount > self.capacity:
            raise RuntimeError('snapshot page pool exhausted by active mappings; reduce concurrency or increase shared capacity')
        if self.pool is not None:
            self.pool.set_managed_store_charge(self.used + self.pending + amount)
        self.pending += amount

    def _release(self, amount):
        self.pending -= amount
        if self.pool is not None:
            self.pool.set_managed_store_charge(self.used + self.pending)

    def start(self, config_path=CONFIG_PATH):
        import fcntl
        self.guard = open('/run/clawbox-snapshot-store.lock', 'a')
        try:
            fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if config_path.exists():
                raise RuntimeError(f'previous snapshot service configuration exists: {config_path}; verify old VMs are stopped before cleanup')
            self.server = _Server(str(self.socket), _Handler)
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
        with self.lock:
            key = source_key(path)
            if key in self.records:
                return self.records[key]
            stat = path.stat()
            if not stat.st_size or stat.st_size % ALIGN:
                raise ValueError('RAM object must be nonempty and 4 KiB aligned')
            if 2*self.metadata_bytes(stat.st_size)+3*BLOCK > self.workspace:
                raise ValueError('snapshot index exceeds reserved codec workspace; increase shared capacity')
            key = uuid.uuid4().hex if owned else key
            # One policy: prefer raw shared memory when it fits below HIGH;
            # otherwise pack once on SSD and consider compressed placement.
            if tier is None:
                raw_bound = min(stat.st_size, stat.st_blocks*512*(BLOCK//ALIGN))
                tier = ('shared_raw' if self.headroom() >= raw_bound + self.metadata_bytes(stat.st_size)
                        + int(self.capacity * (1-self.high)) else 'ssd')
            if tier == 'local_compressed':
                if home_node not in self.local_roots:
                    raise ValueError('local compression requires an explicit local snapshot root')
                destination_root, node = self.local_roots[home_node], home_node
            else:
                destination_root, node = (self.cold, self.shared_node) if tier == 'ssd' else (self.shared, self.shared_node)
            compress = tier != 'shared_raw'
            target = destination_root / (key + '.pack')
            # Every allocated input page can cause one nonzero 64 KiB block.
            peak = min(stat.st_size, stat.st_blocks * 512 * (BLOCK//ALIGN)) + self.metadata_bytes(stat.st_size)
            reservation = (peak if tier.startswith('shared') else 0) + self.metadata_bytes(stat.st_size)
            self._reserve(reservation)
            try:
                self.native.pack(path, target, compress, node if tier != 'ssd' else self.shared_node)
                record = ObjectRecord(key, str(target.resolve()), str((self.shared/(key+'.pages')).resolve()),
                    self.shared_node, stat.st_size, tier, 'zstd' if compress else 'raw', str(path.resolve()),
                    time.monotonic(), next_use, owned, home_node)
                Path(record.cache+'.lease').touch()
                (self.registry/(key+'.lease')).touch()
                atomic_json(self.registry/(key+'.json'), asdict(record))
                # Establish the ready bitmap on the shared node before any
                # VMM (whose allocation policy is local-only) opens it.
                with bind_memory(self.shared_node), self.native.open(record):
                    pass
                if owned:
                    os.setxattr(path, 'user.clawbox.object', key.encode())
                    lib = C.CDLL(None, use_errno=True)
                    lib.fallocate.argtypes = [C.c_int, C.c_int, C.c_longlong, C.c_longlong]
                    with path.open('r+b', buffering=0) as source_stream:
                        if lib.fallocate(source_stream.fileno(), 3, 0, stat.st_size):
                            raise OSError(C.get_errno(), 'release committed raw staging pages')
                self.records[key] = record
                self.charges[key] = self._charge(record)
            finally:
                self._release(reservation)
            self.emit(dict(event='snapshot_object_committed', **asdict(record), shared_bytes=self.charges[key]))
            if tier == 'ssd':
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
            local_used = sum(allocated(r.container) for r in self.records.values()
                             if r.tier == 'local_compressed' and r.home_node == record.home_node)
            if local_used + size + self.workspace < self.local_capacity:
                self.transition(record, 'local_compressed')

    def transition(self, record, tier):
        """Change an unreferenced immutable representation under its native lease."""
        import fcntl
        with self.lock, open(self.registry/(record.object_id+'.lease'), 'a') as publication, open(record.cache+'.lease', 'a') as guard:
            self._drop_handle(record)
            try:
                fcntl.flock(publication, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            root = self.cold if tier == 'ssd' else (self.local_roots[record.home_node]
                    if tier == 'local_compressed' else self.shared)
            target = root/(record.object_id+'.'+uuid.uuid4().hex[:8]+'.pack')
            # Recompression never expands beyond raw payload plus index. SSD
            # demotion needs bounded scratch, not a second full decoded copy.
            payload_bound = (allocated(record.container) if record.encoding == 'zstd'
                             and tier != 'shared_raw' else record.logical_bytes+self.metadata_bytes(record.logical_bytes))
            peak = payload_bound if tier.startswith('shared') else 0
            if tier.startswith('shared') and peak > self.headroom():
                return False
            # Exclusive lease prevents native opens. Do not call make_room
            # recursively while holding it.
            if self.pool is not None:
                self.pool.set_managed_store_charge(self.used+self.pending+peak)
            self.pending += peak
            old, old_tier = record.container, record.tier
            try:
                node = record.home_node if tier == 'local_compressed' else self.shared_node
                self.native.repack(old, target, tier != 'shared_raw', node if tier != 'ssd' else self.shared_node)
                record.container, record.tier = str(target.resolve()), tier
                record.encoding = 'raw' if tier == 'shared_raw' else 'zstd'
                atomic_json(self.registry/(record.object_id+'.json'), asdict(record))
                Path(old).unlink()
                # Raw ready bits describe pages in the container itself;
                # compressed ready bits describe the separate decoded file.
                # Never reuse those bits across representation changes.
                for suffix in ('', '.ready'):
                    Path(record.cache+suffix).unlink(missing_ok=True)
                fcntl.flock(guard, fcntl.LOCK_UN)
                # Keep the publication lock until shared-node cache metadata
                # exists. Native opens acquire publication before cache leases.
                with bind_memory(self.shared_node), self.native.open(record):
                    pass
                self.charges[record.object_id] = self._charge(record)
            finally:
                self._release(peak)
            self.emit(dict(event='snapshot_object_tier_changed', object_id=record.object_id,
                           tier_from=old_tier, tier_to=tier, shared_bytes=self.used))
            return True

    def register_lineage(self, snapshot, *, owner=None, **placement):
        # Commit ownership before another checkpoint can collect new deltas.
        with self.lock:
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
            self.owners[owner] = {r.object_id for r in result}
            self.forecasts.setdefault(owner, (placement.get('next_use'), None))
            self._refresh_forecasts()
            self.collect()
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
        return self.register(storage/'objects/volumes'/volume/volume)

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

    def attach_tracker(self, storage, sample_every=8):
        from types import SimpleNamespace
        from clawbox.experiments.tool_access import ToolAccessHistory, LinuxAccessBackend
        self.tracker = ToolAccessHistory(SimpleNamespace(access_history_steps=3,
            access_sample_every=sample_every), self.emit, backend=LinuxAccessBackend(Path(storage)/'xfs'))

    def collect(self):
        import fcntl
        referenced = set().union(*self.owners.values()) if self.owners else set()
        for key, record in list(self.records.items()):
            if not record.owned or key in referenced:
                continue
            self._drop_handle(record)
            with open(record.cache+'.lease', 'a') as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                for path in (record.container, record.cache, record.cache+'.ready', self.registry/(key+'.json')):
                    Path(path).unlink(missing_ok=True)
                del self.records[key], self.charges[key]
        if self.pool is not None:
            self.pool.set_managed_store_charge(self.used+self.pending)

    def release_owner(self, owner):
        with self.lock:
            self.owners.pop(owner, None)
            self.forecasts.pop(owner, None)
            self.collect()

    def fault(self, container, cache, node, offset, length):
        started = time.monotonic()
        with self.lock:
            if self.error is not None:
                raise RuntimeError('snapshot page service previously failed') from self.error
            record = next((r for r in self.records.values() if r.cache == cache), None)
            if record is None or (record.container, record.numa_node) != (container, node):
                raise RuntimeError('fault request does not match a committed snapshot object')
            if offset < 0 or length <= 0 or offset+length > record.logical_bytes:
                raise ValueError('fault request outside immutable snapshot')
            first, last = offset//BLOCK, (offset+length+BLOCK-1)//BLOCK
            ready_path = Path(cache+'.ready')
            ready = ready_path.read_bytes()[ALIGN:] if ready_path.exists() else b''
            need = sum(min(BLOCK, record.logical_bytes-i*BLOCK)
                       for i in range(first, last) if i >= len(ready) or ready[i] != 1)
            if record.object_id not in self.handles and len(self.handles) >= 32:
                oldest = next(iter(self.handles))
                self._drop_handle(self.records[oldest])
            # Reclamation may close our cached descriptor before admission.
            reservation = need + ALIGN + self.metadata_bytes(record.logical_bytes)
            self._reserve(reservation, exclude=record.object_id)
            try:
                with bind_memory(node):
                    handle = self.handles.get(record.object_id)
                    if handle is None:
                        handle = self.native.lib.cb_store_open(os.fsencode(record.container), os.fsencode(record.cache), node)
                        if not handle:
                            raise RuntimeError(self.native.lib.cb_store_error().decode())
                        self.handles[record.object_id] = handle
                    self.handles.move_to_end(record.object_id)
                    self.native.check(self.native.lib.cb_store_fill(handle, offset, length))
                record.last_used = time.monotonic()
                self.charges[record.object_id] = self._charge(record)
            finally:
                self._release(reservation)
            self.fault_requests += 1
            self.decoded_bytes += need
            self.fault_seconds += time.monotonic()-started
            self.report()

    def report(self, force=False):
        now = time.monotonic()
        if force or now-self.last_report >= 1:
            self.last_report = now
            self.emit(dict(event='snapshot_blocks_loaded', aggregate=True,
                requests=self.fault_requests, decoded_bytes=self.decoded_bytes,
                service_seconds=self.fault_seconds, shared_bytes=self.used,
                local_compressed_bytes=sum(allocated(r.container) for r in self.records.values()
                                           if r.tier == 'local_compressed')))

    def make_room(self, amount, *, exclude=None):
        """Only idle decoded caches are expendable; active native leases win."""
        import fcntl
        headroom = self.headroom()
        if self.used+self.pending+amount > self.capacity*self.high:
            amount = max(amount, int(self.capacity*(1-self.low)))
        if headroom >= amount:
            return
        now = time.monotonic()
        self._refresh_forecasts()
        ordered = sorted((r for r in self.records.values()
            if r.object_id != exclude and (r.next_use is None
                or r.next_use-now > r.logical_bytes/self.restore_rate
                + allocated(r.container)/self.reclaim_rate)),
            key=lambda r: (-(r.next_use or float('inf')), r.last_used))
        for record in ordered:
            self._drop_handle(record)
            if record.tier == 'shared_raw':
                continue
            lease = Path(record.cache+'.lease')
            with lease.open('a') as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                # Keep the bitmap's NUMA ownership and identity. No native
                # reader holds a lease while decoded payload is discarded.
                with open(record.cache, 'r+b', buffering=0) as payload:
                    os.ftruncate(payload.fileno(), 0)
                    os.ftruncate(payload.fileno(), record.logical_bytes)
                with open(record.cache+'.ready', 'r+b', buffering=0) as ready, bind_memory(self.shared_node):
                    os.pwrite(ready.fileno(), bytes((record.logical_bytes+BLOCK-1)//BLOCK), ALIGN)
                self.charges[record.object_id] = self._charge(record)
            if self.pool is not None:
                self.pool.set_managed_store_charge(self.used+self.pending)
            headroom = self.capacity-self.used-self.pending
            if self.pool is not None:
                headroom = min(headroom, self.pool.capacity_bytes-self.pool.accounted_bytes)
            if headroom >= amount:
                return
        # Idle raw/compressed representations can be demoted without touching
        # running mappings. Retain room for the bounded codec transaction.
        for record in ordered:
            if record.tier.startswith('shared'):
                if not self.transition(record, 'ssd'):
                    continue
                self._admit_compressed(record)
                # If compressed shared placement still prevents the requested
                # allocation, demote it once more without re-admitting it here.
                if self.headroom() < amount and record.tier.startswith('shared'):
                    self.transition(record, 'ssd')
                    self._admit_compressed(record, allow_shared=False)
                if self.headroom() >= amount:
                    return

    def reclaim_for_borrow(self, amount):
        with self.lock:
            self.make_room(amount)

    def check(self):
        if self.error is not None:
            raise RuntimeError('snapshot page service failed') from self.error

    def close(self):
        import fcntl
        import shutil
        self.report(force=True)
        # Caller has already destroyed its VMs. Refuse to remove live backing.
        for record in self.records.values():
            self._drop_handle(record)
            with open(record.cache+'.lease', 'a') as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError('stop all managed VMs before closing the snapshot store') from exc
        if hasattr(self, 'tracker'):
            self.tracker.close()
        if self.server is not None:
            self.server.shutdown();self.server.server_close();self.thread.join()
            self.socket.unlink(missing_ok=True)
            self.config_path.unlink()
            self.guard.close()
        for path in (self.shared, self.cold, *self.local_roots.values()):
            shutil.rmtree(path)
        if self.pool is not None:
            self.pool.set_managed_store_charge(0)
            self.pool.managed_store_reclaim = None
        self.check()
