from copy import deepcopy
from experiment_fixtures import simulator_configuration
from pathlib import Path
import os
from types import SimpleNamespace

import pytest
import yaml

from clawbox import cli
from clawbox.experiments.configuration import (
    BaselineConfig, WorkloadConfig, compile_configuration, dump_experiment, load_configuration,
)
from clawbox.experiments.spec import expand_matrix, load_experiment, spec_digest
from clawbox.experiments.prediction import resolve_command_prediction, PredictionUnavailable
from clawbox.experiments.priority import tool_duration_prediction
from clawbox.experiments.policy import PolicyCoordinator


ROOT = Path(__file__).resolve().parents[1]


def documents():
    baseline = yaml.safe_load((ROOT / 'examples/baselines/neutral.yaml').read_text())
    workload = yaml.safe_load((ROOT / 'examples/workloads/smoke.yaml').read_text())
    resources = baseline['environment']['resources']
    resources.update(local_memory_capacity_mib=16384, local_memory_low_watermark_mib=8192,
                     local_memory_high_watermark_mib=12288, pool_memory_budget_mib=12288,
                     local_numa_node=0, warm_numa_node=1, warm_snapshot_root='/mnt/warm',
                     warm_memory_capacity_mib=8192, shared_memory_borrow_limit_mib=4096)
    return baseline, workload


def compile_pair(baseline, workload):
    return compile_configuration(BaselineConfig.model_validate(baseline),
                                 WorkloadConfig.model_validate(workload))


@pytest.mark.parametrize('field', ['snapshot_branching', 'snapshot_page_profile', 'idle_page_reclaim'])
def test_retired_snapshot_studies_cannot_bypass_managed_store(field):
    baseline, workload = documents()
    baseline.setdefault('execution', {})[field] = {}
    with pytest.raises(ValueError, match=field):
        compile_pair(baseline, workload)


@pytest.mark.skipif(os.name != 'posix', reason='Linux snapshot service')
def test_local_codec_reservation_keeps_applied_cgroup_limit():
    from clawbox.cube.managed_snapshot import reserve_local_budget
    baseline, workload = documents()
    resources = expand_matrix(compile_pair(baseline, workload))[0].resources
    adjusted = reserve_local_budget(resources)
    reserve = resources.managed_snapshot.local_compressed_mib
    assert adjusted.local_memory_capacity_mib == resources.local_memory_capacity_mib-reserve
    assert adjusted.pool_memory_budget_mib == resources.pool_memory_budget_mib-reserve
    assert adjusted.physical_live_limit_mib == resources.physical_live_limit_mib


def test_restore_reservation_is_per_vm_and_independent_of_gpu_signals():
    baseline, workload = documents()
    baseline['mechanisms']['idle_reclaim'] = {'policy': 'wait'}
    baseline['mechanisms']['restore'] = {'timing': {
        'initial_checkpoint_seconds': 2, 'initial_restore_seconds': 3,
        'prewarm_memory_budget_mib': 4096, 'demand_restore_headroom': True,
    }}
    baseline['environment']['resources']['local_memory_cgroup'] = '/sys/fs/cgroup/vms'
    baseline.setdefault('execution', {}).setdefault('clawtune_signals', {})['gpu_response_forecasts'] = False
    vm = SimpleNamespace(checkpoint_charge_bytes=300 * 2**20 + 1)
    original = expand_matrix(compile_pair(baseline, workload))[0]
    assert not original.policy.consumes_gpu_signals
    assert original.resources.lifecycle_reservation_mib(3072, restoring=vm) == 3072
    admission = baseline['mechanisms'].setdefault('admission', {})
    admission['restore_growth_margin_mib'] = 256
    resources = expand_matrix(compile_pair(baseline, workload))[0].resources
    assert resources.lifecycle_reservation_mib(1024, 3072) == 4096
    assert resources.lifecycle_reservation_mib(3072, restoring=vm) == 557
    for value in (None, 0, 900 * 2**20):
        vm.checkpoint_charge_bytes = value
        assert resources.lifecycle_reservation_mib(1024, restoring=vm) == 1024
    baseline['environment']['resources']['local_memory_cgroup'] = None
    with pytest.raises(ValueError, match='restore_growth_margin_mib'):
        compile_pair(baseline, workload)


