from pathlib import Path

import pytest
import yaml

from clawbox.experiments.configuration import load_configuration, resolved_documents
from clawbox.experiments.spec import ManagedSnapshotSpec
from scripts.prepare_full1280_ablation import REFERENCE, derive, generate

ROOT = Path(__file__).parents[1] / 'configs/experiments/full1280/paper12'
INPUTS = ROOT/'baseline.yaml', ROOT/'workload.yaml'


@pytest.fixture
def inputs(tmp_path):
    workload = yaml.safe_load(INPUTS[1].read_text(encoding='utf-8'))
    workload['tasks']['cases'] = [dict(case_id=x, source='swe_rebench', source_reference=x)
                                  for x in ('a', 'b')]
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
    assert spec.execution.clawtune_signals.gpu_response_forecasts
    assert spec.execution.clawtune_signals.gpu_scheduler_bridge == (variant != 'no-cpu-feedback')
    assert launch['collaboration_policy'] == ('off' if variant == 'no-cpu-feedback' else 'cpu-kv')
    policy = spec.policies[0]
    assert (policy.reclamation.value == 'resident') == (variant == 'resident')
    assert (policy.gpu_prewarm == 'off') == (variant in ('demand', 'resident'))
    if variant == 'full':
        assert b == changed


def test_paired_storage_controls_change_only_one_dimension(inputs):
    b, w = resolved_documents(*inputs)
    def with_storage(variant, **changes):
        result, _ = derive(b, w, variant, 900)
        result['environment']['resources']['managed_snapshot'].update(**changes)
        return result
    assert with_storage('full', private_storage='raw') == with_storage('cold')
    assert with_storage('full', tool_warm_target_mib=128) == with_storage('warm-target')
    with pytest.raises(ValueError, match='tool_warm_target_mib'):
        ManagedSnapshotSpec(private_storage='raw', tool_warm_target_mib=0)
    assert with_storage('cold', hot_prefetch_mib=4) == with_storage('prefetch')
    assert with_storage('cold', hot_prefetch_mib=1) == with_storage('prefetch-small')
    assert with_storage('cold', restore_fault_history=False) == with_storage('cold-no-history')
    assert with_storage('cold-no-history', private_storage='predictive') == with_storage('predictive')
    assert with_storage('predictive', encoded_placement='ssd') == with_storage('encode-ssd')
    with pytest.raises(ValueError, match='requires predictive'):
        ManagedSnapshotSpec(private_storage='raw', encoded_placement='ssd')
    assert b['environment']['resources']['managed_snapshot']['private_storage'] == 'tool_warm'


def test_reject_different_capacity_and_hidden_concurrency_limit():
    b, w = resolved_documents(*INPUTS)
    b['inference']['configuration']['serving_sim_launch']['cluster_count'] = 1
    with pytest.raises(ValueError, match='6A'):
        derive(b, w, 'full', 900)
    w['submission']['max_active_sessions'] = 50
    with pytest.raises(ValueError, match='cap'):
        derive(b, w, 'full', 900)
