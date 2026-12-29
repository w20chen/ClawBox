import json
import os
import struct
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from clawbox.cube import snapshot_lineage as lineage
from clawbox.cube.managed_snapshot import SnapshotStore, atomic_json
from clawbox.cube.snapshot import read_snapshot_metadata


native = pytest.mark.skipif(lineage._indexer is None, reason='run sh scripts/build_lineage_meta_fast.sh')


@native
@pytest.mark.parametrize('schema,managed', [(1, False), (2, True)])
def test_metadata_matches_python(tmp_path, monkeypatch, schema, managed):
    snapshot = tmp_path / 'vm'
    snapshot.write_bytes(bytes(16384))
    folder = tmp_path / 'vm.layers'
    folder.mkdir()
    external = tmp_path / '模板' / 'base'
    external.parent.mkdir()
    external.write_bytes(bytes(16384))
    layers = [dict(name='000000.mem', external_path=str(external), managed=managed,
                   layer_id=external.parent.name, ranges=[dict(offset=0, length=16384)])]
    for number, offset in enumerate((4096, 0), 1):
        name = f'{number:06d}.mem'
        os.link(snapshot, folder / name)
        layers.append(dict(name=name, ranges=[dict(offset=offset, length=8192, gpa=0)]))
    sidecar = tmp_path / 'vm.lineage.json'
    sidecar.write_text(json.dumps(dict(schema_version=schema, logical_bytes=16384, layers=layers,
                                       transferred_bytes=4096, full_base=False, reused_base_allocated_bytes=512)))
    assert lineage.read_lineage(sidecar)[1] is not None
    actual = read_snapshot_metadata(str(snapshot))
    assert actual['owned_logical_bytes'] == 12288
    assert actual['owned_allocated_bytes'] == snapshot.stat().st_blocks * 512
    monkeypatch.setattr(lineage, '_indexer', None)
    assert json.dumps(actual) == json.dumps(read_snapshot_metadata(str(snapshot)))


@native
def test_pending_reclaim_is_metadata_not_live_memory(tmp_path, monkeypatch):
    snapshot = tmp_path / 'vm'
    snapshot.write_bytes(bytes(8192))
    folder = tmp_path / 'vm.layers'
    folder.mkdir()
    (folder / '000000.mem').write_bytes(bytes(8192))
    os.link(snapshot, folder / '000001.mem')
    sidecar = tmp_path / 'vm.lineage.json'
    pending = [dict(offset=4096, length=4096, gpa=8192)]
    layers = [dict(name='000000.mem', ranges=[dict(offset=0, length=4096, gpa=4096)],
                   pending_reclaim=pending, needs_sync=True),
              dict(name='000001.mem', ranges=pending)]
    sidecar.write_text(json.dumps(dict(schema_version=2, logical_bytes=8192, reclaim_tracked=True,
                                       transferred_bytes=4096, full_base=False, layers=layers)))
    header, index = lineage.read_lineage(sidecar)
    assert index is not None and index.summaries == ((1, 4096, 1), (1, 4096, 1))
    assert header['reclaim_tracked'] and header['layers'][0]['pending_reclaim'] == pending
    runs = lineage.fault_layers(sidecar)[0]['ranges']
    assert isinstance(runs, memoryview) and list(runs) == [0, 4096, 4096]
    actual = read_snapshot_metadata(str(snapshot))
    monkeypatch.setattr(lineage, '_indexer', None)
    assert actual == read_snapshot_metadata(str(snapshot))


