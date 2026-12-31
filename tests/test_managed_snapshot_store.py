"""Idle snapshot placement, publication, leases and unified borrowing budget."""
import ctypes as C
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import pytest
pytestmark=pytest.mark.skipif(os.name!='posix' or not os.environ.get('CLAWBOX_STORE_LIB'),
                             reason='requires isolated Linux native library')
RAM_ROOT = os.environ.get('CLAWBOX_STORE_TEST_RAM', '/dev/shm')
@pytest.fixture
def store(request):
    from clawbox.cube.managed_snapshot import SnapshotStore
    from clawbox.experiments.snapshot_pool import WarmSnapshotPool
    with tempfile.TemporaryDirectory(dir=os.environ['CLAWBOX_STORE_TEST_SSD']) as disk, tempfile.TemporaryDirectory(dir=RAM_ROOT) as ram:
        disk,ram=Path(disk),Path(ram)
        pool=WarmSnapshotPool(8*1024**2,borrow_capacity_bytes=8*1024**2)
        store=SnapshotStore(library=os.environ['CLAWBOX_STORE_LIB'],root=disk/'service',
            shared_root=ram/'shared',cold_root=disk/'cold',shared_node=-1,
            capacity_bytes=8*1024**2,pool=pool,local_roots={-1:ram/'local'},local_capacity_bytes=1024**2,
            tiered_encoding=getattr(request, 'param', False))
        yield store,disk,ram
        if store.shared.exists():store.close()

def register(store,disk,name='input',data=b'A'*65536,**kwargs):
    path=disk/name;path.write_bytes(data)
    return store.register(path,**kwargs)


@pytest.mark.parametrize('store', [True], indirect=True)
def test_tier_levels_follow_heat_and_recode_both_directions(store, monkeypatch):
    import struct
    service, disk, _ = store
    calls = []
    for method in ('pack', 'repack'):
        native = getattr(service.native, method)
        def observed(*args, native=native, **kwargs):
            calls.append(kwargs['level'])
            return native(*args, **kwargs)
        monkeypatch.setattr(service.native, method, observed)

    data = b'A'*65536 + os.urandom(65536) + bytes(65536)
    record = register(service, disk, data=data, home_node=-1, next_use=time.monotonic())
    assert record.tier == 'shared_raw' and calls == [0]
    for tier in ('shared_compressed', 'ssd', 'local_compressed', 'shared_raw'):
        assert service.transition(record, tier)
        blob = Path(record.container).read_bytes()
        encodings = [struct.unpack_from('=QQII', blob, 4096 + index*24)[3] for index in range(3)]
        assert encodings == [1 if tier == 'shared_raw' else 2, 1, 0]
        library = service.native.lib
        library.cb_store_read.argtypes = [C.c_void_p, C.c_uint64, C.c_uint64, C.c_void_p]
        handle = library.cb_store_open(os.fsencode(record.container))
        try:
            output = C.create_string_buffer(len(data))
            assert library.cb_store_read(handle, 0, len(data), output) == 0
            assert output.raw == data
        finally:
            library.cb_store_close(handle)
    assert calls == [0, 1, 6, 1, 0]
    assert register(service, disk, name='cold-source').tier == 'ssd' and calls[-1] == 6


def test_compacted_generation_switch_keeps_leased_predecessors(store):
    from clawbox.cube.managed_snapshot import atomic_json
    service, disk, _ = store
    def publish(name, count):
        directory = disk/(name+'.layers')
        directory.mkdir()
        layers = []
        for layer in range(count):
            source = directory/f'{layer:06}.mem'
            ranges = []
            with source.open('wb') as stream:
                stream.truncate(64*4096)
                for page in range(layer, 64, count):
                    stream.seek(page*4096)
                    stream.write(bytes([page])*4096)
                    ranges.append(dict(gpa=page*4096, offset=page*4096, length=4096))
            if count == 1:
                ranges = [dict(gpa=0, offset=0, length=64*4096)]
            layers.append(dict(name=source.name, ranges=ranges))
        atomic_json(disk/(name+'.lineage.json'), dict(schema_version=2, logical_bytes=64*4096, layers=layers))
        return service.register_lineage(disk/name, owner='vm')

    previous, other = publish('fragmented', 2)
    before = (disk/'fragmented.lineage.json').read_bytes()
    with (service.registry/(previous.object_id+'.lease')).open('rb') as lease:
        fcntl.flock(lease, fcntl.LOCK_SH)
        current, = publish('compact', 1)
        assert service.owners['vm'] == {current.object_id}
        assert (disk/'fragmented.lineage.json').read_bytes() == before
        assert Path(previous.container).exists() and not Path(other.container).exists()
        service.native.verify(previous.container, previous.logical_bytes)
    service.collect()
    assert not Path(previous.container).exists() and Path(current.container).exists()


@pytest.fixture
def qos_store(monkeypatch, tmp_path, request):
    monkeypatch.setenv('CB_STORE_QOS_SHM_PATH', str(tmp_path/'.qos-pressure.v1'))
    return request.getfixturevalue('store')


def test_qos_high_preempts_encoding_and_recovers_after_all_nodes(qos_store):
    service, disk, _ = qos_store
    head = disk/'vm'
    source = disk/'vm.layers'/'delta'
    source.parent.mkdir()
    source.write_bytes(b'X'*65536)
    (disk/'vm.lineage.json').write_text(json.dumps(dict(layers=[dict(name='delta')])))
    def submit():
        return service.register_lineage_async(head, owner='vm', owned_bytes=65536,
                                              next_use=time.monotonic()+60)
    notify = service.pool.managed_store_pressure
    with service.foreground_checkpoint():
        assert submit()
        until = time.monotonic()+3
        while not list(service.cold.iterdir()):
            assert time.monotonic() < until
            time.sleep(.001)
        notify(0, True)
        assert not service.wait_lineage('vm')
    assert source.read_bytes() == b'X'*65536 and not list(service.cold.iterdir())
    notify(1, True)
    notify(0, False)
    assert not submit()
    assert service.storage_usage()['qos_shed_count'] >= 2
    notify(1, False)
    assert submit() and len(service.wait_lineage('vm')) == 1


def test_urgent_reservations_release_shed_on_failure(qos_store):
    from types import SimpleNamespace
    from clawbox.experiments.policy import checkpoint_reservations
    service, _, _ = qos_store
    lifecycle = SimpleNamespace(managed_snapshot_store=service)
    with pytest.raises(RuntimeError, match='pause failed'):
        with checkpoint_reservations([lifecycle], None, urgent=True):
            with service.emergency_reclaim():
                assert len(service.qos.high) == 2
            assert service.qos.blocked()
            raise RuntimeError('pause failed')
    assert not service.qos.blocked()


def test_qos_high_cancels_warm_copy_without_publishing(qos_store, monkeypatch):
    service, disk, _ = qos_store
    record = register(service, disk, data=os.urandom(1 << 20))
    service.owners['vm'] = {record.object_id}
    service.update_next_use('vm', time.monotonic()+.4, None)
    monkeypatch.setattr(service, '_promotion_due', lambda *args, **kwargs: True)
    copy = service.native.copy
    def preempt(*args):
        copy(*args)
        service.set_node_pressure(0, True)
    monkeypatch.setattr(service.native, 'copy', preempt)
    service.rebalance()
    assert record.tier == 'ssd' and not list(service.shared.iterdir()) and not service.pending
    service.rebalance()
    assert record.tier == 'ssd'
    monkeypatch.setattr(service.native, 'copy', copy)
    service.set_node_pressure(0, False)
    service.rebalance()
    assert record.tier == 'shared_compressed' and record.object_id in service.qos.pending
    assert service.transition(record, 'ssd') and service.qos.outcomes[-1][0] is False


