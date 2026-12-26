"""Linux integration with real packs, sparse files and TCP. Only catalog RPC is stubbed."""
from contextlib import ExitStack
import ctypes as C
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from clawbox.cube import peer_replica
from clawbox.cube.lifecycle import CubeSandboxLifecycle, SandboxState
from clawbox.cube.peer_packs import pin_peer_packs
from clawbox.experiments import peer_transport as transport
from clawbox.experiments.spec_types import SnapshotTier


def test_marker_validation():
    for key in ('x'*32, '../', None, 'A'*32):
        with pytest.raises(ValueError, match='marker'):
            transport._validate_object(dict(managed_key=key, private_ram=True, relative_path='ram/d'))


def _loopback(stack, disk, roots, warm):
    nodes = {}
    endpoints = {}
    for i, (node, root) in enumerate(roots.items()):
        server = transport.ObjectServer(('127.0.0.1', 0), Path(root), 'test')
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.server_close)
        stack.callback(server.shutdown)
        nodes[node] = dict(local_mount=root, cpus='0', numa_node=i)
        endpoints[node] = dict(netns='test', address='127.0.0.1', port=server.server_address[1])
    receipt = disk/'host.json'
    receipt.write_text(json.dumps(dict(host_configuration=dict(nodes=nodes))))
    spec = SimpleNamespace(local_roots=roots, warm_root=str(warm), host_receipt=str(receipt),
                           transfer_endpoints=endpoints)

    def fetch(command, *, input, **kwargs):
        request = json.loads(input)
        rows = [transport.fetch_object(Path(request['root']), obj, request['address'], request['port'])
                for obj in request['objects']]
        return subprocess.CompletedProcess(command, 0, json.dumps(dict(objects=rows,
            payload_bytes=sum(r['payload_bytes'] for r in rows),
            protocol_bytes=sum(r['protocol_bytes'] for r in rows),
            cache_hits=sum(r['cache_hit'] for r in rows))))

    stack.enter_context(patch.object(transport.subprocess, 'run', fetch))
    return transport.PeerReplicaStore(spec)


def _read(store, marker, expected):
    key = os.getxattr(marker, 'user.clawbox.object').decode()
    descriptor = json.loads((store.registry/(key+'.json')).read_text())
    lib = store.native.lib
    lib.cb_store_read.argtypes = [C.c_void_p, C.c_uint64, C.c_uint64, C.c_void_p]
    handle = lib.cb_store_open(os.fsencode(descriptor['container']))
    assert handle, lib.cb_store_error()
    try:
        data = C.create_string_buffer(len(expected))
        assert lib.cb_store_read(handle, 0, len(expected), data) == 0
        assert data.raw == expected
    finally:
        lib.cb_store_close(handle)


