from contextlib import nullcontext
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from clawbox.experiments import base_cache as cache
from clawbox.experiments.spec import ResourcesSpec


@pytest.mark.skipif(os.name != 'posix', reason='Linux flock and registry permissions')
def test_maintenance_uses_private_cgroup_registry_parent(tmp_path, monkeypatch):
    import stat
    registry = tmp_path / 'run' / 'clawbox' / 'base-cache.json'
    monkeypatch.setattr(cache, 'REGISTRY', registry)
    monkeypatch.setattr(cache.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(cache, '_assert_idle', lambda: None)
    with cache._maintenance():
        assert stat.S_IMODE(registry.parent.stat().st_mode) == 0o700
    with cache.experiment_lease(), pytest.raises(RuntimeError, match='cache lease'):
        with cache._maintenance():
            pass


@pytest.fixture
def prepared_env(tmp_path, monkeypatch):
    source = tmp_path / "ssd.mem"
    source.write_bytes(b"base" * 8192 + b"\0" * (2 * cache.MIB))
    warm = tmp_path / "warm"
    warm.mkdir()
    binary = tmp_path / "vmm"
    binary.write_bytes(b'vmm')
    plan = cache.BaseCachePlan(warm_root=warm.as_posix(), numa_node=2,
                               capacity_mib=4, vmm_binary=binary.as_posix(),
                               templates={"template-a": source.as_posix()}) if os.name == "posix" else None
    if plan is None:
        # Production config accepts Linux absolute paths. Unit tests still run on Windows.
        plan = cache.BaseCachePlan.model_construct(warm_root=str(warm), numa_node=2,
                      capacity_mib=4, vmm_binary=str(binary), templates={"template-a": str(source)})
    registry = tmp_path / "registry.json"
    monkeypatch.setattr(cache, "REGISTRY", registry)
    monkeypatch.setattr(cache, "_mount", lambda _: {})
    monkeypatch.setattr(cache, "_maintenance", nullcontext)
    monkeypatch.setattr(cache.BaseCachePlan, "model_validate", lambda raw: cache.BaseCachePlan.model_construct(**raw))
    if os.name != "posix":
        monkeypatch.setattr(cache, "allocated", lambda path: path.stat().st_size)
    return source, plan, registry


def test_retired_cache_rejects_runs_and_cleanup_preserves_source(prepared_env):
    source, plan, registry = prepared_env
    folder = Path(plan.warm_root) / '.clawbox-base-cache' / 'prepared-old'
    folder.mkdir(parents=True)
    target = folder / '000000.mem'
    target.write_bytes(source.read_bytes())
    target.chmod(0o444)
    receipt = dict(schema_version=1, plan=plan.model_dump(mode='json'),
        vmm_identity=cache.identity(Path(plan.vmm_binary)), allocated_bytes=cache.allocated(target),
        entries=[dict(source=str(source), cache=str(target), sha256=cache.digest(source),
                      source_identity=cache.identity(source), cache_identity=cache.identity(target))])
    registry.write_text(json.dumps(receipt))
    assert cache.status(full=True)['enabled']
    with pytest.raises(RuntimeError, match='base-cache cleanup'):
        cache.check_experiment(SimpleNamespace(base_template_cache='disabled'))
    assert cache.cleanup()['cache_files'] == [str(target)]
    assert source.exists() and target.exists()
    if os.name == 'nt':
        target.chmod(0o600)
    cache.cleanup(apply=True)
    assert source.exists() and not target.exists() and not registry.exists()


def test_experiment_rejects_retired_required_cache():
    with pytest.raises(ValueError, match='base_template_cache'):
        ResourcesSpec(target_node='node', pool_memory_budget_mib=4096,
                      emergency_free_memory_mib=512, base_template_cache='required')


def test_interrupted_preparation_cleanup_is_narrow_and_preserves_source(prepared_env):
    source, plan, registry = prepared_env
    attempt = Path(plan.warm_root) / '.clawbox-base-cache' / 'prepared-interrupted'
    attempt.mkdir(parents=True)
    (attempt / 'preparation.json').write_text(json.dumps({
        'kind': 'clawbox.base-cache.preparation', 'plan': plan.model_dump(mode='json')}))
    (attempt / '000000.mem').write_bytes(b'partial')
    assert cache.cleanup(plan=plan)['preparations'] == [str(attempt)]
    assert not registry.exists()
    cache.cleanup(plan=plan, apply=True)
    assert not attempt.exists() and source.exists()


def test_cleanup_refuses_unexpected_files_in_preparation(prepared_env):
    _, plan, _ = prepared_env
    attempt = Path(plan.warm_root) / '.clawbox-base-cache' / 'prepared-other'
    attempt.mkdir(parents=True)
    (attempt / 'preparation.json').write_text(json.dumps({
        'kind': 'clawbox.base-cache.preparation', 'plan': plan.model_dump(mode='json')}))
    important = attempt / 'keep.txt'
    important.write_text('unrelated')
    with pytest.raises(RuntimeError, match='unexpected file'):
        cache.cleanup(plan=plan, apply=True)
    assert important.read_text() == 'unrelated'


@pytest.mark.skipif(os.name != 'posix', reason='Linux process descriptor corroboration')
def test_local_ssd_base_observation_requires_actual_open_rootfs(tmp_path):
    catalog = tmp_path/'snapshots/template-a/metadata/catalog.json'
    catalog.parent.mkdir(parents=True)
    catalog.write_text(json.dumps({'snapshot_id': 'template-a'}))
    disk = tmp_path/'objects/volumes/live/rootfs'
    disk.parent.mkdir(parents=True)
    disk.write_bytes(b'rootfs')
    fd = os.open(disk, os.O_RDONLY)
    try:
        result = cache.observe_local_ssd_backing(str(tmp_path), 'template-a', [os.getpid()])
        assert result['local_ssd_template_hit']
        assert result['open_rootfs_descriptors'][0]['ino'] == disk.stat().st_ino
    finally:
        os.close(fd)
    assert not cache.observe_local_ssd_backing(str(tmp_path), 'template-a', [])['local_ssd_template_hit']
