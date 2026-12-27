"""Compile the paper baseline with offline evidence, without a live VM host."""
import hashlib
import json
from pathlib import Path

import pytest

from clawbox.experiments import snapshot_host
from clawbox.experiments.configuration import (
    BaselineConfig, compile_configuration, freeze_experiment, read_document,
)
from clawbox.experiments.spec import ExperimentSpec, ServingSimLaunchSpec

ROOT = Path(__file__).parents[1] / 'configs/experiments/full1280/paper12'


def test_paper12_inputs_and_host_are_consistent():
    manifest = json.loads((ROOT / 'manifest.json').read_text())
    for name, expected in manifest['inputs_sha256'].items():
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == expected
    baseline = read_document(ROOT / 'baseline.yaml')
    host = read_document(ROOT / 'host.yaml')
    workload = read_document(ROOT / 'workload.yaml')['submission']
    assert workload['concurrency_levels'] == [1280]
    assert workload['measurement_window_seconds'] == 900
    arrivals = workload['session_arrival_offsets_seconds']
    assert len(arrivals) == 1280 and arrivals == sorted(arrivals)
    assert arrivals[0] == 0 and arrivals[-1] < 900
    resources = baseline['environment']['resources']
    assert resources['pool_memory_budget_mib'] == sum(
        node['high_watermark_mib'] for node in resources['compute_nodes'])
    assert baseline['execution']['tool_runtime_overlay'] is None
    assert baseline['environment']['sandbox']['image_digest'] == manifest['collector_image_digest']
    assert [node['high_watermark_mib'] - baseline['mechanisms']['admission']['startup_headroom_mib']
            for node in resources['compute_nodes']] == [412*1024-256, 412*1024-256]
    for role, key in [('runtime', 'runtime_template'), ('sandbox', 'tool_template')]:
        assert baseline['environment'][role]['template_id'] == host[key] == manifest[key]
    assert resources['target_node'] == host['node']
    assert resources['warm_memory_capacity_mib'] == host['warm_gib'] * 1024
    assert resources['warm_numa_node'] == host['warm_node']
    for node, target in zip(resources['compute_nodes'], host['compute_nodes'], strict=True):
        for k in ('node_id', 'cpus', 'numa_node'):
            assert node[k] == target[k]
        for k, h in [('low_watermark', 'low'), ('high_watermark', 'high'), ('memory_capacity', 'memory')]:
            assert node[k + '_mib'] == target[h + '_gib'] * 1024


@pytest.mark.parametrize('policy', ['c0', 'c2', 'b', 'mpam'])
def test_paper12_llc_changes_only_cpu_policy(paper, policy):
    source, workload, *_ = paper
    base = BaselineConfig.model_validate(source)
    selected = base.select_llc(policy)
    spec = compile_configuration(selected, workload)
    assert spec.execution.tool_call_cpu_policy == policy
    assert spec.execution.resume_policy == 'cost-aware'
    assert 'llc_presets' not in spec.design
    assert base.select_llc(None) == base.select_llc('c0')
    assert selected.mechanisms.placement.tool_call_cpu_include_smt == (policy == 'b')
    assert not spec.execution.tool_host_scheduler_observation
    if policy == 'mpam':
        predictive = selected.mechanisms.placement.mpam_class_policy.predictive
        assert (predictive.ways, predictive.min_overlap_seconds) == (16, 5)

    def shared(config):
        values = config.model_dump(mode='json', exclude={'name', 'llc_presets'})
        for key in ('tool_call_cpu_policy', 'tool_call_cpu_include_smt', 'mpam_class_policy'):
            values['mechanisms']['placement'].pop(key)
        return values

    assert shared(selected) == shared(base)


def test_paper12_freezes_cpu_kv_pause_and_lending_with_standard_capacity(paper):
    baseline, workload, *_ = paper
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    frozen = ExperimentSpec.model_validate(freeze_experiment(spec)['specification'])
    configuration = frozen.inference.configuration['serving_sim_launch']
    launch = ServingSimLaunchSpec.model_validate(configuration)
    assert launch.cpu_affinity[:2] == (240, 242)
    assert (launch.topology, launch.cluster_count) == ('6A', 2)
    assert (launch.scheduling_policy, launch.collaboration_policy) == ('thunderagent', 'cpu-kv')
    assert launch.return_cache is None
    assert launch.cpu_kv.model_dump() == dict(
        horizon_s=2., ready_grace_s=1., scan_blocks=256, reorder_kv=True,
        rank_native_pauses=True, lend_native_reservations=True, pause_horizon_s=5.,
    )
    signals = frozen.execution.clawtune_signals
    assert signals.gpu_scheduler_bridge and signals.gpu_response_forecasts
    assert signals.gpu_scheduler_information == 'all'
    eta = signals.exec_eta_policy(configuration)
    assert eta.conditional and eta.p90 and eta.silent and eta.horizon == 5.


def test_paper12_shared_default_keeps_hot_cold_scheduling(paper):
    _, workload, *_ = paper
    baseline = BaselineConfig.model_validate(read_document(ROOT / 'baseline.yaml'))
    spec = compile_configuration(baseline, workload)
    assert spec.resources.snapshot_scheduling_storage is None
    assert spec.policies[0].snapshot_timing.runtime_respect_prewarm is True
    assert spec.resources.cold_snapshot_root == '/data/clawbox-full1280-activeirq-20261107/cold'
    assert spec.execution.resume_policy == 'home'
    assert [node.cpus for node in spec.resources.compute_nodes] == ['0-77', '80-157']
    assert spec.policies[0].runtime_checkpoint == 'amortized'
    assert spec.policies[0].gpu_prewarm == 'eta'
    assert spec.resources.managed_snapshot.private_storage == 'predictive'
    assert spec.resources.managed_snapshot.encoded_placement == 'next-use'


def test_explicit_paper12_peer_settings_freeze_without_external_inputs(paper):
    baseline, workload, receipt, calibration = paper
    spec = compile_configuration(BaselineConfig.model_validate(baseline), workload)
    assert spec.execution.resume_policy == 'cost-aware'
    assert spec.execution.tool_call_cpu_policy == 'c0'
    assert spec.policies[0].runtime_checkpoint == 'amortized'
    assert spec.policies[0].gpu_prewarm == 'eta'
    assert spec.policies[0].snapshot_timing.initial_queue_seconds == 4.0
    assert spec.resources.managed_snapshot.private_storage == 'tool_warm'
    assert spec.resources.cold_snapshot_root is None
    assert [node.low_watermark_mib for node in spec.resources.compute_nodes] == [420*1024, 420*1024]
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
    with pytest.raises(ValueError, match='runtime_respect_prewarm requires'):
        compile_configuration(BaselineConfig.model_validate(baseline), workload)
    baseline['mechanisms']['restore']['timing']['runtime_respect_prewarm'] = False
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
    for name in methods['METHODS']:
        row = methods['method_baseline'](baseline, name)
        spec = compile_configuration(BaselineConfig.model_validate(row), workload)
        assert spec.resources.managed_snapshot.private_storage == 'raw'
        assert not spec.resources.managed_snapshot.hot_prefetch_mib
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
