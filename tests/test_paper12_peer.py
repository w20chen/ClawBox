"""Compile the paper baseline with offline evidence, without a live VM host."""
import hashlib
import json
from pathlib import Path

import pytest

from clawbox.experiments import snapshot_host
from clawbox.experiments.configuration import (
    BaselineConfig, WorkloadConfig, compile_configuration, freeze_experiment, read_document,
)
from clawbox.experiments.spec import ExperimentSpec, ServingSimLaunchSpec

ROOT = Path(__file__).parents[1] / 'configs/experiments/full1280/paper12'


@pytest.fixture
def paper(tmp_path, monkeypatch):
    baseline = read_document(ROOT / 'baseline.yaml')
    raw = read_document(ROOT / 'workload.yaml')
    raw['tasks']['cases'] = [dict(case_id=x, source='swe_rebench', source_reference=x) for x in ('a', 'b')]
    path = tmp_path / 'host.yaml'
    snapshot_host.init(path)
    plan = snapshot_host.load(path).model_dump()
    plan['shared_dram']['capacity_mib'] = 102400
    plan['receipt'] = baseline['peer_storage']['host_receipt']
    storage = snapshot_host.storage_configuration(snapshot_host.SnapshotStorageHostSpec.model_validate(plan))
    receipt = dict(status='applied', schema_version=2, host_configuration=plan, storage=storage)
    data = json.dumps(receipt).encode()
    calibration = dict(measured=True, host_receipt_sha256=hashlib.sha256(data).hexdigest(),
                       provenance='unit-test-only', costs=dict(effective_transfer_mib_per_second=100,
                       import_seconds=.1, native_restore_seconds=.2, resource_wait_seconds=1))
    paths = dict(baseline['peer_storage'])
    read_bytes, read_text = Path.read_bytes, Path.read_text

    def read_receipt(file):
        if file == Path(paths['host_receipt']):
            return json.dumps(receipt).encode()
        return read_bytes(file)

    def read_calibration(file, *args, **kw):
        if file == Path(paths['restore_calibration']):
            return json.dumps(calibration)
        return read_text(file, *args, **kw)

    monkeypatch.setattr(Path, 'read_bytes', read_receipt)
    monkeypatch.setattr(Path, 'read_text', read_calibration)
    return baseline, WorkloadConfig.model_validate(raw), receipt, calibration


def test_paper12_freezes_cpu_kv_pause_and_lending_with_standard_capacity(paper):
    baseline, workload, *_ = paper
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    frozen = ExperimentSpec.model_validate(freeze_experiment(spec)['specification'])
    configuration = frozen.inference.configuration['serving_sim_launch']
    launch = ServingSimLaunchSpec.model_validate(configuration)
    assert (launch.topology, launch.cluster_count) == ('6A', 2)
    assert (launch.scheduling_policy, launch.collaboration_policy) == ('thunderagent', 'cpu-kv')
    assert launch.return_cache is None
    assert launch.cpu_kv.model_dump() == dict(
        horizon_s=2., ready_grace_s=1., scan_blocks=256, reorder_kv=False,
        rank_native_pauses=True, lend_native_reservations=True, pause_horizon_s=5.,
    )
    signals = frozen.execution.clawtune_signals
    assert signals.gpu_scheduler_bridge and signals.gpu_response_forecasts
    assert signals.gpu_scheduler_information == 'all'
    eta = signals.exec_eta_policy(configuration)
    assert eta.conditional and eta.p90 and eta.silent and eta.horizon == 5.


def test_paper12_peer_defaults_freeze_without_external_inputs(paper):
    baseline, workload, receipt, calibration = paper
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    assert spec.execution.resume_policy == 'cost-aware'
    assert spec.execution.tool_call_cpu_policy == 'c0'
    assert spec.policies[0].runtime_checkpoint == 'amortized'
    assert spec.policies[0].gpu_prewarm == 'eta'
    assert spec.resources.managed_snapshot.private_storage == 'tool_warm'
    assert spec.resources.cold_snapshot_root is None
    assert [node.low_watermark_mib for node in spec.resources.compute_nodes] == [448*1024]*2
    storage = spec.resources.snapshot_scheduling_storage
    assert storage.local_roots == receipt['storage']['local_roots']
    assert storage.restore_costs.provenance == calibration['provenance']
    frozen = freeze_experiment(spec)
    receipt.clear()
    calibration.clear()
    assert ExperimentSpec.model_validate(frozen['specification']).resources.snapshot_scheduling_storage == storage


