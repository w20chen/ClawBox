"""Host-service integration: real direct I/O and shared-memory budgeting."""
import ctypes as C
import json
import os
from pathlib import Path
import socket
import tempfile

import pytest

pytestmark = pytest.mark.skipif(os.name != 'posix' or not os.environ.get('CLAWBOX_STORE_LIB'),
                              reason='requires isolated Linux native-store test roots')


@pytest.fixture
def store():
    from clawbox.cube.managed_snapshot import SnapshotStore
    from clawbox.experiments.snapshot_pool import WarmSnapshotPool
    with tempfile.TemporaryDirectory(dir=os.environ['CLAWBOX_STORE_TEST_SSD']) as disk, tempfile.TemporaryDirectory(dir='/dev/shm') as ram:
        disk, ram = Path(disk), Path(ram)
        pool = WarmSnapshotPool(8*1024**2, borrow_capacity_bytes=8*1024**2)
        service = SnapshotStore(library=os.environ['CLAWBOX_STORE_LIB'], root=disk/'service',
            shared_root=ram/'pages', cold_root=disk/'cold', shared_node=-1,
            capacity_bytes=8*1024**2, pool=pool)
        yield service, disk, ram
        if service.server:
            service.close()


def test_owned_commit_tier_transitions_leases_and_collection(store):
    service, disk, ram = store
    path = disk/'input'
    data = b'A'*65536 + os.urandom(65536)
    path.write_bytes(data)
    record = service.register(path, tier='shared_raw', owned=True)
    assert path.stat().st_blocks == 0
    assert service.pool.accounted_bytes == service.used
    with service.native.open(record):
        assert not service.transition(record, 'ssd')
    assert service.transition(record, 'ssd')
    assert record.encoding == 'zstd'
    assert service.pool.accounted_bytes == service.used
    service.fault(record.container, record.cache, -1, 0, len(data))
    assert Path(record.cache).read_bytes() == data
    service.owners['vm'] = {record.object_id}
    service.collect()
    assert record.object_id in service.records
    service.owners.clear()
    service.collect()
    assert not service.records and service.pool.accounted_bytes == service.workspace


def test_rpc_fill_and_borrow_share_capacity(store):
    from clawbox.cube.managed_snapshot import REQUEST, RESPONSE
    from clawbox.experiments.snapshot_pool import WarmCapacityError
    service, disk, _ = store
    path = disk/'input'
    path.write_bytes(b'A'*65536 + b'B'*65536)
    record = service.register(path, tier='ssd')
    # Ensure the RPC exercises decoding even if admission promoted compression.
    assert service.transition(record, 'ssd')
    service.start(config_path=disk/'config.json')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(str(service.socket))
        client.sendall(REQUEST.pack(0, 4096, -1, record.container.encode(), record.cache.encode(), 0))
        reply = bytearray()
        while len(reply) < RESPONSE.size:
            reply.extend(client.recv(RESPONSE.size-len(reply)))
        status, error = RESPONSE.unpack(reply)
        assert status == 0, error
    assert Path(record.cache+'.ready').read_bytes()[4096:] == b'\1\0'
    assert service.pool.accounted_bytes == service.used
    with pytest.raises(WarmCapacityError):
        service.pool.reserve_borrow('vm', service.capacity)
    service.pool.reserve_borrow('vm', service.capacity-service.used)
    with pytest.raises(WarmCapacityError):
        service.pool.set_managed_store_charge(service.used+1)
    service.pool.release_borrow('vm')


def test_failed_start_preserves_previous_config_and_can_close(store):
    service, disk, _ = store
    config = disk/'previous.json'
    config.write_text('previous owner')
    with pytest.raises(RuntimeError, match='previous snapshot service'):
        service.start(config_path=config)
    service.close()
    assert config.read_text() == 'previous owner'
    assert not service.shared.exists() and not service.cold.exists()
    assert service.pool.accounted_bytes == 0


def test_qualification_binds_actual_versioned_shim_and_library(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from clawbox.experiments import qualification
    storage = tmp_path/'storage'
    catalog = storage/'xfs/snapshots/template/metadata/catalog.json'
    catalog.parent.mkdir(parents=True)
    catalog.write_text(json.dumps({'component_versions': {'cube-shim': 'selected-version'}}))
    shim = tmp_path/'root/component_versions/cube-shim/selected-version/bin/containerd-shim-cube-rs'
    shim.parent.mkdir(parents=True)
    shim.write_bytes(b'shim one')
    library = tmp_path/'libsnapshot.so'
    library.write_bytes(b'library one')
    spec = SimpleNamespace(resources=SimpleNamespace(cubelet_storage_root=str(storage),
        managed_snapshot=SimpleNamespace(library=str(library))),
        sandbox=SimpleNamespace(template='template'), runtime=SimpleNamespace(template='template'), workload=None)
    monkeypatch.setattr(qualification, 'load_workload_cases', lambda _: [])
    before = qualification._managed_snapshot_binary_identity(spec)
    assert set(before) == {str(shim), str(library)}
    library.write_bytes(b'library two')
    assert qualification._managed_snapshot_binary_identity(spec) != before


def test_fault_does_not_evict_its_already_budgeted_pages(store):
    service, disk, _ = store
    path = disk/'input'
    data = b'A'*65536 + b'B'*65536
    path.write_bytes(data)
    record = service.register(path, tier='ssd')
    assert service.transition(record, 'ssd')
    service.fault(record.container, record.cache, -1, 0, 65536)
    # Only the second block needs space. Reclaiming this object's first block
    # here would invalidate the reservation and allocate twice that amount.
    service.capacity = service.used + 100*1024
    service.fault(record.container, record.cache, -1, 0, len(data))
    assert service.used <= service.capacity
    assert Path(record.cache).read_bytes() == data


def test_sampled_windows_retain_previous_actual_samples():
    from types import SimpleNamespace
    import numpy as np
    from clawbox.experiments.tool_access import ToolAccessHistory
    class VM:
        role='tool'; _generation=0; resident=True; sandbox_id='test'
    class Backend:
        calls=0
        def scan(self, *_):
            self.calls+=1
            return np.array([[4096, 42]], dtype=np.uint64)
        def arm(self, *_): pass
        def accessed(self, *_): return {42}
        def close(self): pass
    vm, backend = VM(), Backend()
    tracker = ToolAccessHistory(SimpleNamespace(access_history_steps=3, access_sample_every=8),
                                lambda _: None, backend=backend)
    for index in range(8):
        tracker.begin(vm, str(index), '/unused')
        tracker.finish(vm, str(index))
    assert backend.calls == 2 and tracker.profile(vm) == {4096: 1}
    vm._generation += 1
    tracker.begin(vm, 'restore', '/unused'); tracker.finish(vm, 'restore')
    assert backend.calls == 4 and tracker.profile(vm) == {4096: 2}