def test_default_configuration_keeps_selected_kb_and_opt_in_snapshot_policies():
    baseline, workload = documents()
    spec = compile_pair(baseline, workload)
    for arm in expand_matrix(spec):
        assert arm.execution.kb_observation_mode == 'sync'
        assert arm.execution.idle_page_reclaim is None
        assert arm.execution.snapshot_page_management is None
        assert arm.resources.pressure_control.idle_cpu_weight is None
        assert arm.policy.snapshot_timing is None
        assert arm.policy.snapshot_cost_aware_reclaim is False
        assert arm.policy.runtime_checkpoint == 'always'
        assert arm.policy.snapshot_victim_order == 'lru'


def test_idle_cpu_weight_enables_control_and_rejects_qos_overlap():
    baseline, workload = documents()
    baseline.setdefault('mechanisms', {}).setdefault('runtime', {}).setdefault('pressure_control', {})['idle_cpu_weight'] = 1
    spec = compile_pair(baseline, workload)
    assert spec.resources.pressure_control.idle_cpu_weight == 1
    assert all(p.runtime_control.adaptive for p in spec.policies)
    baseline['mechanisms'].setdefault('placement', {})['cpu_qos_policy'] = 'idle'
    with pytest.raises(ValueError, match='idle_cpu_weight'):
        compile_pair(baseline, workload)


def test_two_files_are_cwd_independent_and_freeze_roundtrip(tmp_path, monkeypatch):
    spec = load_configuration(ROOT / 'examples/baselines/neutral.yaml', ROOT / 'examples/workloads/smoke.yaml')
    monkeypatch.chdir(tmp_path)
    same = load_configuration(ROOT / 'examples/baselines/neutral.yaml', ROOT / 'examples/workloads/smoke.yaml')
    assert spec == same
    assert Path(spec.workload.cases[0].replay_trace_reference).is_file()
    frozen = tmp_path / 'experiment.yaml'
    frozen.write_text(dump_experiment(spec), encoding='utf-8')
    loaded = load_experiment(frozen)
    assert spec_digest(spec) == spec_digest(loaded)
    assert expand_matrix(spec) == expand_matrix(loaded)


@pytest.mark.parametrize('version', [3, 4])
def test_retired_public_inputs_are_rejected(tmp_path, version):
    path = tmp_path / 'old.yaml'
    path.write_text(yaml.safe_dump({'schema_version': version}))
    with pytest.raises(ValueError, match='--baseline'):
        load_experiment(path)


def test_retired_branching_files_fail_after_cwd_change(tmp_path, monkeypatch):
    from clawbox.experiments.configuration import SUBMISSION_FIELDS
    from clawbox.experiments.inputs import validate_inputs

    raw = yaml.safe_load((ROOT / 'tests/fixtures/experiments/'
                         'snapshot-scheduling-correctness-kunpeng.yaml').read_text())
    baseline = {key: deepcopy(value) for key, value in raw.items()
                if key not in {'schema_version', 'experiment_id', 'workload', 'comparison'}}
    baseline.update(kind='clawbox-baseline', name='branching')
    execution = baseline['execution']
    submission = {key: execution.pop(key) for key in list(execution)
                  if key in SUBMISSION_FIELDS}
    workload = dict(kind='clawbox-workload', name='branching', tasks=raw['workload'],
                    submission=submission, validation=baseline['measurement'].pop('validation'))
    configs = tmp_path / 'configs'
    configs.mkdir()
    scenario = configs / 'scenario.json'
    scenario.write_bytes((ROOT / 'examples/workloads/snapshot-branching.json').read_bytes())
    workload['tasks']['input'] = 'scenario.json'
    workload['tasks']['cases'][0]['source_reference'] = 'scenario.json'
    baseline_path, workload_path = configs / 'baseline.yaml', configs / 'workload.yaml'
    baseline_path.write_text(yaml.safe_dump(baseline))
    workload_path.write_text(yaml.safe_dump(workload))

    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match='snapshot_branching is incompatible'):
        load_configuration(baseline_path, workload_path)


