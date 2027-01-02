import hashlib
import json
from pathlib import Path

import pytest
import yaml

from clawbox.experiments.configuration import load_configuration, resolved_documents
from clawbox.experiments.spec import ManagedSnapshotSpec
from scripts.prepare_full1280_ablation import ARMS, derive, generate

ROOT = Path(__file__).parents[1] / 'configs/experiments/full1280/paper12'
INPUTS = ROOT/'baseline.yaml', ROOT/'workload.yaml'


@pytest.fixture
def inputs(tmp_path, paper_cases):
    workload = yaml.safe_load(INPUTS[1].read_text(encoding='utf-8'))
    workload['tasks']['cases'] = paper_cases
    path = tmp_path/'workload.yaml'
    path.write_text(yaml.safe_dump(workload), encoding='utf-8')
    return INPUTS[0], path


@pytest.mark.parametrize('variant', 'ABCDEF')
def test_all_arms_keep_the_recorded_workload_and_capacity(tmp_path, inputs, variant):
    swap = variant in 'DEF'
    feedback = variant in 'CF'
    scheduler = 'native' if variant in 'AD' else 'thunderagent'
    out = tmp_path/'generated'
    generate(*inputs, variant, 3600, out)
    receipt = json.loads((out/'ablation.json').read_text(encoding='utf-8'))
    assert receipt['variant'] == variant and receipt['window_seconds'] == 3600
    assert (receipt['swap'], receipt['scheduler'], receipt['cpu_feedback']) == (swap, scheduler, feedback)
    assert receipt['generated_sha256'] == {
        name: hashlib.sha256((out/name).read_bytes()).hexdigest()
        for name in ('baseline.yaml', 'workload.yaml')
    }
    spec = load_configuration(out/'baseline.yaml', out/'workload.yaml')
    launch = spec.inference.configuration['serving_sim_launch']
    assert (launch['topology'], launch['cluster_count']) == ('6A', 2)
    b, w = resolved_documents(*inputs)
    changed, actual = resolved_documents(out/'baseline.yaml', out/'workload.yaml')
    w['submission']['measurement_window_seconds'] = 3600.
    assert actual == w
    signals = spec.execution.clawtune_signals
    assert signals.gpu_response_forecasts == swap
    assert signals.gpu_scheduler_bridge == signals.pytest_eta_smoothing == feedback
    assert signals.tool_events and signals.admission_eta
    assert launch['scheduling_policy'] == scheduler
    assert launch['collaboration_policy'] == ('cpu-kv' if feedback else 'off')
    if feedback:
        assert launch['cpu_kv'].reorder_kv
    else:
        assert launch.get('cpu_kv') is None
    policy = spec.policies[0]
    assert (policy.reclamation.value != 'resident') == swap
    assert (policy.gpu_prewarm == 'eta') == swap
    if swap:
        assert policy.snapshot_timing.runtime_respect_prewarm is True
    else:
        assert policy.snapshot_timing is None

    # Account for each change from F. This also checks every unmodified budget,
    # template, signal, and tool policy in the resolved input.
    expected_launch = b['inference']['configuration']['serving_sim_launch']
    expected_launch['scheduling_policy'] = scheduler
    if not feedback:
        expected_launch['collaboration_policy'] = 'off'
        expected_launch.pop('cpu_kv')
        b['execution']['clawtune_signals'].update(gpu_scheduler_bridge=False, pytest_eta_smoothing=False)
    if not swap:
        b['environment']['resources']['managed_snapshot'].update(
            private_storage='raw', restore_fault_history=False)
        b['mechanisms']['admission']['restore_growth_margin_mib'] = None
        b['mechanisms']['idle_reclaim'].update(policy='off', runtime_checkpoint='always', cost_aware=False)
        b['mechanisms']['restore'].update(prewarm='off', timing=None)
        b['execution']['clawtune_signals']['gpu_response_forecasts'] = False
    assert changed == b


def test_only_six_paper_arms_are_public(inputs):
    b, w = resolved_documents(*inputs)
    assert set(ARMS) == set('ABCDEF')
    for name in ('full', 'naive', 'warm-target'):
        with pytest.raises(ValueError, match='unknown control'):
            derive(b, w, name, 900)
    for name in ('tool_warm_target_mib', 'tool_return_history', 'prefetch_profile'):
        with pytest.raises(ValueError, match='extra_forbidden'):
            ManagedSnapshotSpec.model_validate({name: 1})
    b['environment']['resources']['managed_snapshot']['hot_prefetch_mib'] = 1
    naive, _ = derive(b, w, 'A', 900)
    assert naive['environment']['resources']['managed_snapshot']['hot_prefetch_mib'] == 0
    assert b['environment']['resources']['managed_snapshot']['hot_prefetch_mib'] == 1


@pytest.mark.parametrize('variant', 'ABCDEF')
def test_page_reporting_remains_common_to_all_arms(tmp_path, inputs, variant):
    b, _ = resolved_documents(*inputs)
    b['environment']['resources']['guest_free_page_reporting'] = True
    source = tmp_path / 'reporting.yaml'
    source.write_text(yaml.safe_dump(b), encoding='utf-8')
    out = tmp_path / 'arm'
    generate(source, inputs[1], variant, 900, out)
    spec = load_configuration(out/'baseline.yaml', out/'workload.yaml')
    assert spec.resources.guest_free_page_reporting is True


def test_reject_non_native_model_timing(inputs):
    b, w = resolved_documents(*inputs)
    b['inference']['configuration']['serving_sim_launch']['tpot_ms'] = 50
    with pytest.raises(ValueError, match='native'):
        derive(b, w, 'A', 900)


def test_reject_different_capacity_and_hidden_concurrency_limit():
    b, w = resolved_documents(*INPUTS)
    b['inference']['configuration']['serving_sim_launch']['cluster_count'] = 1
    with pytest.raises(ValueError, match='6A'):
        derive(b, w, 'F', 900)
    w['submission']['max_active_sessions'] = 50
    with pytest.raises(ValueError, match='cap'):
        derive(b, w, 'F', 900)