def test_qos_aging_preserves_small_queued_work_and_rotates_vms(qos_store, monkeypatch):
    service, disk, _ = qos_store
    small = dict(submitted=1., priority=(1, 0))
    large = dict(submitted=2., priority=(1 << 30, 0))
    assert service._queue_priority(small, 2.1) > service._queue_priority(large, 2.1)
    records = [register(service, disk, name=str(index)) for index in range(3)]
    service.owners.update(big={record.object_id for record in records[:2]}, small={records[2].object_id})
    service.update_next_use('big', time.monotonic()+.1, None)
    service.update_next_use('small', time.monotonic()+.2, None)
    order = []
    def promote(record, *args, **kwargs):
        order.append(record)
        return len(order) == 1
    monkeypatch.setattr(service, '_promote', promote)
    service.rebalance()
    assert order == [records[0], records[2]]
    order.clear()
    service.rebalance()
    assert order[0] is records[2]

def test_transitions_pin_sources_and_collection(store):
    service,disk,_=store
    record=register(service,disk,home_node=-1)
    assert service.transition(record, 'shared_compressed')
    assert Path(record.source).stat().st_blocks==0
    assert record.tier=='shared_compressed'
    assert service.pool.accounted_bytes==service.used
    with (service.registry/(record.object_id+'.lease')).open('r+b') as lease:
        fcntl.flock(lease,fcntl.LOCK_SH)
        assert not service.transition(record,'ssd')
        service.collect();assert record.object_id in service.records
        with pytest.raises(RuntimeError,match='stop owned VMs'):service.close()
    for tier in ['shared_raw','shared_compressed','local_compressed','ssd']:
        assert service.transition(record,tier)
        assert service.pool.accounted_bytes==service.used
    service.collect();assert not service.records
    assert service.pool.accounted_bytes==service.workspace

def test_external_template_never_converted_and_tagged_parent_retained(store):
    service,disk,_=store
    original=disk/'template';original.write_bytes(b'base'*1024)
    inode=original.stat();raw=original.read_bytes()
    head=disk/'checkpoint';layers=Path(str(head)+'.layers');layers.mkdir()
    delta=layers/'delta';delta.write_bytes(b'D'*4096)
    doc={'layers':[{'name':'base','external_path':str(original)},{'name':'delta'}]}
    Path(str(head)+'.lineage.json').write_text(json.dumps(doc))
    records=service.register_lineage(head,owner='vm',next_use=time.monotonic()+60)
    assert len(records)==1 and original.read_bytes()==raw and original.stat().st_mtime_ns==inode.st_mtime_ns
    doc['layers']=[{'name':'parent','external_path':str(delta)},{'name':'base','external_path':str(original)}]
    Path(str(head)+'.lineage.json').write_text(json.dumps(doc))
    assert service.register_lineage(head,owner='vm')==records
    service.release_owner('vm');assert not service.records

def test_borrow_budget_reclaims_only_unpinned_snapshot_storage(store):
    service,disk,_=store
    record=register(service,disk,data=os.urandom(2*1024**2))
    assert service.transition(record, 'shared_compressed')
    service.owners['vm']={record.object_id}
    service.forecasts['vm']=(None,None)
    before=service.used
    freed=service.reclaim_for_borrow(service.capacity-service.workspace)
    assert freed>0 and service.used<before and record.tier=='ssd'
    service.pool.reserve_borrow('vm',service.capacity-service.used)
    assert not service.transition(record,'shared_raw')
    service.pool.release_borrow('vm')

def test_failed_publication_preserves_raw_staging(store,monkeypatch):
    import clawbox.cube.managed_snapshot as module
    service,disk,_=store
    source=disk/'input';source.write_bytes(b'A'*65536)
    def fail(*args):raise OSError('publication failed')
    monkeypatch.setattr(module,'atomic_json',fail)
    with pytest.raises(OSError,match='publication failed'):service.register(source)
    assert source.read_bytes()==b'A'*65536 and not service.records
    assert not list(service.cold.iterdir()) and not list(service.registry.iterdir())
    assert service.pending == 0 and service.used == service.workspace