def test_files_have_disjoint_ownership_and_no_overrides():
    b, w = documents()
    for patch in ({'comparison': {'arms': []}}, {'workload': {}}, {'execution': {'concurrency_levels': [3]}}):
        with pytest.raises(ValueError):
            BaselineConfig.model_validate(b | patch)
    with pytest.raises(ValueError):
        WorkloadConfig.model_validate(w | {'mechanisms': {}})


def test_non_file_source_reference_is_preserved(tmp_path):
    baseline, workload = documents()
    workload['tasks']['source'] = 'synthetic'
    case = workload['tasks']['cases'][0]
    case.update(source='synthetic', source_reference='generator:marker-v1')
    baseline_path, workload_path = tmp_path / 'baseline.yaml', tmp_path / 'workload.yaml'
    baseline_path.write_text(yaml.safe_dump(baseline))
    workload_path.write_text(yaml.safe_dump(workload))
    spec = load_configuration(baseline_path, workload_path)
    assert spec.workload.cases[0].source_reference == 'generator:marker-v1'


def test_dependency_install_limit_is_rejected():
    b, w = documents()
    b['execution']['dependency_install_concurrency'] = 3
    with pytest.raises(ValueError, match='dependency_install_concurrency'):
        compile_pair(b, w)


def test_old_separate_template_cache_is_rejected():
    b, w = documents()
    b['environment']['resources']['base_template_cache'] = 'required'
    with pytest.raises(ValueError, match='base_template_cache'):
        compile_pair(b, w)


@pytest.mark.parametrize('placement', ['affinity', 'snapshot_aware'])
def test_specialized_placement_is_rejected_in_ordinary_worker(placement):
    b, w = documents()
    b['mechanisms']['placement']['policy'] = placement
    with pytest.raises(ValueError, match='snapshot_branching'):
        compile_pair(b, w)


@pytest.mark.parametrize('admission', ['off', 'fixed', 'predicted'])
def test_b_uses_available_duration_independently_of_memory_admission(admission):
    from clawbox.experiments.spec_types import AdmissionPolicy
    arm = SimpleNamespace(policy=SimpleNamespace(admission=AdmissionPolicy(admission)),
                          execution=SimpleNamespace(tool_call_cpu_policy='b'),
                          resources=SimpleNamespace(prediction_mode='host-live'))
    prediction = {'prediction_source': 'host_live_clawtune', 'models': {'tool': {
        'targets': {'duration_ms': {'status': 'available', 'p50': 5000, 'unit': 'ms',
                                  'metric_definition': 'retained_workload_elapsed'}}}}}
    resolved = resolve_command_prediction(arm, {'prediction': prediction}, object())
    assert tool_duration_prediction(resolved)['predicted_duration_seconds'] == 5


def test_b_missing_provider_is_an_error_not_silent_disable():
    from clawbox.experiments.spec_types import AdmissionPolicy
    arm = SimpleNamespace(policy=SimpleNamespace(admission=AdmissionPolicy.OFF),
                          execution=SimpleNamespace(tool_call_cpu_policy='b'))
    with pytest.raises(PredictionUnavailable, match='prediction provider'):
        resolve_command_prediction(arm, {}, None)


@pytest.mark.parametrize('cpu_policy', ['c2', 'b'])
def test_measurement_frequency_does_not_set_cpu_control_frequency(cpu_policy):
    from clawbox.experiments.spec import ExecutionSpec
    execution = ExecutionSpec(tool_call_cpu_policy=cpu_policy,
                              memory_sample_interval_seconds=2,
                              tool_call_cpu_poll_interval_seconds=.5)
    assert execution.llc_poll_interval_seconds == .5


