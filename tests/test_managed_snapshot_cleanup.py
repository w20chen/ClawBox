import json
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='native store leases require Linux')


@pytest.fixture
def owned_store(tmp_path):
    name = 'clawbox-pages-'+'a'*32
    artifact = tmp_path/'artifact'; root = artifact/'snapshot-store'/'arm'/name
    (root/'objects').mkdir(parents=True)
    shared = tmp_path/'warm'/name; shared.mkdir(parents=True)
    cold = tmp_path/'cold'/name; cold.mkdir(parents=True)
    local = tmp_path/'local'/(name+'-node0'); local.mkdir(parents=True)
    socket = tmp_path/'socket'; socket.touch()
    manifest = root/'store.json'
    manifest.write_text(json.dumps(dict(owner=dict(pid=2**30, create_time=0),
        socket=str(socket), directories=list(map(str, (shared, cold, local))))))
    config = tmp_path/'config.json'
    config.write_text(json.dumps(dict(registry=str(root/'objects'), socket=str(socket))))
    return artifact, manifest, (shared, cold, local), socket, config, tmp_path/'guard'


def test_stopped_worker_cleanup_removes_only_owned_replicas_and_is_repeatable(owned_store):
    from clawbox.experiments.managed_snapshot_cleanup import cleanup_managed_stores
    artifact, manifest, targets, socket, config, guard = owned_store
    original = targets[1].parent/'template-blocks-v1'/'original.pack'
    original.parent.mkdir(); original.write_bytes(b'preserve')
    other = targets[0].parent/('clawbox-pages-'+'b'*32); other.mkdir()
    removed = cleanup_managed_stores(artifact, config_path=config, guard_path=guard)
    assert set(removed) == set(map(str, targets))
    assert all(not p.exists() for p in targets)
    assert not config.exists() and not socket.exists()
    assert original.read_bytes()==b'preserve' and other.exists() and manifest.exists()
    assert cleanup_managed_stores(artifact, config_path=config, guard_path=guard)==[]


def test_cleanup_rejects_a_live_worker_before_deleting_anything(owned_store):
    import psutil
    from clawbox.experiments.managed_snapshot_cleanup import cleanup_managed_stores
    artifact, manifest, targets, socket, config, guard = owned_store
    state=json.loads(manifest.read_text())
    state['owner']=dict(pid=os.getpid(),create_time=psutil.Process().create_time())
    manifest.write_text(json.dumps(state))
    with pytest.raises(RuntimeError, match='still alive'):
        cleanup_managed_stores(artifact, config_path=config, guard_path=guard)
    assert all(p.exists() for p in targets) and config.exists()


def test_cleanup_rejects_a_live_mapping_before_deleting_anything(owned_store):
    import fcntl
    from clawbox.experiments.managed_snapshot_cleanup import cleanup_managed_stores
    artifact, manifest, targets, socket, config, guard = owned_store
    with (targets[2]/'object.pages.lease').open('w') as lease:
        fcntl.flock(lease,fcntl.LOCK_SH)
        with pytest.raises(BlockingIOError):
            cleanup_managed_stores(artifact, config_path=config, guard_path=guard)
        assert all(p.exists() for p in targets) and config.exists()


def test_cleanup_preserves_another_services_configuration(owned_store):
    from clawbox.experiments.managed_snapshot_cleanup import cleanup_managed_stores
    artifact, manifest, targets, socket, config, guard = owned_store
    data=json.loads(config.read_text());data['registry']=str(artifact.parent/'another/objects')
    config.write_text(json.dumps(data));before=config.read_bytes()
    cleanup_managed_stores(artifact, config_path=config, guard_path=guard)
    assert config.read_bytes()==before and socket.exists()
