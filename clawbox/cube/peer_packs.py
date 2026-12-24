"""Move private packed lineages between SSDs in the same host's NUMA simulation."""
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path

from .managed_snapshot import atomic_json, managed_key, release_file_cache
from .snapshot_lineage import layer_path


@contextmanager
def pin_peer_packs(vm):
    """Fence the encoder and hold native leases through inventory, TCP and import."""
    store = getattr(vm, 'managed_snapshot_store', None)
    if getattr(store, 'private_storage', None) != 'predictive':
        yield
        return
    import fcntl
    owner = (vm.ownership.session_id, vm.role)
    with ExitStack() as stack:
        stack.enter_context(vm._lock)
        stack.enter_context(store._operation())
        store.wait_lineage(owner, cancel_if_queued=True, reason='peer_export')
        store.check()
        with store.lock:
            keys = set(store.owners.get(owner, ()))
            if any(keys.intersection(other) for who, other in store.owners.items() if who != owner):
                raise RuntimeError('cannot migrate a pack shared with another VM')
        records = {}
        for key in sorted(keys):
            # Never keep the placement lock across network I/O.
            with store._object_lock(key):
                lease = stack.enter_context((store.registry/(key+'.lease')).open('r+b'))
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                records[key] = store.records[key]
        vm._peer_packs = PeerPacks(store, records, stack)
        try:
            yield vm._peer_packs
        finally:
            del vm._peer_packs


def _layers(memory):
    """Validate even catalog hits, which may reference an earlier local package."""
    layers = json.loads(Path(str(memory)+'.lineage.json').read_text())['layers']
    for layer in layers:
        path = layer_path(Path(memory), layer)
        yield path, managed_key(path)


class PeerPacks:
    def __init__(self, store, records, stack):
        self.store, self.records, self.stack = store, records, stack
        self.packs = {}

    def attach(self, memory, objects, add, domain_root):
        self.layers = [key for _, key in _layers(memory)]
        self.current = managed_key(memory)
        expected = {record.source: key for key, record in self.records.items()}
        for obj in list(objects):
            name = obj['relative_path']
            if not name.startswith('ram/') or name.endswith('.json'):
                continue
            # Even raw increments might be punched by a later generation.
            obj['private_ram'] = True
            key = managed_key(Path(obj['source_path']))
            if expected.get(obj['source_path'], key) != key:
                raise RuntimeError('managed RAM marker lost its object identity')
            if key is None:
                continue
            if key not in self.records:
                raise RuntimeError('unowned managed RAM marker')
            record = self.records[key]
            if record.logical_bytes != obj['logical_bytes'] or obj['extents']:
                raise RuntimeError('invalid managed RAM marker')
            obj['managed_key'] = key
            if key in self.packs:
                continue
            source = Path(record.container)
            if record.tier == 'local_compressed':
                # The TCP exporter can only open files under its own SSD.
                path, _ = self.store._destination(key, 'ssd', record.home_node)
                self.stack.callback(path.unlink, missing_ok=True)
                with self.store._codec():
                    self.store.native.copy(source, path)
                source = path
            relative = 'packs/'+key+'.pack'
            add(source, relative)
            if record.tier == 'ssd':
                # Hashing and TCP can populate the source page cache. A home
                # decision or failed stage must still leave a cold direct read.
                self.stack.callback(_release_if_present, source)
            pack = objects[-1]
            if pack['relative_path'] != relative:
                raise RuntimeError('duplicate peer pack path')
            self.packs[key] = dict(relative_path=relative, tier=record.tier,
                                   encoding=record.encoding, data_bytes=record.data_bytes,
                                   logical_bytes=record.logical_bytes, sha256=pack['sha256'])
        if (set(self.layers) | {self.current}) - {None} != self.packs.keys():
            raise RuntimeError('incomplete managed RAM lineage')
        for obj in objects:
            if obj['storage_domain'] == 'shared_dram':
                continue
            if obj.get('private_ram') or obj['relative_path'].startswith('packs/'):
                registration = hashlib.sha256(
                    (obj['object_id']+'\0'+obj['source_path']).encode()).hexdigest()
                obj['source_registration'] = registration
                receipt = Path(domain_root)/'.clawbox-peer'/'registry'/(registration+'.json')
                self.stack.callback(receipt.unlink, missing_ok=True)
        return self.packs

    def bind(self, ready, memory):
        from clawbox.experiments.peer_transport import _cache_hit
        store = self.store
        numa = store.peer_nodes[ready['storage_domain']]
        root = store.peer_cold_roots[numa].resolve().parents[1]
        manifest = ready['manifest']
        layers = list(_layers(memory))
        markers = {key: str(path) for path, key in layers if key}
        if self.current:
            markers.setdefault(self.current, str(memory))
        if (manifest.get('managed_packs') != self.packs
                or not Path(memory).resolve().is_relative_to(root)
                or managed_key(Path(memory)) != self.current
                or any(not Path(p).resolve().is_relative_to(root) for p in markers.values())
                or [key for _, key in layers] != self.layers):
            raise RuntimeError('peer import changed managed RAM lineage')
        objects = {o['relative_path']: o for o in manifest['objects']}
        updates = []
        with ExitStack() as rollback:
            for key, meta in self.packs.items():
                record = self.records[key]
                relative = meta['relative_path']
                obj = objects[relative]
                path = Path(ready['object_paths'][relative])
                if obj['object_id'] != meta['sha256']:
                    raise RuntimeError('peer pack digest mismatch')
                target = Path(record.container)
                tier = record.tier
                if tier.startswith('shared_'):
                    if not target.samefile(path):
                        raise RuntimeError('shared pack identity changed')
                else:
                    cached = _cache_hit(root, obj)
                    if cached is None or not path.samefile(cached):
                        raise RuntimeError('invalid destination pack')
                    tier = 'ssd'
                    target, _ = store._destination(key, tier, numa)
                    os.link(cached, target)
                    rollback.callback(target.unlink, missing_ok=True)
                    release_file_cache(target)
                store.native.verify(target, record.logical_bytes)
                updates.append((record, replace(record, tier=tier, home_node=numa, source=markers[key],
                                                container=str(target.resolve()))))
            # The same-host pager uses stable xattr IDs and a common control
            # registry. Publish all mappings while every native reader is fenced.
            for old, updated in updates:
                path = store.registry/(old.object_id+'.json')
                atomic_json(path, asdict(updated))
                rollback.callback(atomic_json, path, asdict(old))
            rollback.pop_all()
        for record, updated in updates:
            with store._object_lock(record.object_id):
                previous = Path(record.container)
                with store.lock:
                    record.__dict__.update(updated.__dict__)
                if previous != Path(updated.container):
                    previous.unlink()
        store._account()
        store.emit(dict(event='snapshot_peer_packs_bound', target_domain=ready['storage_domain'],
                        packs=len(updates), shared_packs=sum(r.tier.startswith('shared_')
                                                            for r, _ in updates)))


def _release_if_present(path):
    if path.exists():
        release_file_cache(path)