@pytest.mark.parametrize('reclaim', ['wait', 'gpu'])
@pytest.mark.parametrize('scope', ['tool', 'agent_and_tool'])
def test_gpu_signal_consumers_are_independent_of_reclaim_choice(reclaim, scope):
    b, w = documents()
    b['inference'] = dict(backend='serving_sim', configuration=simulator_configuration())
    b['mechanisms']['idle_reclaim'].update(policy=reclaim, scope=scope)
    b['mechanisms']['checkpoint'].update(storage='tiered', residency='next-use')
    b['mechanisms']['restore']['prewarm'] = 'eta'
    spec = compile_pair(b, w)
    assert spec.policies[0].snapshot_next_use_residency
    assert spec.policies[0].consumes_gpu_signals
    assert spec.policies[0].runtime_snapshot == (scope == 'agent_and_tool')


@pytest.mark.parametrize('events,expected', [('off', False), ('eta', True)])
def test_prewarm_can_be_independently_disabled_with_wait_reclaim(events, expected):
    from test_gpu_policy import Lifecycle
    b, w = documents()
    b['inference'] = dict(backend='serving_sim', configuration=simulator_configuration())
    b['mechanisms']['idle_reclaim'].update(policy='wait', scope='tool')
    b['mechanisms']['restore']['prewarm'] = events
    policy = compile_pair(b, w).policies[0]
    c = PolicyCoordinator(policy, budget_mib=32, emergency_free_mib=0, operation_headroom_mib=0)
    c.register('s', Lifecycle())
    c.begin_model_wait('s', 'r')
    result = c.observe_gpu_signal('s', 'r', __import__('test_gpu_policy').forecast())
    assert result['should_prewarm'] is expected


@pytest.mark.parametrize('compression', ['none', 'zstd-page'])
def test_old_snapshot_codecs_are_rejected(compression):
    b, w = documents()
    b['environment']['resources']['snapshot_compression'] = compression
    with pytest.raises(ValueError, match='snapshot_compression'):
        compile_pair(b, w)


def test_managed_hot_pages_compression_and_borrowing_share_one_configuration():
    b, w = documents()
    b['mechanisms']['idle_reclaim'].update(policy='wait', scope='tool')
    b['mechanisms']['shared_memory']['borrow'] = 'pressure'
    b['environment']['resources']['managed_snapshot'] = {'hot_prefetch_mib': 32, 'access_sample_every': 8}
    spec = compile_pair(b, w)
    assert spec.resources.snapshot_compression == 'block-zstd'
    assert spec.resources.managed_snapshot.hot_prefetch_mib == 32
    assert spec.resources.shared_memory_borrow_limit_mib == 4096
    assert not spec.policies[0].snapshot_next_use_residency  # no GPU forecast in replay
    b['execution']['snapshot_page_management'] = {'prefetch_budget_mib': 128}
    with pytest.raises(ValueError, match='has been replaced'):
        compile_pair(b, w)


def test_old_whole_snapshot_promotion_is_rejected():
    b, w = documents()
    b['mechanisms']['restore']['promotion'] = 'if_fit'
    with pytest.raises(ValueError, match='promotion'):
        compile_pair(b, w)


def test_defer_tool_reclaim_requires_joint_pressure_and_predictor():
    b, w = documents()
    b['mechanisms']['admission'].update(tool='predicted', defer_tool_reclaim=True)
    with pytest.raises(ValueError, match='defer_tool_reclaim'):
        compile_pair(b, w)
    b['mechanisms']['shared_memory']['borrow'] = 'pressure'
    b['mechanisms']['idle_reclaim']['policy'] = 'wait'
    b['evidence']['prediction_artifact'] = 'frozen.json'
    assert compile_pair(b, w).policies[0].defer_tool_reclaim
    b['mechanisms']['idle_reclaim']['policy'] = 'off'
    assert compile_pair(b, w).policies[0].defer_tool_reclaim


