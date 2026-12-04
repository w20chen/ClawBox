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
        if service.shared.exists():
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
        # A live mapping no longer pins the whole decoded object. Its immutable
        # SSD source and decoded inode stay stable across reclamation.
        assert service.transition(record, 'ssd')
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
    assert Path(record.cache+'.ready').read_bytes()[4096:] == b'\1\1'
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


def test_watermarks_include_external_memory_and_reclaim_live_objects(store):
    service, disk, _ = store
    service.pool.external_warm_bytes = 3*1024**2
    events = []
    service.emit = events.append
    source = disk/'large'
    source.write_bytes(b'A'*(4*1024**2))
    record = service.register(source)
    with service.native.open(record):
        for offset in range(0, record.logical_bytes, 65536):
            service.fault(record.container, record.cache, -1, offset, 4096)
            assert service.pool.accounted_bytes <= service.capacity
    assert any(e['event'] == 'snapshot_blocks_reclaimed' for e in events)
    assert service.pool.accounted_bytes < service.capacity*service.high
    # The original data is still recoverable after eviction.
    service.fault(record.container, record.cache, -1, 0, 4096)
    with open(record.cache,'rb') as stream:
        assert stream.read(4096) == b'A'*4096


def test_unrelated_object_fills_do_not_hold_the_global_lock(store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    service, disk, _ = store
    records = []
    for name in ('a', 'b'):
        source=disk/name;source.write_bytes(name.encode()*65536)
        records.append(service.register(source))
    entered, release = Event(), Event()
    original = service.native.lib.cb_store_fill
    def fill(handle, offset, length):
        if handle == service.handles[records[0].object_id]:
            entered.set()
            assert release.wait(5)
        return original(handle, offset, length)
    monkeypatch.setattr(service.native.lib, 'cb_store_fill', fill)
    def fault(record):service.fault(record.container, record.cache, -1, 0, 4096)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(fault,records[0])
        try:
            assert entered.wait(2)
            pool.submit(fault,records[1]).result(timeout=2)
        finally:release.set()
        first.result(timeout=2)
    assert service.pool.accounted_bytes == service.used and service.pending == 0


def test_short_client_disconnect_does_not_poison_page_service(store):
    from clawbox.cube.managed_snapshot import REQUEST, RESPONSE
    service,disk,_=store
    source=disk/'input';source.write_bytes(b'A'*65536)
    record=service.register(source)
    service.start(config_path=disk/'config.json')
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.connect(str(service.socket));client.sendall(b'partial')
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.connect(str(service.socket))
        client.sendall(REQUEST.pack(0,4096,-1,record.container.encode(),record.cache.encode(),0))
        data=bytearray()
        while len(data)<RESPONSE.size:data.extend(client.recv(RESPONSE.size-len(data)))
        assert RESPONSE.unpack(data)[0] == 0
    service.check()


def test_template_conversion_survives_run_cleanup_and_invalidates_on_change(store, monkeypatch):
    from clawbox.cube.managed_snapshot import SnapshotStore
    service,disk,ram=store
    source=disk/'template';source.write_bytes(b'A'*65536)
    persistent=disk/'templates';persistent.mkdir()
    service.template_cache=persistent
    record=service.register(source);canonical=Path(record.container)
    service.close()
    assert canonical.exists() and source.read_bytes()==b'A'*65536
    second=SnapshotStore(library=os.environ['CLAWBOX_STORE_LIB'],root=disk/'second',
        shared_root=ram/'second',cold_root=disk/'second-cold',shared_node=-1,
        capacity_bytes=8*1024**2,template_cache=persistent)
    try:
        original=second.native.pack
        monkeypatch.setattr(second.native,'pack',lambda *args:pytest.fail('unchanged template was repacked'))
        assert second.register(source).container==str(canonical)
        monkeypatch.setattr(second.native,'pack',original)
        source.write_bytes(b'B'*65536)
        changed=second.register(source)
        assert changed.container != str(canonical)
        second.fault(changed.container,changed.cache,-1,0,4096)
        assert Path(changed.cache).read_bytes()[:4096]==b'B'*4096
    finally:second.close()


def test_tool_hot_addresses_refresh_their_actual_cache_blocks(store):
    from types import SimpleNamespace
    from clawbox.experiments.page_access import _LineageRange
    service,disk,_=store
    source=disk/'input';source.write_bytes(b'A'*131072)
    record=service.register(source)
    service.templates['template']=record.object_id
    service.tracker=SimpleNamespace(backend=SimpleNamespace(layouts={'template':{
        (0,0):(0,'input','template',[_LineageRange(0,131072,0x40000000)])}}), close=lambda:None)
    vm=SimpleNamespace(template='template',sandbox_id='vm',_replica_memory_path=None)
    service.touch_hot(vm,{0x40001000})
    assert service.recency[record.object_id][0]>0
    assert service.recency[record.object_id][1]==0


def test_collection_waits_until_lineage_ownership_is_committed(store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    service, disk, _ = store
    snapshot = disk/'checkpoint'
    layers = Path(str(snapshot)+'.layers'); layers.mkdir()
    (layers/'delta').write_bytes(b'A'*65536)
    Path(str(snapshot)+'.lineage.json').write_text(json.dumps({'layers':[{'name':'delta'}]}))
    entered, release, collecting = Event(), Event(), Event()
    original = service.register
    def register(*args, **kwargs):
        record = original(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return record
    monkeypatch.setattr(service, 'register', register)
    def collect():
        collecting.set()
        service.release_owner('old-owner')
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(service.register_lineage, snapshot, owner='new-owner')
        try:
            assert entered.wait(2)
            cleanup = executor.submit(collect)
            assert collecting.wait(2)
            assert not cleanup.done()
        finally:
            release.set()
        record, = pending.result(timeout=3)
        cleanup.result(timeout=3)
    assert service.owners['new-owner'] == {record.object_id}
    service.fault(record.container, record.cache, -1, 0, 4096)
    assert Path(record.cache).read_bytes()[:4096] == b'A'*4096


def test_first_service_failure_is_preserved(store):
    from clawbox.cube.managed_snapshot import REQUEST, RESPONSE
    service, disk, _ = store
    events = []; service.emit = events.append
    source = disk/'input'; source.write_bytes(b'A'*65536)
    record = service.register(source)
    service.start(config_path=disk/'config.json')
    for offset in (record.logical_bytes, 0):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5); client.connect(str(service.socket))
            client.sendall(REQUEST.pack(offset,4096,-1,record.container.encode(),record.cache.encode(),0))
            data = bytearray()
            while len(data) < RESPONSE.size:
                chunk = client.recv(RESPONSE.size-len(data)); assert chunk
                data.extend(chunk)
            assert RESPONSE.unpack(data)[0] == 1
    assert isinstance(service.error, ValueError)
    failures = [e for e in events if e['event']=='snapshot_service_failed']
    assert len(failures)==1 and 'outside immutable snapshot' in failures[0]['traceback']
    with pytest.raises(RuntimeError, match='outside immutable snapshot'):
        service.close()


def test_concurrent_faults_with_only_one_block_of_headroom(store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    service, disk, _ = store
    records = []
    for name in ('a','b'):
        source=disk/name; source.write_bytes(name.encode()*65536)
        records.append(service.register(source))
    service.capacity = service.used+65536
    entered, release = Event(), Event()
    original = service.native.lib.cb_store_fill
    def fill(handle, offset, length):
        if handle==service.handles[records[0].object_id]:
            entered.set(); assert release.wait(5)
        return original(handle,offset,length)
    monkeypatch.setattr(service.native.lib, 'cb_store_fill', fill)
    def fault(record): service.fault(record.container, record.cache, -1, 0, 4096)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first=executor.submit(fault,records[0])
        try:
            assert entered.wait(2)
            second=executor.submit(fault,records[1])
        finally: release.set()
        first.result(timeout=5);second.result(timeout=5)
    assert service.pending==0 and service.used<=service.capacity
    assert not service.protected


def test_duplicate_faults_share_the_last_available_block(store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    service,disk,_=store
    source=disk/'input';source.write_bytes(b'A'*65536)
    record=service.register(source)
    service.capacity=service.used+65536
    entered,release=Event(),Event()
    original=service.native.lib.cb_store_fill
    calls=[]
    def fill(*args):
        calls.append(1);entered.set();assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(service.native.lib,'cb_store_fill',fill)
    def fault():service.fault(record.container,record.cache,-1,0,4096)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first=executor.submit(fault)
        try:
            assert entered.wait(2)
            second=executor.submit(fault)
        finally:release.set()
        first.result(timeout=5);second.result(timeout=5)
    assert len(calls)==1 and service.pending==0
    assert service.used<=service.capacity and not service.protected


def test_demand_read_ahead_is_bounded_and_only_uses_free_capacity(store):
    service,disk,_=store
    source=disk/'input';source.write_bytes(b'A'*(2*1024**2))
    record=service.register(source)
    service.fault(record.container,record.cache,-1,0,4096,read_ahead=True)
    assert Path(record.cache).stat().st_blocks*512 == 1024**2
    assert service.pool.accounted_bytes==service.used
    service.transition(record,'ssd')
    service.capacity=service.used+65536
    service.fault(record.container,record.cache,-1,0,4096,read_ahead=True)
    assert Path(record.cache).stat().st_blocks*512 == 65536
    service.fault(record.container,record.cache,-1,65536,4096,read_ahead=True)
    assert service.used<=service.capacity and service.pending==0
    with open(record.cache,'rb') as stream:
        stream.seek(65536);assert stream.read(4096)==b'A'*4096


def test_blocked_reclamation_does_not_stop_unrelated_faults(store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    service,disk,_=store
    records=[]
    for name in ('a','b'):
        source=disk/name;source.write_bytes(name.encode()*(2*1024**2))
        records.append(service.register(source))
    service.fault(records[0].container,records[0].cache,-1,0,2*1024**2)
    entered,release=Event(),Event()
    original=service.native.lib.cb_store_discard
    def discard(*args):
        entered.set();assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(service.native.lib,'cb_store_discard',discard)
    required=service.headroom()+65536
    with ThreadPoolExecutor(max_workers=2) as executor:
        reclaim=executor.submit(service.reclaim_for_borrow,required)
        try:
            assert entered.wait(2)
            executor.submit(service.fault,records[1].container,records[1].cache,-1,0,4096).result(timeout=2)
        finally:release.set()
        reclaim.result(timeout=3)
    assert service.headroom()>=required
    assert service.pool.accounted_bytes==service.used and not service.pending


def test_watermark_reclamation_is_split_into_bounded_batches(store):
    service,disk,_=store
    source=disk/'input';source.write_bytes(b'A'*(3*1024**2))
    record=service.register(source)
    service.fault(record.container,record.cache,-1,0,record.logical_bytes)
    service.reclaim_batch_bytes=65536
    events=[];service.emit=events.append
    service.capacity=service.used+65536
    before=service.used
    service.make_room(65536)
    assert before-service.used==65536
    assert service.reclaiming
    assert sum(e['released_bytes'] for e in events)==65536
    assert events[0]['blocks']==1