@pytest.mark.parametrize('problem,match', [
    ('cleaned', 'applied'), ('unmeasured', 'measured'), ('stale', 'measured'),
    ('missing', 'restore_calibration'), ('inline', 'conflicts'), ('warm', 'WARM'),
    ('node', 'NUMA'), ('root', 'differs'), ('transfer', 'effective_transfer'),
])
def test_paper12_never_falls_back_to_single_disk(paper, problem, match):
    baseline, workload, receipt, calibration = paper
    if problem == 'cleaned':
        receipt['status'] = 'cleaned'
    elif problem == 'unmeasured':
        calibration['measured'] = False
    elif problem == 'stale':
        calibration['host_receipt_sha256'] = 'a' * 64
    elif problem == 'missing':
        baseline['peer_storage'].pop('restore_calibration')
    elif problem == 'inline':
        baseline['environment']['resources']['cold_snapshot_root'] = '/global'
    elif problem == 'warm':
        receipt['host_configuration']['shared_dram']['numa_node'] = 4
    elif problem == 'node':
        receipt['host_configuration']['nodes']['node0']['numa_node'] = 5
    elif problem == 'root':
        receipt['storage']['local_roots']['node1'] = '/other'
    elif problem == 'transfer':
        calibration['costs']['effective_transfer_mib_per_second'] = 0
    with pytest.raises(ValueError, match=match):
        compile_configuration(BaselineConfig.model_validate(baseline), workload)


def test_home_calibration_still_uses_two_disks(paper):
    baseline, workload, *_ = paper
    baseline['mechanisms']['placement']['resume_policy'] = 'home'
    baseline['peer_storage'].pop('restore_calibration')
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    assert spec.resources.snapshot_scheduling_storage.restore_costs is None
    assert spec.resources.snapshot_scheduling_storage.topology == 'peer-local-ssd'


@pytest.mark.parametrize('policy', ['home', 'load-aware', 'cost-aware'])
@pytest.mark.parametrize('mode', ['raw', 'tool_warm', 'predictive'])
def test_peer_storage_matrix(paper, policy, mode):
    baseline, workload, *_ = paper
    baseline['mechanisms']['placement']['resume_policy'] = policy
    settings = baseline['environment']['resources']['managed_snapshot']
    settings.update(private_storage=mode, restore_fault_history=mode != 'predictive')
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    assert spec.resources.managed_snapshot.private_storage == mode
    assert spec.execution.resume_policy == policy


def test_peer_reactive_restore_needs_raw(paper):
    baseline, workload, *_ = paper
    baseline['mechanisms']['restore']['prewarm'] = 'off'
    with pytest.raises(ValueError, match='tool_warm requires'):
        compile_configuration(BaselineConfig.model_validate(baseline), workload)
    baseline['environment']['resources']['managed_snapshot']['private_storage'] = 'raw'
    assert compile_configuration(BaselineConfig.model_validate(baseline), workload).policies[0].gpu_prewarm == 'off'


def test_directional_costs_freeze_and_require_both_directions(paper):
    baseline, workload, _, calibration = paper
    rates = {'node0->node1': 123, 'node1->node0': 98}
    calibration['costs']['transfer_mib_per_second_by_direction'] = rates
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    frozen = ExperimentSpec.model_validate(freeze_experiment(spec)['specification'])
    assert frozen.resources.snapshot_scheduling_storage.restore_costs.transfer_mib_per_second_by_direction == rates
    rates.pop('node1->node0')
    with pytest.raises(ValueError, match='both peer directions'):
        compile_configuration(BaselineConfig.model_validate(baseline), workload)
    rates['node1->node0'] = 0
    with pytest.raises(ValueError, match='transfer_mib_per_second_by_direction'):
        compile_configuration(BaselineConfig.model_validate(baseline), workload)


