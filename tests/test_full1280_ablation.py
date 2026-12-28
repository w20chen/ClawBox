from pathlib import Path

import pytest
import yaml

from clawbox.experiments.configuration import load_configuration, resolved_documents
from clawbox.experiments.spec import ManagedSnapshotSpec
from scripts.prepare_full1280_ablation import REFERENCE, derive, generate

ROOT = Path(__file__).parents[1] / 'configs/experiments/full1280/paper12'
INPUTS = ROOT/'baseline.yaml', ROOT/'workload.yaml'


@pytest.fixture
def inputs(tmp_path, paper_cases):
    workload = yaml.safe_load(INPUTS[1].read_text(encoding='utf-8'))
    workload['tasks']['cases'] = paper_cases
    path = tmp_path/'workload.yaml'
    path.write_text(yaml.safe_dump(workload), encoding='utf-8')
    return INPUTS[0], path


@pytest.mark.parametrize('variant', REFERENCE)
def test_all_arms_keep_the_recorded_workload_and_capacity(tmp_path, inputs, variant):
    out = tmp_path/'generated'
    generate(*inputs, variant, 3600, out)
    spec = load_configuration(out/'baseline.yaml', out/'workload.yaml')
    launch = spec.inference.configuration['serving_sim_launch']
    assert (launch['topology'], launch['cluster_count']) == ('6A', 2)
    b, w = resolved_documents(*inputs)
    changed, actual = resolved_documents(out/'baseline.yaml', out/'workload.yaml')
    w['submission']['measurement_window_seconds'] = 3600.
    assert actual == w
    for role in ('runtime', 'sandbox'):
        assert b['environment'][role] == changed['environment'][role]
    signals = spec.execution.clawtune_signals
    assert signals.gpu_response_forecasts == signals.gpu_scheduler_bridge == (variant == 'full')
    assert signals.tool_events and signals.admission_eta
    policy = spec.policies[0]
    assert (policy.reclamation.value == 'resident') == (variant == 'naive')
    assert (policy.gpu_prewarm == 'off') == (variant == 'naive')
    if variant == 'full':
        assert b == changed
        assert policy.snapshot_timing.runtime_respect_prewarm is True
        assert launch['collaboration_policy'] == 'cpu-kv'
        assert launch['cpu_kv'].reorder_kv
    else:
        assert policy.snapshot_timing is None
        assert launch['scheduling_policy'] == 'native' and launch['collaboration_policy'] == 'off'
        assert launch.get('cpu_kv') is None
        before, after = b['environment']['resources'], changed['environment']['resources']
        before['managed_snapshot'].update(private_storage='raw', hot_prefetch_mib=0,
                                          restore_fault_history=False)
        assert before == after
        assert b['mechanisms']['shared_memory'] == changed['mechanisms']['shared_memory']
        assert b['mechanisms']['admission']['tool'] == changed['mechanisms']['admission']['tool']


def test_only_paper_pair_is_public(inputs):
    b, w = resolved_documents(*inputs)
    assert REFERENCE == {'full': None, 'naive': 'full'}
    with pytest.raises(ValueError, match='unknown control'):
        derive(b, w, 'warm-target', 900)
    for name in ('tool_warm_target_mib', 'tool_return_history', 'prefetch_profile'):
        with pytest.raises(ValueError, match='extra_forbidden'):
            ManagedSnapshotSpec.model_validate({name: 1})
    b['environment']['resources']['managed_snapshot']['hot_prefetch_mib'] = 1
    naive, _ = derive(b, w, 'naive', 900)
    assert naive['environment']['resources']['managed_snapshot']['hot_prefetch_mib'] == 0
    assert b['environment']['resources']['managed_snapshot']['hot_prefetch_mib'] == 1


def test_reject_non_native_model_timing(inputs):
    b, w = resolved_documents(*inputs)
    b['inference']['configuration']['serving_sim_launch']['tpot_ms'] = 50
    with pytest.raises(ValueError, match='native'):
        derive(b, w, 'naive', 900)


def test_reject_different_capacity_and_hidden_concurrency_limit():
    b, w = resolved_documents(*INPUTS)
    b['inference']['configuration']['serving_sim_launch']['cluster_count'] = 1
    with pytest.raises(ValueError, match='6A'):
        derive(b, w, 'full', 900)
    w['submission']['max_active_sessions'] = 50
    with pytest.raises(ValueError, match='cap'):
        derive(b, w, 'full', 900)