def test_four_independent_registers_pack_in_parallel(store, monkeypatch):
    service, disk, _ = store
    original = service.native.pack
    lock = threading.Lock()
    release = threading.Event()
    four_active = threading.Event()
    active = maximum = 0

    def pack(*args, **kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            if active == 4:
                four_active.set()
        try:
            assert release.wait(5)
            return original(*args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(service.native, 'pack', pack)
    paths = []
    for index in range(4):
        path = disk/f'parallel-{index}'
        path.write_bytes(bytes([65+index])*65536)
        paths.append(path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(service.register, path) for path in paths]
        assert four_active.wait(5)
        release.set()
        records = [future.result(timeout=5) for future in futures]
    assert maximum == 4
    assert len({record.object_id for record in records}) == 4


def test_concurrent_registration_of_one_source_publishes_once(store, monkeypatch):
    service, disk, _ = store
    source = disk/'same-source'
    source.write_bytes(b'A'*65536)
    original = service.native.pack
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def pack(*args, **kwargs):
        nonlocal calls
        calls += 1
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(service.native, 'pack', pack)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(service.register, source)
        assert entered.wait(5)
        second = pool.submit(service.register, source)
        release.set()
        one, two = first.result(timeout=5), second.result(timeout=5)
    assert one is two and calls == 1 and len(service.records) == 1


def test_collect_waits_for_object_transition(store, monkeypatch):
    service, disk, _ = store
    record = register(service, disk)
    service.owners['vm'] = {record.object_id}
    original = service.native.copy
    entered = threading.Event()
    release = threading.Event()

    def copy(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(service.native, 'copy', copy)
    with ThreadPoolExecutor(max_workers=2) as pool:
        moving = pool.submit(service.transition, record, 'shared_compressed')
        assert entered.wait(5)
        collecting = pool.submit(service.collect)
        release.set()
        assert moving.result(timeout=5)
        collecting.result(timeout=5)
    assert service.records[record.object_id] is record
    assert record.tier == 'shared_compressed'


def test_close_waits_for_inflight_registration(store, monkeypatch):
    service, disk, _ = store
    source = disk/'closing-source'
    source.write_bytes(b'A'*65536)
    original = service.native.pack
    entered = threading.Event()
    release = threading.Event()

    def pack(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(service.native, 'pack', pack)
    with ThreadPoolExecutor(max_workers=2) as pool:
        registering = pool.submit(service.register, source)
        assert entered.wait(5)
        closing = pool.submit(service.close)
        time.sleep(.05)
        assert not closing.done()
        release.set()
        registering.result(timeout=5)
        closing.result(timeout=5)
    assert not service.shared.exists() and service._active_operations == 0


def test_async_lineage_returns_before_pack_and_restore_waits(store, monkeypatch):
    service, disk, _ = store
    head = disk/'checkpoint'
    layers = Path(str(head)+'.layers'); layers.mkdir()
    source = layers/'delta'; source.write_bytes(b'A'*65536)
    Path(str(head)+'.lineage.json').write_text(json.dumps({
        'layers': [{'name': 'delta'}],
    }))
    original = service.native.pack
    entered = threading.Event()
    release = threading.Event()

    def pack(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(service.native, 'pack', pack)
    assert service.register_lineage_async(head, owner='vm', owned_bytes=65536,
        next_use=time.monotonic()+1000, next_use_expires_at=time.monotonic()+30)
    assert entered.wait(5)
    assert source.read_bytes() == b'A'*65536
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(service.wait_lineage, 'vm')
        time.sleep(.05)
        assert not waiting.done()
        release.set()
        records = waiting.result(timeout=5)
    assert len(records) == 1
    assert source.stat().st_blocks == 0
    assert os.getxattr(source, 'user.clawbox.object').decode() == records[0].object_id


@pytest.mark.parametrize('reason', ['restore', 'release'])
def test_cancel_in_flight_pack_while_checkpoint_still_holds_priority(store, reason):
    service, disk, _ = store
    head = disk/'checkpoint'
    layers = Path(str(head)+'.layers')
    layers.mkdir()
    source = layers/'delta'
    source.write_bytes(b'R'*65536)
    parent = register(service, disk)
    service.owners['vm'] = {parent.object_id}
    Path(str(head)+'.lineage.json').write_text(json.dumps(dict(layers=[
        dict(name='delta'), dict(name='base', external_path=parent.source)])))
    events = []
    service.emit = events.append
    before = set(service.cold.iterdir())
    with ThreadPoolExecutor(1) as callers:
        with service.foreground_checkpoint():
            assert service.register_lineage_async(head, owner='vm', owned_bytes=65536,
                                                  next_use=time.monotonic()+600)
            deadline = time.monotonic()+5
            while set(service.cold.iterdir()) == before:
                assert time.monotonic() < deadline
                time.sleep(.002)
            waiting = callers.submit(service.wait_lineage, 'vm', cancel_if_queued=True, reason=reason)
            assert waiting.result(timeout=2) == [parent]
            assert set(service.cold.iterdir()) == before
    assert source.read_bytes() == b'R'*65536
    assert 'user.clawbox.object' not in os.listxattr(source)
    assert service.owners['vm'] == {parent.object_id}
    assert service.pending == 0 and not service._lineage_pins
    assert any(e['event']=='snapshot_lineage_encode_wait' and e['status']=='cancelled' for e in events)
    assert not service._encode_seconds_per_byte
    service.check()


def test_async_lineage_admission_skips_unprofitable_and_queues_busy_work(store, monkeypatch):
    service, disk, _ = store
    original = service.native.pack
    release = threading.Event()
    one_active = threading.Event()
    calls = 0
    events = []

    def pack(*args, **kwargs):
        nonlocal calls
        calls += 1
        one_active.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    def lineage(name):
        head = disk/name
        layers = Path(str(head)+'.layers'); layers.mkdir()
        source = layers/'delta'; source.write_bytes(name.encode()*4096)
        Path(str(head)+'.lineage.json').write_text(json.dumps({
            'layers': [{'name': 'delta'}],
        }))
        return head, source

    monkeypatch.setattr(service.native, 'pack', pack)
    service.emit = events.append
    now = time.monotonic()
    head, _ = lineage('accepted')
    assert service.register_lineage_async(head, owner='accepted', owned_bytes=32768,
        next_use=now+10, next_use_expires_at=now+30)
    assert one_active.wait(5)

    skipped = {}
    for owner, placement in {
        'busy': dict(next_use=now+1000, next_use_expires_at=now+30),
        'unknown': {},
        'near': dict(next_use=now+10, next_use_expires_at=now+30),
        'stale': dict(next_use=now+1000, next_use_expires_at=now-1),
    }.items():
        head, source = lineage(owner)
        skipped[owner] = (source, source.read_bytes())
        assert service.register_lineage_async(head, owner=owner, owned_bytes=1024**3,
                                              **placement) == (owner == 'busy')
        assert service.wait_lineage(owner, cancel_if_queued=True) == []

    assert calls == 1
    for source, raw in skipped.values():
        assert source.read_bytes() == raw and source.stat().st_blocks > 0
        assert 'user.clawbox.object' not in os.listxattr(source)
    reasons = {event['owner']: event['reason'] for event in events
               if event['event'] == 'snapshot_lineage_encode_skipped'}
    assert reasons == {
        repr('unknown'): 'next_use_unknown',
        repr('near'): 'idle_window_too_short',
        repr('stale'): 'next_use_stale',
    }

    release.set()
    service.wait_lineage('accepted')


def test_busy_encoder_bounded_priority_latest_generation_and_cancellation(store, monkeypatch):
    service, _, _ = store
    monkeypatch.setattr('clawbox.cube.managed_snapshot.ENCODE_QUEUE_LIMIT', 3)
    running, release = threading.Event(), threading.Event()
    calls = []

    def encode(snapshot, **kwargs):
        calls.append(snapshot)
        running.set()
        assert release.wait(5)
        return []

    monkeypatch.setattr(service, 'register_lineage', encode)

    def submit(owner, size, generation=''):
        return service.register_lineage_async(owner+generation, owner=owner,
            owned_bytes=size*1024**2, next_use=time.monotonic()+300.)

    assert submit('active', 1) and running.wait(2)
    try:
        assert submit('small', 2) and submit('medium', 8) and submit('large', 32, '-old')
        assert not submit('lowest', 1)
        assert submit('large', 16, '-new') and submit('cancel', 64)
        assert set(service._lineage_queue) == {'medium', 'large', 'cancel'}
        assert service.wait_lineage('cancel', cancel_if_queued=True) == []
        assert submit('stale', 128)
        service.update_next_use('stale', None, None, revision=1)
        assert calls == ['active']
    finally:
        release.set()
    service.wait_lineage('medium')
    assert calls == ['active', 'large-new', 'medium']
    assert not service._lineage_queue


def test_async_lineage_failure_is_reported_and_raw_source_survives(store, monkeypatch):
    service, disk, _ = store
    head = disk/'checkpoint'
    layers = Path(str(head)+'.layers'); layers.mkdir()
    source = layers/'delta'; source.write_bytes(b'A'*65536)
    Path(str(head)+'.lineage.json').write_text(json.dumps({
        'layers': [{'name': 'delta'}],
    }))
    monkeypatch.setattr(service.native, 'pack', lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError('encode failed')
    ))
    assert service.register_lineage_async(head, owner='vm', owned_bytes=65536,
        next_use=time.monotonic()+1000, next_use_expires_at=time.monotonic()+30)
    with pytest.raises(RuntimeError, match='encode failed'):
        service.wait_lineage('vm')
    with pytest.raises(RuntimeError, match='lineage encoding failed'):
        service.check()
    assert source.read_bytes() == b'A'*65536

def test_start_has_no_socket_and_does_not_overwrite_another_config(store):
    service,disk,_=store;config=disk/'config.json';config.write_text('previous')
    with pytest.raises(RuntimeError,match='already exists'):service.start(config, lock_path=disk/'store.lock')
    assert config.read_text()=='previous'
    config.unlink();service.start(config, lock_path=disk/'store.lock')
    assert set(json.loads(config.read_text()))=={'library','registry'}
    assert not hasattr(service,'server') and not hasattr(service,'fault')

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


def test_compressed_memory_publication_never_writes_ssd_or_repacks(store, monkeypatch):
    service, disk, _ = store
    calls = []
    original = service.native.pack
    def pack(source, destination, *args, **kwargs):
        calls.append(Path(destination).parent)
        return original(source, destination, *args, **kwargs)
    monkeypatch.setattr(service.native, 'pack', pack)
    monkeypatch.setattr(service, '_cost',
                        lambda stored, data: 30 if stored == data else 120)
    record = register(service, disk, data=b'A'*65536, next_use=time.monotonic()+60)
    assert record.tier == 'shared_compressed'
    assert calls == [service.shared]
    def forbidden(*args, **kwargs):
        pytest.fail('same-encoding migration must copy compressed bytes')
    monkeypatch.setattr(service.native, 'repack', forbidden)
    before = Path(record.container).read_bytes()
    assert service.transition(record, 'ssd')
    assert Path(record.container).read_bytes() == before
    assert service.transition(record, 'shared_compressed')
    assert Path(record.container).read_bytes() == before


def test_bounded_memory_pack_falls_back_without_unaccounted_partial_files(store):
    service, disk, _ = store
    service._cost = lambda stored, data: 30 if stored == data else 120
    service.pool.reserve_borrow('busy', service.capacity-service.workspace-16384)
    record = register(service, disk, data=os.urandom(65536), next_use=time.monotonic()+60)
    assert record.tier == 'ssd'
    assert not list(service.shared.iterdir())
    assert service.pending == 0 and service.used == service.workspace


def test_earlier_snapshot_replaces_later_one_below_high_watermark(store):
    service, disk, _ = store
    deadline = time.monotonic()+600
    old = register(service, disk, 'old', os.urandom(4*1024**2))
    assert service.transition(old, 'shared_compressed')
    service.owners['old'] = {old.object_id}
    service.update_next_use('old', deadline, deadline+1, revision=1)
    assert service.used < service.capacity*service.high
    new = register(service, disk, 'new', os.urandom(3*1024**2))
    service.owners['new'] = {new.object_id}
    service.update_next_use('new', time.monotonic()+.5, time.monotonic()+5, revision=1)
    service.rebalance()
    assert old.tier == 'ssd' and new.tier == 'shared_compressed'
    assert service.pool.accounted_bytes <= service.capacity


def test_forecast_commit_preserves_newer_revision_and_expiry(store, monkeypatch):
    service, disk, _ = store
    head = disk/'checkpoint'
    layers = Path(str(head)+'.layers');layers.mkdir()
    (layers/'delta').write_bytes(b'A'*65536)
    Path(str(head)+'.lineage.json').write_text(json.dumps({'layers':[{'name':'delta'}]}))
    original = service.register
    now = time.monotonic()
    def register_and_update(*args, **kwargs):
        value = original(*args, **kwargs)
        service.update_next_use('vm', now+120, now+5, revision=2)
        return value
    monkeypatch.setattr(service, 'register', register_and_update)
    records = service.register_lineage(head, owner='vm', next_use=now+60,
        next_use_expires_at=now+3, next_use_revision=1)
    assert service.forecasts['vm'] == (now+120, now+5)
    service.update_next_use('vm', now, None, revision=1)
    assert service.forecasts['vm'] == (now+120, now+5)
    service.update_next_use('vm', now, now-1, revision=3)
    assert service._deadline(records[0].object_id) is None


def test_updated_forecast_promotes_parked_snapshot(store):
    service, disk, _ = store
    record = register(service, disk)
    assert record.tier == 'ssd'
    service.owners['vm'] = {record.object_id}
    service.update_next_use('vm', time.monotonic()+.5, time.monotonic()+5, revision=1)
    service.rebalance()
    assert record.tier == 'shared_compressed'


@pytest.mark.parametrize('race', ['reader', 'forecast_changed'])
def test_restore_or_revised_deadline_during_copy_keeps_original(store, monkeypatch, race):
    service, disk, _ = store
    record = register(service, disk)
    service.owners['vm'] = {record.object_id}
    service.update_next_use('vm', time.monotonic()+.7, time.monotonic()+5)
    events = []
    service.emit = events.append
    original = service.native.copy
    with (service.registry/(record.object_id+'.lease')).open('rb') as lease:
        def race_copy(*args):
            if race == 'reader':
                fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            else:
                service.update_next_use('vm', None, None)
            original(*args)
        monkeypatch.setattr(service.native, 'copy', race_copy)
        service.rebalance()
    assert record.tier == 'ssd' and Path(record.container).exists()
    assert not list(service.shared.iterdir()) and service.pending == 0
    assert any(e.get('reason') == race and e['moved_bytes'] > 0 for e in events)


def test_encoding_prices_private_bytes_and_observed_slowdown(store):
    service, disk, _ = store
    events = []
    service.emit = events.append
    def skip(size):
        assert not service.register_lineage_async(
            disk/'unused', owner='vm', owned_bytes=size, next_use=time.monotonic()+1)
        return events[-1]
    assert skip(0)['reason'] == 'no_private_blocks'
    assert skip(128*1024**2)['estimated_service_seconds'] == 2
    service._encode_seconds_per_byte.extend([1/(32*1024**2)] * 4)
    assert skip(128*1024**2)['estimated_service_seconds'] == 4
    assert skip(64*1024**2)['estimated_service_seconds'] == 2


def test_promotion_accounts_for_partial_reads_and_stalled_copies(store):
    service, disk, _ = store
    record = register(service, disk, data=os.urandom(1024**2))
    deadline = time.monotonic()+.8
    assert service._promotion_due(record, deadline)
    service._boot_read_bytes.extend([65536]*4)
    assert not service._promotion_due(record, deadline)
    service._boot_read_bytes.clear()
    service._promotion_seconds_per_byte.extend([.05/1024**2]*4)
    assert not service._promotion_due(record, deadline)


def test_promotion_uses_per_layer_reads_before_role_and_size_bucket(store):
    import struct
    from types import SimpleNamespace
    service, disk, _ = store
    service.restore_fault_history = True
    snapshot = disk/'feedback'
    layers = Path(str(snapshot)+'.layers')
    layers.mkdir()
    records = [register(service, layers, name=str(index), data=os.urandom(size))
               for index, size in enumerate([1024**2]*4+[2*1024**2])]
    for record in records:
        service._object_roles[record.object_id] = 'tool'
    cold, hot, similar, other_role, larger = records
    service._object_roles[other_role.object_id] = 'runtime'
    vm = SimpleNamespace(sandbox_id='feedback', role='tool', template='tpl')
    ranges = [dict(offset=0, gpa=0, length=4096)]
    for record, demand, prefetch in [(hot, 512*1024, 512*1024)] + [(cold, 4096, 0)]*4:
        service._arm_fault_windows(vm, snapshot, [dict(name=Path(record.source).name, ranges=ranges)])
        with open(record.container+'.fault-window', 'r+b') as trace:
            trace.write(struct.pack('=QQ', 1, 1))
            trace.seek(1024*8)
            trace.write(struct.pack('=6Q', 1, 0, demand, 1, 0, prefetch))
        service.observe_restore_faults(vm)
    deadline = time.monotonic()+.8
    assert [service._promotion_due(record, deadline) for record in records] == [False, True, False, True, True]


def test_runtime_warm_value_accounts_for_density_reuse_and_capacity(store):
    service, _, _ = store
    assert service.runtime_warm_candidate(512 << 20, None, None)
    service._runtime_late.append(64 << 20)
    assert service.runtime_warm_candidate(512 << 20, None, None)
    assert not service.runtime_warm_candidate(2048 << 20, None, None)
    assert not service.runtime_warm_candidate(512 << 20, time.monotonic()+600, None)
    service.pool.reserve_cache('cache', 5 << 20)
    assert not service.runtime_warm_candidate(512 << 20, None, None)
    service.pool.release_cache('cache')


def test_runtime_warm_promotion_prioritizes_net_late_benefit(store, monkeypatch):
    service, disk, _ = store
    service.runtime_warm_promotion = True
    records = [register(service, disk, name=name, data=os.urandom(1 << 20)) for name in ('cool', 'hot')]
    owner = ('vm', 'runtime')
    service.owners[owner] = {record.object_id for record in records}
    service.update_next_use(owner, time.monotonic()+.8, None)
    for record, amount in zip(records, [640 << 10, 1024 << 10]):
        service._object_roles[record.object_id] = 'runtime'
        service._layer_late[record.object_id] = [amount]
    order = []
    monkeypatch.setattr(service, '_promote', lambda record, *args, **kwargs: order.append(record))
    service.rebalance()
    assert order == records[::-1]


@pytest.mark.parametrize('reader', [False, True])
def test_runtime_wait_promotion_uses_late_faults_and_reader_wins(store, monkeypatch, reader):
    import mmap
    import struct
    from types import SimpleNamespace
    service, disk, _ = store
    service.restore_fault_history = service.runtime_warm_promotion = True
    service._placement_interval = .05
    service.restore_rate = 2 << 20
    snapshot = disk/'feedback'
    layers = disk/'feedback.layers'
    layers.mkdir()
    record = register(service, layers, data=os.urandom(1 << 20))
    owner = ('feedback', 'runtime')
    service.owners[owner] = {record.object_id}
    vm = SimpleNamespace(sandbox_id='vm', role='runtime', template='tpl', _generation=1)
    service._arm_fault_windows(vm, snapshot, [dict(name='input', ranges=[dict(offset=0, gpa=0, length=4096)])])
    with open(record.container+'.fault-window', 'r+b') as trace, mmap.mmap(trace.fileno(), 0) as counters:
        struct.pack_into('=Q', counters, 0, 1)
        struct.pack_into('=Q', counters, 1026*8, 4096)
        service.observe_restore_faults(vm)
        for stage, amount in [('relay', 65536), ('tool_q', 262144), ('steady', 1048576)]:
            struct.pack_into('=Q', counters, 1026*8, amount)
            service.fault_stage(vm, stage)
    assert service.runtime_late_seconds() == (1048576-4096)/service.restore_rate
    assert service._promotion_estimate(record)['saved_seconds'] == .5
    service._promotion_seconds_per_byte.append(1/(1 << 20))
    assert not service._promotion_due(record, time.monotonic()+1.5)
    service._promotion_seconds_per_byte.clear()
    service._promotion_seconds_per_byte.append(1/(8 << 20))
    assert service._promotion_due(record, time.monotonic()+.6)
    started, resume, finished = threading.Event(), threading.Event(), threading.Event()
    copy = service.native.copy

    def gated_copy(*args):
        started.set()
        assert resume.wait(3)
        copy(*args)

    def observe(event):
        if event['event'] in ('snapshot_object_move_aborted', 'snapshot_object_tier_changed'):
            finished.set()

    monkeypatch.setattr(service.native, 'copy', gated_copy)
    service.emit = observe
    service.update_next_use(owner, time.monotonic()+1, time.monotonic()+2)
    service.start(disk/'config', lock_path=disk/'guard')
    with (service.registry/(record.object_id+'.lease')).open('rb') as lease:
        assert started.wait(3)
        try:
            if reader:
                service.wait_lineage(owner, cancel_if_queued=True)
                fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
        finally:
            resume.set()
        assert finished.wait(3)
        with service._placement_lock:
            assert record.tier == ('ssd' if reader else 'shared_compressed')
            assert not service.pending and bool(list(service.shared.iterdir())) != reader


def test_promotion_needs_time_space_and_positive_copy_benefit(store):
    service, disk, _ = store
    record = register(service, disk, data=os.urandom(1024**2))
    service.owners['vm'] = {record.object_id}
    now = time.monotonic()
    service.update_next_use('vm', now, now+10)
    service.rebalance()
    assert record.tier == 'ssd'
    service.update_next_use('vm', now+.8, now+10)
    service.pool.reserve_borrow('other', 5*1024**2)
    service.rebalance()
    assert record.tier == 'ssd'
    service.pool.release_borrow('other')
    service.encoded_placement = 'ssd'
    service.rebalance()
    assert record.tier == 'ssd'
    service.encoded_placement = 'next-use'
    service.reclaim_rate = service.restore_rate
    service.rebalance()
    assert record.tier == 'ssd'
    service.reclaim_rate *= 2
    service.rebalance()
    assert record.tier == 'shared_compressed'


def test_background_placement_coalesces_nonblocking_updates(store):
    from threading import Event
    service, disk, _ = store
    record = register(service, disk)
    service.owners['vm'] = {record.object_id}
    promoted = Event()
    service.emit = lambda event: promoted.set() if event.get('tier_to') == 'shared_compressed' else None
    service._placement_interval = .01
    service._cost = lambda *_: 1.
    service.start(disk/'config.json', lock_path=disk/'store.lock')
    for revision in range(1, 101):
        service.update_next_use('vm', time.monotonic()+.5, time.monotonic()+5, revision=revision)
    assert promoted.wait(3)
    service.check()
    assert service._forecast_revisions['vm'] == 100


def test_placement_does_not_promote_then_evict_on_every_pass(store, monkeypatch):
    service, disk, _ = store
    monkeypatch.setattr(service, '_cost',
                        lambda stored, data: 30 if stored == data else 120)
    now = time.monotonic()
    records = []
    for index in range(3):
        record = register(service, disk, str(index), os.urandom(2*1024**2), next_use=now+60+index)
        service.owners[index] = {record.object_id}
        service.update_next_use(index, now+60+index, now+30, revision=1)
        records.append(record)
    service.rebalance()
    events = []; service.emit = events.append
    for _ in range(3):
        service.rebalance()
    assert not [event for event in events if event['event'] == 'snapshot_object_tier_changed']
    assert records[0].tier == records[1].tier == 'shared_compressed'
    assert records[2].tier == 'ssd'


def test_sparse_increment_cost_and_reservation_use_data_blocks(store):
    from clawbox.cube.managed_snapshot import increment_bytes
    service, disk, _ = store
    path = disk/'sparse'
    with path.open('wb') as stream:
        stream.truncate(128*1024**2)
        stream.seek(64*1024**2);stream.write(b'A'*4096)
    assert increment_bytes(path) == 65536
    service._cost = lambda stored, data: .01 if stored == data else .1
    record = service.register(path, next_use=time.monotonic()+.05)
    assert record.logical_bytes == 128*1024**2 and record.data_bytes == 65536
    assert record.tier == 'shared_compressed'
    assert service.used < service.workspace+128*1024


def test_storage_metrics_include_pinned_backing_and_disk_cache(store):
    service, disk, _ = store
    record = register(service, disk)
    assert service.transition(record, 'shared_compressed')
    with (service.registry/(record.object_id+'.lease')).open('r+b') as lease:
        fcntl.flock(lease, fcntl.LOCK_SH)
        usage = service.storage_usage()
        assert usage['pinned_shared_bytes'] == usage['shared_allocated_bytes'] > 0
    assert service.transition(record, 'ssd')
    Path(record.container).read_bytes()
    usage = service.storage_usage()
    assert usage['ssd_cached_bytes'] > 0
    assert usage['shared_allocated_bytes'] == usage['pinned_shared_bytes'] == 0


def test_far_deadline_uses_ssd_and_near_deadline_uses_shared_memory(store):
    service, disk, _ = store
    far = register(service, disk, 'far', os.urandom(1024**2),
                   next_use=time.monotonic()+60, home_node=-1)
    near = register(service, disk, 'near', os.urandom(1024**2),
                    next_use=time.monotonic(), home_node=-1)
    assert far.tier == 'ssd'
    assert near.tier.startswith('shared_')


def test_page_cache_observation_does_not_replace_explicit_promotion(store, monkeypatch):
    import clawbox.cube.managed_snapshot as module
    service, disk, _ = store
    record = register(service, disk, data=os.urandom(1024**2))
    service.owners['vm'] = {record.object_id}
    service.update_next_use('vm', time.monotonic()+.5, time.monotonic()+5, revision=1)
    monkeypatch.setattr(module, 'file_resident_bytes', lambda _: module.allocated(record.container))
    service.rebalance()
    assert record.tier == 'shared_compressed'


def test_pinned_object_blocks_ssd_transition_and_targeted_cache_release(store, monkeypatch):
    import clawbox.cube.managed_snapshot as module
    service, disk, _ = store
    record = register(service, disk, next_use=time.monotonic(), home_node=-1)
    calls = []
    monkeypatch.setattr(module, 'release_file_cache', lambda path: calls.append(Path(path)))
    with (service.registry/(record.object_id+'.lease')).open('r+b') as lease:
        fcntl.flock(lease, fcntl.LOCK_SH)
        assert not service.transition(record, 'ssd')
    assert calls == []


def test_prefetch_charges_full_reads_even_for_one_hot_page(store):
    from types import SimpleNamespace
    service, disk, _ = store
    record = register(service, disk, data=b'A'*(2*65536))
    snapshot = disk/'head'
    Path(str(snapshot)+'.lineage.json').write_text(json.dumps(dict(
        schema_version=1, logical_bytes=2*65536, layers=[dict(
            name='delta', external_path=record.source,
            ranges=[dict(gpa=0, offset=0, length=2*65536)])])))
    service.tracker = SimpleNamespace(
        profile=lambda _, key=None: {0:1, 65536:3, 69632:2},
        profile_source=lambda *_: 'vm_history', register_prefetch=lambda *a, **k: None,
        close=lambda:None)
    vm = SimpleNamespace(_replica_memory_path=str(snapshot), sandbox_id='vm')
    plans = []
    service.emit = plans.append
    service.prefetch(vm, 8192)
    assert json.loads(Path(str(snapshot)+'.managed-hot.json').read_text()) == []
    assert plans[-1]['planned_read_bytes'] == 0
    service.prefetch(vm, 65536)
    hints = json.loads(Path(str(snapshot)+'.managed-hot.json').read_text())
    assert hints == [[65536,65536]]
    assert plans[-1]['planned_read_bytes'] == 65536
    service.clear_prefetch(vm)
    assert not Path(str(snapshot)+'.managed-hot.json').exists()


def test_prefetch_includes_unencoded_private_increment_but_not_template(store):
    from types import SimpleNamespace
    service, disk, _ = store
    snapshot = disk/'raw-head'
    template = disk/'template.mem'
    template.write_bytes(b'T'*65536)
    layers = Path(str(snapshot)+'.layers'); layers.mkdir()
    private = layers/'000001.mem'; private.write_bytes(b'P'*65536)
    Path(str(snapshot)+'.lineage.json').write_text(json.dumps(dict(
        schema_version=2, logical_bytes=65536, layers=[
            dict(name='000000.mem', external_path=str(template),
                 ranges=[dict(gpa=0, offset=0, length=4096)]),
            dict(name='000001.mem',
                 ranges=[dict(gpa=4096, offset=4096, length=4096)]),
        ])))
    service.tracker = SimpleNamespace(
        profile=lambda _, key=None: {0: 2, 4096: 3},
        profile_source=lambda *_: 'vm_history', register_prefetch=lambda *a, **k: None,
        close=lambda: None)
    vm = SimpleNamespace(_replica_memory_path=str(snapshot), sandbox_id='raw-vm')
    service.prefetch(vm, 65536)
    assert json.loads(Path(str(snapshot)+'.managed-hot.json').read_text()) == [[4096, 4096]]
    service.async_uffd_prefetch = True
    service.prefetch(vm, 65536)
    assert json.loads(Path(str(snapshot)+'.managed-hot.json').read_text()) == [
        {'gpa': 4096, 'length': 4096, 'async': True}]


def test_prefetch_respects_split_blocks_and_checks_template_once(store, monkeypatch):
    from types import SimpleNamespace
    from clawbox.cube import managed_snapshot
    service, disk, _ = store
    snapshot = disk/'split'
    layers = Path(str(snapshot)+'.layers')
    layers.mkdir()
    template = disk/'base'
    for path in (template, layers/'older', layers/'newer'):
        path.write_bytes(bytes(65536))
    Path(str(snapshot)+'.lineage.json').write_text(json.dumps(dict(
        schema_version=2, logical_bytes=65536, layers=[
            dict(name='base', external_path=str(template), ranges=[dict(gpa=0, offset=0, length=65536)]),
            dict(name='older', ranges=[dict(gpa=8192, offset=8192, length=16384)]),
            dict(name='newer', ranges=[dict(gpa=12288, offset=0, length=4096)]),
        ])))
    checked = []
    monkeypatch.setattr(managed_snapshot, 'source_key', lambda p: checked.append(p) or 'base')
    service.tracker = SimpleNamespace(profile=lambda *_: {0: 1, 4096: 1, 8192: 4, 12288: 2},
        profile_source=lambda *_: 'vm_history', register_prefetch=lambda *a, **k: None,
        close=lambda: None)
    vm = SimpleNamespace(_replica_memory_path=str(snapshot), sandbox_id='vm')
    service.prefetch(vm, 65536)
    assert checked == [template]
    assert json.loads(Path(str(snapshot)+'.managed-hot.json').read_text()) == [[8192,4096],[16384,8192]]
    plans = []
    service.emit = plans.append
    service.prefetch(vm, 131072)
    # Reading in GPA order would cause three physical reads instead of two.
    assert json.loads(Path(str(snapshot)+'.managed-hot.json').read_text()) == [
        [8192, 4096], [16384, 8192], [12288, 4096]]
    assert plans[-1]['planned_read_bytes'] == 131072
    assert plans[-1]['planned_bytes'] == 16384


@pytest.mark.parametrize('runtime_only', [False, True])
def test_prefetch_learns_repeated_blocks_across_distinct_faults(store, runtime_only):
    from types import SimpleNamespace
    service, disk, _ = store
    service.restore_fault_history = not runtime_only
    service.runtime_history = runtime_only
    snap = disk/'history'
    layers = Path(str(snap)+'.layers')
    layers.mkdir()
    (layers/'private').write_bytes(bytes(131072))
    Path(str(snap)+'.lineage.json').write_text(json.dumps(dict(
        schema_version=2, logical_bytes=131072, layers=[dict(name='private',
        ranges=[dict(offset=0, gpa=4096, length=131072)])])))
    service.tracker = SimpleNamespace(profile=lambda *_: {}, profile_source=lambda *_: 'vm_history',
        register_prefetch=lambda *a, **k: None, close=lambda:None)
    vm = SimpleNamespace(role='runtime', template='t', sandbox_id='r', _replica_memory_path=str(snap))
    # Multiple faults during one restore must not count as independent reuse.
    # The second block starts at a GPA that is not block aligned.
    import struct
    for offsets in [(0,4096,8192,65536), (126976,)]:
        service.prefetch(vm, 65536)
        with (layers/'private.fault-window').open('r+b') as f:
            f.write(struct.pack('=Q'+'Q'*len(offsets),1,*(offset+1 for offset in offsets)))
        service.observe_restore_faults(vm)
    plans = []
    service.emit = plans.append
    service.prefetch(vm, 65536)
    assert json.loads(Path(str(snap)+'.managed-hot.json').read_text()) == [[69632,65536]]
    assert plans[-1]['recurring_fault_blocks'] == 1
    assert plans[-1]['planned_read_bytes'] == 65536
    service.clear_prefetch(vm)
    lineage = Path(str(snap)+'.lineage.json')
    document = json.loads(lineage.read_text())
    document['layers'][0]['ranges'][0]['gpa'] += 4096
    lineage.write_text(json.dumps(document))
    service.prefetch(vm, 65536)
    assert plans[-1]['recurring_fault_blocks'] == 0
    assert plans[-1]['restore_fault_pages'] == plans[-1]['planned_read_bytes'] == 0
    service.clear_prefetch(vm)


def test_restore_faults_use_authoritative_offsets_and_isolate_roles(store):
    import struct
    from types import SimpleNamespace
    service, disk, _ = store
    service.restore_fault_history = True
    snapshot = disk/'trace'
    layers = Path(str(snapshot)+'.layers')
    layers.mkdir()
    private = layers/'part'
    private.write_bytes(bytes(65536))
    Path(str(snapshot)+'.lineage.json').write_text(json.dumps(dict(
        schema_version=2, logical_bytes=65536, layers=[dict(name='part',
        ranges=[dict(offset=0, gpa=131072, length=8192)])])))
    service.tracker = SimpleNamespace(profile=lambda *_: {}, profile_source=lambda *_: 'vm_history',
        register_prefetch=lambda *a, **k: None, close=lambda:None)
    vm = SimpleNamespace(role='runtime', template='t', sandbox_id='r', _replica_memory_path=str(snapshot))
    trace = Path(str(private)+'.fault-window')
    for _ in range(2):
        service.prefetch(vm, 65536)
        with trace.open('r+b') as f:
            f.write(struct.pack('=QQ',1,4097))
        service.observe_restore_faults(vm)
        assert not trace.exists()
    hints = Path(str(snapshot)+'.managed-hot.json')
    service.prefetch(vm, 65536)
    assert json.loads(hints.read_text()) == [[131072,8192]]
    service.clear_prefetch(vm)
    vm.role = 'tool'
    service.prefetch(vm, 65536)
    assert json.loads(hints.read_text()) == []
    service.clear_prefetch(vm)


def test_packed_history_pins_current_container_and_releases_on_abort(store):
    from types import SimpleNamespace
    service, disk, _ = store
    service.restore_fault_history = True
    snapshot = disk/'restore'
    layers = Path(str(snapshot)+'.layers')
    layers.mkdir()
    record = register(service, layers, name='private')
    template = disk/'template'
    template.write_bytes(bytes(4096))
    ranges = [dict(offset=0, gpa=0, length=4096)]
    Path(str(snapshot)+'.lineage.json').write_text(json.dumps(dict(layers=[
        dict(external_path=str(template), ranges=ranges), dict(name='private', ranges=ranges)])))
    vm = SimpleNamespace(sandbox_id='r', role='runtime', template='t', _replica_memory_path=str(snapshot))
    events = []
    service.emit = events.append
    for tier in ('shared_compressed', 'ssd'):
        service.prefetch(vm, 0)
        trace = Path(record.container+'.fault-window')
        assert trace.is_file() and not Path(str(template)+'.fault-window').exists()
        assert not service.transition(record, tier)
        if tier == 'shared_compressed':
            handle = service.native.lib.cb_store_open(os.fsencode(record.container))
            assert handle
            service.native.lib.cb_store_close(handle)
            service.observe_restore_faults(vm)
            assert events[-1]['packed_layers'] == events[-1]['attached_layers'] == 1
        service.clear_prefetch(vm)
        assert not trace.exists()
        assert service.transition(record, tier)


def test_prefetch_expands_one_hot_page_within_the_same_storage_block(store):
    from types import SimpleNamespace
    service, disk, _ = store
    record = register(service, disk, data=b'A'*65536)
    snapshot = disk/'expanded-head'
    Path(str(snapshot)+'.lineage.json').write_text(json.dumps(dict(
        schema_version=1, logical_bytes=65536, layers=[dict(
            name='delta', external_path=record.source,
            ranges=[dict(gpa=0, offset=0, length=65536)])])))
    plans = []
    service.emit = plans.append
    service.tracker = SimpleNamespace(
        profile=lambda _, key=None: {4096: 2},
        profile_source=lambda *_: 'tool_key', register_prefetch=lambda *a, **k: None,
        close=lambda: None)
    vm = SimpleNamespace(_replica_memory_path=str(snapshot), sandbox_id='expanded-vm')
    service.prefetch(vm, 65536, 'exec:pytest')
    assert json.loads(Path(str(snapshot)+'.managed-hot.json').read_text()) == [[0, 65536]]
    assert plans[-1]['planned_pages'] == 16
    assert plans[-1]['spatial_prefetch_pages'] == 15
    assert plans[-1]['fully_selected_storage_blocks'] == 1


def test_observed_shared_growth_reclaims_managed_objects(store):
    service, disk, _ = store
    record = register(service, disk, data=os.urandom(1024**2))
    assert service.transition(record, 'shared_compressed')
    # No owner forecast protects this unused object. Physical live growth can
    # exceed the ledger between observations; reclaim must handle headroom < 0.
    excess = service.pool.observe_shared_live(service.capacity-service.workspace)
    assert excess > 0
    service.pool.spill_observed_excess()
    assert record.tier == 'ssd'
    assert service.pool.accounted_bytes <= service.capacity


@pytest.mark.parametrize('enabled, budget, expected', [(True, 64, 1), (True, 0, 0), (False, 64, 0)])
def test_peer_raw_store_needs_no_global_disk(monkeypatch, enabled, budget, expected):
    from clawbox.cube.managed_snapshot import SnapshotStore
    from clawbox.experiments.spec import ManagedSnapshotSpec
    from types import SimpleNamespace
    # Exercise native storage without privileged page-idle sampling.
    attached = []
    monkeypatch.setattr(SnapshotStore, 'attach_tracker', lambda *args: attached.append(args))
    with tempfile.TemporaryDirectory(dir=os.environ['CLAWBOX_STORE_TEST_SSD']) as disk, \
            tempfile.TemporaryDirectory(dir=RAM_ROOT) as ram:
        roots = {str(i): Path(disk) / str(i) for i in range(2)}
        for path in roots.values():
            path.mkdir()
        resources = SimpleNamespace(
            snapshot_scheduling_storage=SimpleNamespace(topology='peer-local-ssd', local_roots=roots),
            managed_snapshot=ManagedSnapshotSpec(library=os.environ['CLAWBOX_STORE_LIB'],
                                                 private_storage='raw', hot_prefetch_mib=budget, local_compressed_mib=0),
            compute_nodes=[SimpleNamespace(numa_node=i) for i in range(2)],
            warm_snapshot_root=ram, cold_snapshot_root=None, warm_numa_node=2,
            warm_memory_capacity_mib=8, cubelet_storage_root=disk)
        service = SnapshotStore.for_experiment(resources, disk, 'peer', pool=None, emit=lambda _: None,
                                               snapshots_enabled=enabled)
        try:
            assert len(attached) == expected
            assert service.cold is None
            assert not service.register_lineage_async('unused', owner='vm', owned_bytes=65536,
                                                      next_use=time.monotonic()+600)
        finally:
            service.close()
        assert all((root/'cold').is_dir() for root in roots.values())

def test_peer_export_fences_active_encoder_and_pins_each_node(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from clawbox.cube.managed_snapshot import SnapshotStore
    from clawbox.cube.peer_packs import pin_peer_packs
    from clawbox.experiments.spec import ManagedSnapshotSpec
    with tempfile.TemporaryDirectory(dir=os.environ['CLAWBOX_STORE_TEST_SSD']) as disk, \
            tempfile.TemporaryDirectory(dir=RAM_ROOT) as ram:
        roots = {str(i): Path(disk)/str(i) for i in range(2)}
        for path in roots.values():
            path.mkdir()
        nodes = [SimpleNamespace(node_id=str(i), numa_node=i) for i in range(2)]
        resources = SimpleNamespace(
            snapshot_scheduling_storage=SimpleNamespace(topology='peer-local-ssd', local_roots=roots),
            managed_snapshot=ManagedSnapshotSpec(library=os.environ['CLAWBOX_STORE_LIB'],
                private_storage='predictive', hot_prefetch_mib=0, local_compressed_mib=0),
            compute_nodes=(), warm_snapshot_root=ram, cold_snapshot_root=None,
            warm_numa_node=2, warm_memory_capacity_mib=8)
        store = SnapshotStore.for_experiment(resources, disk, 'peer', pool=None, emit=lambda _: None,
                                             peer_nodes=nodes)
        owner = ('test', 'tool')
        vm = SimpleNamespace(_lock=threading.RLock(), managed_snapshot_store=store,
            ownership=SimpleNamespace(session_id='test'), role='tool')
        started, proceed, waiting = threading.Event(), threading.Event(), threading.Event()
        pack, wait = store.native.pack, store.wait_lineage
        def block(*args, **kwargs):
            started.set()
            assert proceed.wait(10)
            return pack(*args, **kwargs)
        def observe(*args, **kwargs):
            waiting.set()
            return wait(*args, **kwargs)
        def export():
            with pin_peer_packs(vm) as pinned:
                record, = pinned.records.values()
                assert not store.transition(record, 'shared_compressed')
                return record
        monkeypatch.setattr(store.native, 'pack', block)
        monkeypatch.setattr(store, 'wait_lineage', observe)
        try:
            snap = roots['1']/'cold'/'vm'
            layers = Path(str(snap)+'.layers')
            layers.mkdir()
            (layers/'delta').write_bytes(b'Z'*65536)
            Path(str(snap)+'.lineage.json').write_text(json.dumps(dict(layers=[dict(name='delta')])))
            assert store.register_lineage_async(snap, owner=owner, owned_bytes=65536,
                                                home_node=1, next_use=time.monotonic()+800)
            assert started.wait(5)
            with ThreadPoolExecutor(1) as pool:
                job = pool.submit(export)
                assert waiting.wait(5) and not job.done()
                proceed.set()
                record = job.result(timeout=5)
            assert Path(record.container).is_relative_to(roots['1'])
            assert not list(store.peer_cold_roots[0].iterdir())
            assert not hasattr(vm, '_peer_packs')
            assert store.transition(record, 'shared_compressed')
        finally:
            proceed.set()
            store.close()


@pytest.mark.parametrize("record_faults", [False, True])
def test_demand_only_clears_stale_hints_without_tool_tracker(store, record_faults, monkeypatch):
    from types import SimpleNamespace
    service, disk, _ = store
    path = disk / "layer"
    vm = SimpleNamespace(_replica_memory_path=str(path))
    hints = disk / "layer.managed-hot.json"
    hints.write_text("[[0,4096]]")
    (disk / "layer.lineage.json").write_text('{"layers": []}')
    service.restore_fault_history = record_faults
    armed = []
    monkeypatch.setattr(service, "_arm_fault_windows", lambda *args: armed.append(args))
    service.prefetch(vm, 0)
    assert not hints.exists()
    assert armed == ([(vm, path, [])] if record_faults else [])


def _profile_vm(service, disk):
    from clawbox.cube.lifecycle import CubeSandboxLifecycle
    vm = CubeSandboxLifecycle(None, template='t', node_name='n', ownership=None, role='runtime',
                              managed_snapshot_store=service, snapshot_hot_prefetch_bytes=0)
    vm.sandbox_id = 'epoch'
    vm._generation = 3
    vm._replica_memory_path = str(disk/'vm')
    service.private_storage = 'raw'
    service.restore_fault_history = True
    layers = disk/'vm.layers'
    layers.mkdir()
    (layers/'part').write_bytes(bytes(65536))
    (disk/'vm.lineage.json').write_text(json.dumps(dict(schema_version=2, logical_bytes=65536,
        layers=[dict(name='part', ranges=[dict(offset=0, gpa=0, length=65536)])])))
    return vm


def test_profile_incremental_and_independent_of_process_io(store):
    import mmap
    import struct
    from unittest.mock import Mock
    service, disk, _ = store
    vm = _profile_vm(service, disk)
    events = []
    service.emit = events.append
    service.prefetch(vm, 0)
    trace = disk/'vm.layers/part.fault-window'
    extra = Path(str(trace)+'.v1')
    with trace.open('r+b') as stream, extra.open('r+b') as more, \
            mmap.mmap(stream.fileno(), 0) as legacy, mmap.mmap(more.fileno(), 0) as profile:
        def advance(count):
            struct.pack_into('=Q', legacy, 0, 1)
            struct.pack_into('=6Q', legacy, 8192, count, 100*count, count*4096, 1, 10, 65536)
            struct.pack_into('=13Q', profile, 0, 1, count//2, count-count//2, 1, 8*count,
                             count*5, count*8192, 0, 1, 1, 1, 2, 4096)
        advance(1)
        service.observe_restore_faults(vm)
        service.clear_prefetch(vm)
        assert not trace.exists() and not extra.exists()
        assert events[-1]['uffd_stage'] == 'verified'
        assert events[-1]['uffd_prefetch_copy_bytes_delta'] == 4096
        assert events[-1]['uffd_physical_read_bytes_delta'] == 4096
        vm._restore_fault_sampler = Mock()
        vm._restore_fault_sampler.checkpoint_fault_counters.return_value = dict(host_vm_disk_read_bytes_delta=42)
        vm.begin_runtime_window()
        advance(3)
        relay = vm.runtime_window_delta('sandbox_restored')
        assert relay['uffd_stage'] == 'relay' and relay['uffd_demand_copy_bytes_delta'] == 16384
        assert relay['host_vm_disk_read_bytes_delta'] == 42 and relay['uffd_physical_read_bytes_delta'] == 8192
        assert relay['uffd_cache_hit_rate'] == .5 and not relay['uffd_unique_blocks_delta']
        advance(6)
        tool = vm.runtime_window_delta('model_relay_reconnected')
        assert tool['uffd_stage'] == 'tool_q' and tool['uffd_demand_faults_delta'] == 3
        assert tool['uffd_prefetch_copy_bytes_delta'] == 0
        advance(7)
        vm._invalidate_sampling()
        assert events[-1]['uffd_stage'] == 'steady' and events[-1]['uffd_demand_faults_delta'] == 1
        assert not service._fault_epochs and not service._boot_history


@pytest.mark.parametrize('budget', [0, 64 << 20])
def test_offline_plan_identity_budget_and_fallback(store, monkeypatch, budget):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from clawbox.cube import managed_snapshot as module
    service, disk, _ = store
    vm = _profile_vm(service, disk)
    events = []
    service.emit = events.append
    service.tracker = SimpleNamespace(profile=Mock(return_value={0: 1}), profile_source=lambda *_: 'vm_history',
                                      register_prefetch=Mock(), close=lambda: None)
    assert service.prepare_prefetch(vm, vm._replica_memory_path, budget).result(timeout=5)
    assert service.tracker.profile.call_count == bool(budget)
    load = 'planning_document' if budget else 'fault_layers'
    reader = Mock(wraps=getattr(module, load))
    monkeypatch.setattr(module, load, reader)
    service.prefetch(vm, budget)
    reader.assert_not_called()
    assert service.tracker.profile.call_count == bool(budget)
    hints = disk/'vm.managed-hot.json'
    if budget:
        assert json.loads(hints.read_text()) == [[0, 65536]] and events[-1]['plan_cache_hit']
    else:
        assert not hints.exists()
    service.clear_prefetch(vm)
    vm._generation += 1
    service.prefetch(vm, budget)
    service.clear_prefetch(vm)
    assert reader.call_count == 1
    vm._generation -= 1
    sidecar = disk/'vm.lineage.json'
    replacement = disk/'other'
    replacement.write_text(sidecar.read_text().replace('"gpa": 0', '"gpa": 65536'))
    replacement.replace(sidecar)
    service.prefetch(vm, budget)
    assert reader.call_count == 2
    if budget:
        assert not events[-1]['plan_cache_hit'] and json.loads(hints.read_text()) == []
    service.clear_prefetch(vm)


def test_managed_key_treats_tmpfs_eopnotsupp_as_unmanaged(tmp_path, monkeypatch):
    import errno
    from clawbox.cube.managed_snapshot import managed_key, source_key
    sample = tmp_path / 'warm-layer.mem'
    sample.write_bytes(b'x' * 4096)
    def raise_eopnotsupp(path, attr):
        raise OSError(errno.EOPNOTSUPP, 'Operation not supported', str(path))
    monkeypatch.setattr(os, 'getxattr', raise_eopnotsupp)
    assert managed_key(sample) is None
    assert '-' in source_key(sample)