@pytest.mark.parametrize('problem', ['none', 'stale', 'missing', 'wrong_node', 'unmeasured'])
def test_inline_uses_same_evidence_checks(paper, problem):
    baseline, workload, _, calibration = paper
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    storage = spec.resources.snapshot_scheduling_storage.model_dump(mode='json')
    baseline.pop('peer_storage')
    baseline['environment']['resources']['snapshot_scheduling_storage'] = storage
    costs = storage['restore_costs']
    if problem == 'none':
        resolved = compile_configuration(BaselineConfig.model_validate(baseline), workload)
        assert resolved.resources.snapshot_scheduling_storage == spec.resources.snapshot_scheduling_storage
        return
    if problem == 'missing':
        del costs['host_receipt_sha256']
    elif problem == 'stale':
        costs['host_receipt_sha256'] = 'f' * 64
    elif problem == 'wrong_node':
        storage['local_roots']['node0'] = '/wrong'
    else:
        costs['measured'] = False
    with pytest.raises(ValueError, match='receipt|measured'):
        compile_configuration(BaselineConfig.model_validate(baseline), workload)


def test_raw_peer_receipt_does_not_qualify_warm(paper):
    from clawbox.experiments.qualification import _probe_mismatches
    baseline, workload, *_ = paper
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    proof = {'peer_bidirectional_restore_verified': True, 'direct_cold_checkpoint_verified': True}
    evidence = {'snapshot_roundtrip_test': proof}
    assert 'peer_tool_warm_verified' in _probe_mismatches(spec, evidence)
    proof['peer_tool_warm_verified'] = True
    assert 'peer_tool_warm_verified' not in _probe_mismatches(spec, evidence)
    baseline['environment']['resources']['managed_snapshot'].update(
        private_storage='predictive', restore_fault_history=False)
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    assert 'peer_predictive_verified' in _probe_mismatches(spec, evidence)
    proof['peer_predictive_verified'] = True
    assert 'peer_predictive_verified' not in _probe_mismatches(spec, evidence)


def test_peer_gpu_comparison_uses_common_raw_control(paper):
    import runpy
    methods = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/prepare_gpu_method_comparison.py'))
    baseline, workload, *_ = paper
    baseline['environment']['resources']['managed_snapshot']['tool_return_history'] = True
    for name in methods['METHODS']:
        row = methods['method_baseline'](baseline, name)
        spec = compile_configuration(BaselineConfig.model_validate(row), workload)
        assert spec.resources.managed_snapshot.private_storage == 'raw'
        assert not spec.resources.managed_snapshot.tool_return_history
    assert baseline['environment']['resources']['managed_snapshot']['private_storage'] == 'tool_warm'


def test_joint_kv_and_tool_warm_together(paper):
    baseline, workload, *_ = paper
    launch = baseline['inference']['configuration']['serving_sim_launch']
    launch.pop('cpu_kv', None)
    launch['collaboration_policy'] = 'joint-kv'
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    frozen = ExperimentSpec.model_validate(freeze_experiment(spec)['specification'])
    assert frozen.inference.configuration['serving_sim_launch']['collaboration_policy'] == 'joint-kv'
    assert frozen.resources.managed_snapshot.private_storage == 'tool_warm'
    assert frozen.execution.tool_call_cpu_policy == 'c0'
    assert frozen.policies[0].snapshot_next_use_residency


def test_peer_host_rejects_old_sdk_or_mismatched_domains(paper, monkeypatch):
    from types import SimpleNamespace
    from clawbox.cube import peer_replica
    from clawbox.experiments.qualification import _require_peer_runtime
    baseline, workload, *_ = paper
    storage = compile_configuration(BaselineConfig.model_validate(baseline), workload).resources.snapshot_scheduling_storage
    sdk = SimpleNamespace(connect=lambda: None, relocate_snapshot=lambda: None)
    with pytest.raises(RuntimeError, match='SDK connect'):
        _require_peer_runtime(storage, sdk)
    sdk.connect = lambda storage_domain: None
    with pytest.raises(RuntimeError, match='SDK relocate_snapshot'):
        _require_peer_runtime(storage, sdk)
    sdk.relocate_snapshot = sdk.connect
    health = {'domains': {'node0': '/incorrect'}}
    monkeypatch.setattr(peer_replica, 'native_control', lambda socket, url: health)
    with pytest.raises(RuntimeError, match='domains differ'):
        _require_peer_runtime(storage, sdk)
    health['domains'] = storage.local_roots
    _require_peer_runtime(storage, sdk)


def test_reapplying_storage_invalidates_frozen_calibration(paper):
    baseline, workload, receipt, _ = paper
    storage = compile_configuration(BaselineConfig.model_validate(baseline), workload).resources.snapshot_scheduling_storage
    receipt['boot_id'] = 'new-boot'
    with pytest.raises(RuntimeError, match='calibration is stale'):
        snapshot_host.validate_peer_storage(storage)