def test_reuse_paused_capacity_is_opt_in_and_requires_reclaim():
    b, w = documents()
    assert not compile_pair(b, w).policies[0].reuse_paused_capacity
    b['mechanisms']['admission']['reuse_paused_capacity'] = True
    b['mechanisms']['idle_reclaim']['policy'] = 'off'
    with pytest.raises(ValueError, match='reuse_paused_capacity'):
        compile_pair(b, w)
    b['mechanisms']['idle_reclaim']['policy'] = 'wait'
    assert compile_pair(b, w).policies[0].reuse_paused_capacity


def test_context_first_borrow_only_does_not_require_action_costs():
    b, w = documents()
    b['mechanisms']['shared_memory']['borrow'] = 'pressure'
    b['mechanisms']['coordination']['action_selection'] = 'context-first'
    spec = compile_pair(b, w)
    assert spec.resources.memory_action_costs is None
    b['mechanisms']['idle_reclaim']['policy'] = 'wait'
    assert compile_pair(b, w).resources.memory_action_costs is None


def test_removed_memory_action_cost_evidence_is_rejected():
    b, w = documents()
    b['evidence']['memory_action_costs'] = {'provenance': 'obsolete'}
    with pytest.raises(ValueError, match='memory_action_costs'):
        compile_pair(b, w)


def test_public_cli_pair_resolve_validate_repeat_and_missing_input(tmp_path, capsys):
    pair = ['--baseline', str(ROOT / 'examples/baselines/neutral.yaml'),
            '--workload', str(ROOT / 'examples/workloads/smoke.yaml')]
    for _ in range(2):
        assert cli.main(['experiment', 'validate', *pair, '--inputs']) == 0
    output = tmp_path / 'resolved.yaml'
    assert cli.main(['experiment', 'resolve', *pair, '--output', str(output)]) == 0
    before = output.read_bytes()
    assert cli.main(['experiment', 'resolve', *pair, '--output', str(output)]) == 1
    assert before == output.read_bytes()
    assert cli.main(['experiment', 'validate', str(output), '--inputs']) == 0
    assert cli.main(['experiment', 'validate', '--baseline', pair[1]]) == 1
    assert 'both --baseline and --workload' in capsys.readouterr().err


@pytest.mark.parametrize('reclaim', ['wait_aware_pressure', 'gpu_aware_pressure'])
@pytest.mark.parametrize('pair_scope', [False, True])
@pytest.mark.parametrize('enabled', [False, True])
def test_actual_worker_prewarm_callbacks_obey_independent_choices(reclaim, pair_scope, enabled):
    from test_serving_sim_gateway import worker_prewarm_environment
    env, restored, events, executor = worker_prewarm_environment(
        reclaim=reclaim, runtime_snapshot=pair_scope,
        prewarm='eta' if enabled else 'off')
    env['runtime_lifecycle'].resident = not pair_scope
    try:
        env['on_model_signal']({'session_id': 'session', 'request_id': 'request',
            **__import__('test_gpu_policy').forecast(), 't': 2.})
    finally:
        executor.close()
    executor.check()
    assert restored == ((['runtime', 'tool'] if pair_scope else ['tool']) if enabled else [])


@pytest.mark.parametrize('patch', [{'evidence': []}, {'execution': None}, {'inference': []}])
def test_malformed_sections_raise_validation_errors_not_attribute_errors(tmp_path, patch):
    b, w = documents()
    baseline, workload = tmp_path / 'b.yaml', tmp_path / 'w.yaml'
    baseline.write_text(yaml.safe_dump(b | patch), encoding='utf-8')
    workload.write_text(yaml.safe_dump(w), encoding='utf-8')
    with pytest.raises(ValueError):
        load_configuration(baseline, workload)


def test_absolute_target_host_paths_are_preserved():
    from clawbox.experiments.configuration import _file
    assert _file('/data/seed.json', ROOT) == '/data/seed.json'
