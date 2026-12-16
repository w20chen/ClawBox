"""Scientific comparison contract for the four independently selectable policies."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import yaml
import pytest

from clawbox.experiments.configuration import BaselineConfig, WorkloadConfig, compile_configuration
from clawbox.experiments.spec import expand_matrix


PRESET = Path(__file__).resolve().parents[1] / 'configs/experiments/llc/kunpeng'


def test_four_policies_have_only_placement_differences():
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    assert set(manifest['policies']) == {'c0', 'c2', 'b', 'mpam'}
    assert manifest['default_policy'] == 'c0'
    assert manifest['default_baseline'] == 'baseline-c0.yaml'
    common = None
    for policy, record in manifest['policies'].items():
        path = PRESET / record['baseline']
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record['baseline_sha256']
        raw = yaml.safe_load(path.read_text())
        parsed = BaselineConfig.model_validate(raw)
        placement = parsed.mechanisms.placement
        assert placement.tool_call_cpu_policy == policy
        assert parsed.measurement.tool_host_scheduler_observation
        assert placement.tool_call_cpu_spillover is None
        assert 'dependency_install_concurrency' not in raw['execution']
        if policy != 'mpam':
            assert not placement.mpam_tool_masks
        reduced = deepcopy(raw)
        reduced.pop('name')
        placement = reduced['mechanisms']['placement']
        for key in list(placement):
            if key.startswith(('tool_call_cpu_', 'mpam_')):
                placement.pop(key)
        if common is None:
            common = reduced
        assert reduced == common, f'{policy} changed a non-LLC comparison condition'


def test_four_policies_compile_on_prepared_host():
    if not Path('/data/clawbox-e2e-async-20261202/gpu-bundle/workload.json').is_file():
        pytest.skip('requires recorded Kunpeng workload; schema/contract checks run everywhere')
    workload = WorkloadConfig.model_validate(yaml.safe_load((PRESET / 'workload.yaml').read_text()))
    for policy in ('c0', 'c2', 'b', 'mpam'):
        raw = yaml.safe_load((PRESET / f'baseline-{policy}.yaml').read_text())
        spec = compile_configuration(BaselineConfig.model_validate(raw), workload)
        arm, = expand_matrix(spec)
        assert arm.execution.tool_call_cpu_policy == policy
        assert arm.execution.tool_host_scheduler_observation
        assert not arm.execution.tool_call_cpu_spillover


def test_selected_policies_retain_frozen_parameters_and_input_provenance():
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    for policy, record in manifest['policies'].items():
        if policy == 'mpam':
            assert record['role'] == 'retained_research_candidate'
            assert record['strategy'] == 'feedback-v1'
            continue
        source = PRESET / record['source_input']
        assert hashlib.sha256(source.read_bytes()).hexdigest() == record['source_input_sha256']
        original = yaml.safe_load(source.read_text())
        current = yaml.safe_load((PRESET / record['baseline']).read_text())
        assert current['mechanisms']['placement'] == original['mechanisms']['placement']
        # Normalize integer mapping keys as JSON does.
        assert record['policy_parameters'] == json.loads(json.dumps(original['mechanisms']['placement']))
    for name, digest in manifest['shared_inputs_sha256'].items():
        assert hashlib.sha256((PRESET / name).read_bytes()).hexdigest() == digest
    b = yaml.safe_load((PRESET / 'baseline-b.yaml').read_text())['mechanisms']['placement']
    assert b['tool_call_cpu_include_smt'] is True
    assert b['tool_call_cpu_max_utilization'] is None
    assert b['tool_call_cpu_duration_source'] == 'tool'
    m = yaml.safe_load((PRESET / 'baseline-mpam.yaml').read_text())['mechanisms']['placement']
    assert 'mpam_tool_masks' not in m
    assert m['mpam_class_policy']['layout'] == 'feedback_shared'
    assert not m['mpam_class_policy'].get('classes')
    feedback = m['mpam_class_policy']['feedback']
    assert feedback['candidate_ways'] == [8, 4, 2]
    assert feedback['donor_vms'] == 2 and feedback['cohort_vms'] == 4
    assert feedback['confirmations'] == 2 and feedback['hold_seconds'] == 30
    assert manifest['policies']['mpam']['policy_parameters'] == m
    assert 'sha256:' not in json.dumps(m)


def test_archived_p1_is_not_a_current_selection():
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    archived = PRESET / manifest['archived_previous_preset']
    old = json.loads(archived.read_text())
    assert old['policy'] == 'MPAM-P1'
    for name, digest in old['sha256'].items():
        assert hashlib.sha256((archived.parent / name).read_bytes()).hexdigest() == digest
    assert not (PRESET / 'baseline.yaml').exists()


def test_run_index_distinguishes_selection_from_performance_acceptance():
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    index = json.loads((PRESET / manifest['historical_results']).read_text())
    runs = {row['run_id']: row for row in index['runs']}
    assert len(runs) == 32
    assert sum(r['window_status'] == 'complete' for r in runs.values()) == 28
    assert sum(r['window_status'] == 'incomplete' for r in runs.values()) == 2
    assert sum(r['window_status'] == 'profile_only' for r in runs.values()) == 2
    assert all(not r['all_1280_sessions_completed'] for r in runs.values())
    for policy, record in manifest['policies'].items():
        if policy == 'mpam':
            assert 'selected_policy_source_run' not in record
            archived = json.loads((PRESET / record['predecessor_archive']).read_text())
            old = archived['policies']['mpam']
            assert old['strategy'] == 'class_duration_v1'
            assert hashlib.sha256((PRESET / record['predecessor_archive']).with_name('baseline-mpam.yaml').read_bytes()).hexdigest() == old['baseline_sha256']
            continue
        source = runs[record['selected_policy_source_run']]
        assert source['retention'] == 'selected_policy_source'
        for key, value in record['policy_parameters'].items():
            if key.startswith(('tool_call_cpu_', 'mpam_')):
                assert source['policy_parameters'][key] == value
    assert not index['original_runs_modified']


def test_full1280_default_change_preserves_other_conditions_and_invalidates_receipt():
    full = PRESET.parents[1] / 'full1280/kunpeng'
    old_path = PRESET / '../archive/full1280-before-c0-20261217/baseline.yaml'
    old = yaml.safe_load(old_path.read_text())
    current = yaml.safe_load((full / 'baseline.yaml').read_text())
    assert old['mechanisms']['placement']['tool_call_cpu_policy'] == 'c2'
    old['mechanisms']['placement']['tool_call_cpu_policy'] = 'c0'
    assert current == old
    manifest = json.loads((full / 'manifest.json').read_text())
    assert manifest['qualification_receipt'] is None
    assert manifest['status'] == 'selected-c0-requalification-required'
    assert manifest['baseline_sha256'] == hashlib.sha256((full / 'baseline.yaml').read_bytes()).hexdigest()


def test_deprecated_catalog_has_no_additional_current_policy():
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    assert len(manifest['deprecated_variants']) == 7
    for record in manifest['deprecated_variants']:
        assert record['status'] == 'deprecated'
        assert 'deprecated' in (PRESET / record['reference']).read_text(encoding='utf-8').lower()
    assert not (PRESET / '../candidates/feedback-v1/baseline.yaml').exists()