@native
@pytest.mark.parametrize('raw', [
    b'{"layers":[{"ranges":[{"offset":0,"length":1,}]}]}',
    b'{"layers":[{"ranges":[{"offset":00,"length":1}]}]}',
    b'{"layers":[{"ranges":[{"offset":1,"length":2,"other":4}]}]}',
    b'{"layers":[{"ranges":[{"offset":true,"length":2}]}]}',
    b'{"layers":[{"ranges":[{"offset":18446744073709551615,"length":2}]}]}',
    b'{"layers":[{"ranges":[],"ranges":[null]}]}',
    b'{"layers":[{"ranges":[]}],"extra":{"x":1}}',
    b'{"layers":[{"ranges":[]}],"extra":"\\q"}',
    b'{"layers":[]}\xff',
])
def test_fallback(tmp_path, monkeypatch, raw):
    sidecar = tmp_path / 'vm.lineage.json'
    sidecar.write_bytes(raw)

    def outcome():
        try:
            return lineage.read_lineage(sidecar)
        except ValueError as exc:
            return type(exc), str(exc)

    actual = outcome()
    monkeypatch.setattr(lineage, '_indexer', None)
    assert actual == outcome()


@native
def test_fault_index_ties_holes_and_cache(tmp_path):
    sidecar = tmp_path / 'vm.lineage.json'
    runs = [dict(offset=offset, length=length, gpa=address) for offset, length, address in
            [(12288, 4096, 0), (4096, 8192, 1 << 40), (4096, 8192, 65536), (4096, 4096, 0)]]
    sidecar.write_text(json.dumps(dict(layers=[dict(ranges=runs), dict(ranges=[])])))
    layers = lineage.fault_layers(sidecar)
    assert isinstance(layers[0]['ranges'], memoryview) and not layers[1]['ranges']
    assert len(layers[0]['ranges']) == 6
    lookup = lineage.fault_lookup(layers[0]['ranges'])
    assert lookup(8192) == (1 << 40) + 4096
    assert lookup(12288) == 0
    assert lineage.fault_layers(sidecar)[0]['ranges'].obj is layers[0]['ranges'].obj
    sidecar.write_text(sidecar.read_text().replace('12288', '16384'))
    assert lineage.fault_layers(sidecar)[0]['ranges'].obj is not layers[0]['ranges'].obj
    reference = lineage.fault_lookup(runs)
    for offset in (0, 4095, 4096, 4097, 8192, 12288, 16384, 2**64):
        try:
            expected = reference(offset)
        except RuntimeError as exc:
            with pytest.raises(RuntimeError, match=str(exc)):
                lookup(offset)
        else:
            assert lookup(offset) == expected


def test_hint_durability_and_demand_fault_sample(tmp_path, monkeypatch):
    sync = Mock()
    monkeypatch.setattr(os, 'fsync', sync)
    snapshot = tmp_path / 'vm'
    folder = tmp_path / 'vm.layers'
    folder.mkdir()
    trace = folder / 'delta.fault-window'
    hints = tmp_path / 'vm.managed-hot.json'
    hints.write_text('[[1,2]]')
    sidecar = tmp_path / 'vm.lineage.json'
    atomic_json(sidecar, dict(logical_bytes=8192, layers=[
        dict(name='delta', ranges=[dict(offset=0, length=8192, gpa=65536)])]))
    sync.assert_called_once()
    sync.reset_mock()
    service = SnapshotStore.__new__(SnapshotStore)
    service.async_uffd_prefetch = False
    service.private_storage = 'raw'
    service.restore_fault_history = True
    service.native = SimpleNamespace(lib=SimpleNamespace(cb_fault_window_bytes=lambda: 1032*8))
    service._fault_windows = {}
    service._fault_epochs = {}
    service._boot_history = {}
    service.lock = RLock()
    service.emit = Mock()
    service.tracker = SimpleNamespace(profile=lambda *_: {}, profile_source=lambda *_: 'role',
                                      register_prefetch=Mock())
    vm = SimpleNamespace(_replica_memory_path=str(snapshot), sandbox_id='vm', role='tool', template='t')
    for _ in range(2):
        service.prefetch(vm, 0)
        assert not hints.exists()
        with trace.open('r+b') as stream:
            stream.write(struct.pack('=QQ', 1, 4097))
        service.observe_restore_faults(vm)
        assert not trace.exists()
        assert service._boot_history['tool', 't'][-1] == {65536: 69632}
    service.restore_fault_history = False
    service.prefetch(vm, 65536)
    assert json.loads(hints.read_text()) == []
    sync.assert_not_called()