def exercise(stack, disk, warm, peer, tier, read=_read, fail=False):
    from clawbox.cube.managed_snapshot import SnapshotStore
    from clawbox.cube import peer_packs
    roots = {k: Path(v) for k, v in peer.spec.local_roots.items()}
    nodes = {k: v['numa_node'] for k, v in peer.host_nodes.items()}
    src, dst = roots
    store = SnapshotStore(library=os.environ['CLAWBOX_STORE_LIB'], root=disk/'registry',
        shared_root=warm/'shared', cold_root=None, shared_node=-1, capacity_bytes=32*1024**2,
        peer_nodes=nodes, peer_cold_roots={n: roots[k]/'cold'/'packs' for k, n in nodes.items()},
        local_roots={n: warm/str(n) for n in nodes.values()}, local_capacity_bytes=16*1024**2)
    stack.callback(store.close)
    vm = CubeSandboxLifecycle.__new__(CubeSandboxLifecycle)
    vm.managed_snapshot_store = store
    vm.role = 'tool'
    vm.ownership = SimpleNamespace(session_id='test')
    vm._lock = threading.RLock()
    vm._state = SandboxState.SWAPPED
    vm._snapshot_tier = SnapshotTier.COLD
    vm.peer_control_socket = 'fixture'
    vm.warm_snapshot_root = peer.spec.warm_root
    vm.storage_domain, vm.storage_domain_root = src, str(roots[src])
    vm.cold_snapshot_root = str(roots[src]/'cold')
    vm._replica_memory_path = str(roots[src]/'cold'/(tier+'.mem'))
    mem = Path(vm._replica_memory_path)
    layers = Path(str(mem)+'.layers')
    layers.mkdir()
    data = [(tier.encode()+bytes([c])).ljust(1048576, bytes([c])) for c in (65, 66)]
    for i, block in enumerate(data):
        (layers/str(i)).write_bytes(block)
    os.link(layers/'1', mem)
    Path(str(mem)+'.lineage.json').write_text(json.dumps(
        dict(layers=[dict(name=str(i)) for i in range(len(data))])))
    owner = ('test', 'tool')
    assert store.register_lineage_async(mem, owner=owner, home_node=nodes[src], owned_bytes=sum(map(len, data)),
                                        next_use=time.monotonic()+1000)
    records = store.wait_lineage(owner)
    assert len(records) == 2 and store.transition(records[0], 'ssd' if tier == 'mixed' else tier)
    lineage = Path(str(mem)+'.lineage.json')
    external = roots[src]/'cold'/'layers'/tier/'ancestor'
    external.parent.mkdir(parents=True)
    (layers/'0').rename(external)
    entries = [dict(managed=True, external_path=str(external), layer_id=tier), dict(name='1')]
    if tier == 'mixed':
        # An idle window too short for encoding can leave raw successors.
        entries.append(dict(name='raw'))
        with (layers/'raw').open('wb') as raw:
            raw.write(b'Z'*65536)
            raw.truncate(1048576)
    lineage.write_text(json.dumps(dict(layers=entries)))
    meta = roots[src]/('metadata-'+tier)
    meta.mkdir()
    rootfs = roots[src]/(tier+'.ext4')
    rootfs.write_bytes(b'rootfs')
    evidence = []
    for direction in range(2):
        cat = dict(snapshot_id='fixture', memory_dev=str(mem), rootfs_dev=str(rootfs),
                   meta_dir=str(meta))

        def native(socket, route, payload=None):
            if payload is None:
                raise RuntimeError('snapshot catalog not found')
            assert not any('/packs/' in p or '/ram/' in p for p in payload['runtime_paths'].values())
            return dict(snapshot_id='fixture', memory_dev=payload['memory_path'],
                        rootfs_dev=payload['rootfs_path'])

        with pin_peer_packs(vm):
            assert not store.transition(records[1], 'shared_raw')
            store.collect()
            with patch.object(peer_replica, 'native_control', return_value=cat):
                manifest = vm.export_paused_generation()
            assert len(manifest['managed_packs']) == (3 if tier == 'mixed' and direction else 2)
            estimate = peer.estimate_missing(manifest, dst)
            ready = peer.stage_replica(manifest, dst)
            assert ready['transfer']['payload_bytes'] == estimate['payload_bytes'] < len(data[0])
            assert estimate['shared_warm_hits'] == int(tier.startswith('shared_'))
            assert peer.stage_replica(manifest, dst)['transfer']['payload_bytes'] == 0
            markers = [o for o in manifest['objects'] if 'managed_key' in o]
            assert len({o['object_id'] for o in markers if o['logical_bytes'] == 1048576}) == 1
            cached = transport._cache_hit(roots[dst], markers[0])
            assert 'user.clawbox.object' not in os.listxattr(cached)
            with patch.object(peer_replica, 'native_control', side_effect=native):
                if fail:
                    original = peer_packs.atomic_json
                    def abort(path, value):
                        if value['object_id'] == records[1].object_id:
                            raise OSError('injected publication failure')
                        original(path, value)
                    with patch.object(peer_packs, 'atomic_json', abort), pytest.raises(OSError, match='injected'):
                        vm.bind_replica(ready)
                    assert not list(store.peer_cold_roots[nodes[dst]].iterdir())
                    read(store, external, data[0])
                    read(store, layers/'1', data[1])
                    return
                result = vm.bind_replica(ready)
        mem = Path(result['memory_path'])
        rootfs = Path(result['rootfs_path'])
        meta = Path(ready['target_root'])/'metadata'
        layers = Path(str(mem)+'.layers')
        doc = json.loads(Path(str(mem)+'.lineage.json').read_text())
        external = Path(doc['layers'][0]['external_path'])
        assert external.is_relative_to(roots[dst])
        assert mem.samefile(layers/'1') and not mem.samefile(external)
        assert all(r.home_node == nodes[dst] for r in records)
        assert not list(store.peer_cold_roots[nodes[src]].iterdir())
        read(store, external, data[0])
        read(store, layers/'1', data[1])
        if tier == 'mixed':
            if not direction:
                raw = next(o for o in manifest['objects'] if o['relative_path'].endswith('/raw'))
                cached = transport._cache_hit(roots[dst], raw)
                assert not cached.samefile(layers/'raw')
                store.register_lineage(mem, owner=owner, home_node=nodes[dst])
                assert cached.read_bytes() == b'Z'*65536+bytes(15*65536)
                assert 'user.clawbox.object' not in os.listxattr(cached)
            read(store, layers/'raw', b'Z'*65536+bytes(15*65536))
        evidence.append(dict(direction=src+'->'+dst, tier=tier, **estimate,
                             actual=ready['transfer']['payload_bytes']))
        src, dst = dst, src
    assert store.transition(records[0], 'ssd')
    assert Path(records[0].container).is_relative_to(roots[src])
    store.release_owner(owner)
    assert not store.records
    return evidence


@pytest.mark.skipif(not os.environ.get('CLAWBOX_STORE_LIB'), reason='requires Linux native library')
@pytest.mark.parametrize('tier', ['ssd', 'shared_compressed', 'shared_raw', 'local_compressed', 'rollback', 'mixed'])
def test_peer_pack_roundtrip(tier):
    with ExitStack() as stack:
        disk = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=os.environ['CLAWBOX_STORE_TEST_SSD'])))
        warm = Path(stack.enter_context(tempfile.TemporaryDirectory(dir='/dev/shm')))
        roots = {k: str(disk/k) for k in ('a', 'b')}
        peer = _loopback(stack, disk, roots, warm)
        exercise(stack, disk, warm, peer, 'ssd' if tier == 'rollback' else tier, fail=tier == 'rollback')
