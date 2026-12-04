"""Idle snapshot placement, publication, leases and unified borrowing budget."""
import ctypes as C
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time
import pytest
pytestmark=pytest.mark.skipif(os.name!='posix' or not os.environ.get('CLAWBOX_STORE_LIB'),
                             reason='requires isolated Linux native library')
@pytest.fixture
def store():
    from clawbox.cube.managed_snapshot import SnapshotStore
    from clawbox.experiments.snapshot_pool import WarmSnapshotPool
    with tempfile.TemporaryDirectory(dir=os.environ['CLAWBOX_STORE_TEST_SSD']) as disk, tempfile.TemporaryDirectory(dir='/dev/shm') as ram:
        disk,ram=Path(disk),Path(ram)
        pool=WarmSnapshotPool(8*1024**2,borrow_capacity_bytes=8*1024**2)
        store=SnapshotStore(library=os.environ['CLAWBOX_STORE_LIB'],root=disk/'service',
            shared_root=ram/'shared',cold_root=disk/'cold',shared_node=-1,
            capacity_bytes=8*1024**2,pool=pool,local_roots={-1:ram/'local'},local_capacity_bytes=1024**2)
        yield store,disk,ram
        if store.shared.exists():store.close()

def register(store,disk,name='input',data=b'A'*65536,**kwargs):
    path=disk/name;path.write_bytes(data)
    return store.register(path,**kwargs)

def test_transitions_pin_sources_and_collection(store):
    service,disk,_=store
    record=register(service,disk,next_use=time.monotonic()+60,home_node=-1)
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
    record=register(service,disk,data=os.urandom(2*1024**2),next_use=time.monotonic()+60)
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

def test_start_has_no_socket_and_does_not_overwrite_another_config(store):
    service,disk,_=store;config=disk/'config.json';config.write_text('previous')
    with pytest.raises(RuntimeError,match='already exists'):service.start(config)
    assert config.read_text()=='previous'
    config.unlink();service.start(config)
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
