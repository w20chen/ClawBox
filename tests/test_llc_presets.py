"""Provenance and reproducibility checks for the archived 16-engine comparisons."""
import hashlib
import json
from pathlib import Path
import subprocess

import yaml
import pytest

from clawbox.experiments.configuration import BaselineConfig, load_configuration
from clawbox.experiments.spec import expand_matrix


ROOT = Path(__file__).resolve().parents[1]
PRESET = ROOT / 'archive/experiments/llc/kunpeng'
PAPER = ROOT / 'configs/experiments/full1280/paper12'


def baseline():
    return BaselineConfig.model_validate(yaml.safe_load((PRESET / 'baseline.yaml').read_text()))


def test_four_policies_have_only_placement_differences():
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    assert set(manifest['policies']) == {'c0', 'c2', 'b', 'mpam'}
    assert manifest['default_policy'] == 'c0'
    assert manifest['default_baseline'] == 'baseline.yaml'
    assert list(PRESET.glob('baseline*.yaml')) == [PRESET / 'baseline.yaml']
    shared = baseline()
    assert shared.select_llc(None) == shared.select_llc('c0')
    common = None
    for policy, record in manifest['policies'].items():
        parsed = shared.select_llc(policy)
        raw = parsed.model_dump(mode='json', exclude={'llc_presets'})
        actual = raw['mechanisms']['placement']
        for key, value in record['policy_parameters'].items():
            assert actual[key] == value
        placement = parsed.mechanisms.placement
        assert placement.tool_call_cpu_policy == policy
        assert placement.policy == 'load_aware'
        assert 'template_affinity' not in actual
        assert not parsed.mechanisms.runtime.memory_protection
        assert parsed.evidence.template_base_sharing_artifact
        assert parsed.measurement.tool_host_scheduler_observation
        assert 'tool_call_cpu_spillover' not in type(placement).model_fields
        assert 'dependency_install_concurrency' not in raw['execution']
        assert 'mpam_tool_masks' not in type(placement).model_fields
        raw.pop('name')
        for key in ('tool_call_cpu_policy', 'tool_call_cpu_include_smt', 'mpam_class_policy'):
            actual.pop(key)
        if common is None:
            common = raw
        assert raw == common, f'{policy} changed a shared comparison condition'


def test_llc_presets_are_scoped_and_cannot_override_shared_conditions():
    raw = yaml.safe_load((PRESET / 'baseline.yaml').read_text())
    options = raw.pop('llc_presets')
    with pytest.raises(ValueError, match='--llc-policy'):
        BaselineConfig.model_validate(raw).select_llc('b')
    raw['llc_presets'] = options
    options['b']['execution'] = {}
    with pytest.raises(ValueError, match='extra_forbidden'):
        BaselineConfig.model_validate(raw)
    options['b'].pop('execution')
    options['mpam'].pop('mpam_class_policy')
    with pytest.raises(ValueError, match='requires mpam_class_policy'):
        BaselineConfig.model_validate(raw)


def test_frozen_snapshot_cannot_be_reselected():
    from clawbox.cli import configured_spec, parser
    args = parser().parse_args(['experiment', 'validate', 'frozen.yaml', '--llc-policy', 'b'])
    with pytest.raises(ValueError, match='frozen snapshots'):
        configured_spec(args)


def test_archived_four_policies_compile_on_prepared_host():
    if not Path('/data/clawbox-e2e-async-20261202/gpu-bundle/workload.json').is_file():
        pytest.skip('requires recorded Kunpeng workload; schema/contract checks run everywhere')
    for policy in ('c0', 'c2', 'b', 'mpam'):
        spec = load_configuration(PRESET / 'baseline.yaml', PRESET / 'workload.yaml', llc_policy=policy)
        assert 'llc_presets' not in spec.design
        arm, = expand_matrix(spec)
        assert arm.execution.tool_call_cpu_policy == policy
        assert arm.resources.template_base_sharing == 'required'
        assert not arm.policy.runtime_control.adaptive
        assert arm.execution.tool_host_scheduler_observation
        assert 'tool_call_cpu_spillover' not in type(arm.execution).model_fields


def test_selected_policies_retain_frozen_parameters_and_input_provenance():
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    for policy, record in manifest['policies'].items():
        if policy == 'mpam':
            assert record['role'] == 'retained_research_candidate'
            assert record['strategy'] == 'clawtune-predictive-v1'
            continue
        source = PRESET / record['source_input']
        assert hashlib.sha256(source.read_bytes()).hexdigest() == record['source_input_sha256']
        original = yaml.safe_load(source.read_text())
        assert original['mechanisms']['placement']['template_affinity'] is True
        assert record['policy_parameters'] == {
            k: v for k, v in original['mechanisms']['placement'].items()
            if k not in ('template_affinity', 'template_balance_slack')
        }
    for name, digest in manifest['shared_inputs_sha256'].items():
        assert hashlib.sha256((PRESET / name).read_bytes()).hexdigest() == digest
    b = manifest['policies']['b']['policy_parameters']
    assert b['tool_call_cpu_include_smt'] is True
    assert b['tool_call_cpu_max_utilization'] is None
    assert b['tool_call_cpu_duration_source'] == 'tool'
    m = manifest['policies']['mpam']['policy_parameters']
    assert 'mpam_tool_masks' not in m
    assert m['mpam_class_policy'] == {
        'layout': 'predictive_shared', 'duration_source': 'lattice',
        'predictive': dict(ways=16, min_samples=2, min_active_vms=4,
                           max_restricted_vms=1, confirm_seconds=1, min_overlap_seconds=5,
                           min_misses_per_cpu_second=4_000_000, min_miss_ratio_gap=.10)}
    assert 'sha256:' not in json.dumps(m)


def test_archived_p1_is_not_a_current_selection():
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    archived = PRESET / manifest['archived_previous_preset']
    old = json.loads(archived.read_text())
    assert old['policy'] == 'MPAM-P1'
    for name, digest in old['sha256'].items():
        assert hashlib.sha256((archived.parent / name).read_bytes()).hexdigest() == digest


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
            assert old['strategy'] == 'feedback-v1'
            assert hashlib.sha256((PRESET / record['predecessor_archive']).with_name('baseline-mpam.yaml').read_bytes()).hexdigest() == old['baseline_sha256']
            continue
        source = runs[record['selected_policy_source_run']]
        assert source['retention'] == 'selected_policy_source'
        for key, value in record['policy_parameters'].items():
            if key.startswith(('tool_call_cpu_', 'mpam_')):
                assert source['policy_parameters'][key] == value
    assert not index['original_runs_modified']


def test_archived_full1280_c0_transition_preserved_shared_conditions():
    full = PRESET.parents[1] / 'full1280/kunpeng'
    old_path = PRESET / '../archive/full1280-before-c0-20261217/baseline.yaml'
    old = yaml.safe_load(old_path.read_text())
    current = yaml.safe_load((full / 'baseline.yaml').read_text())
    assert old['mechanisms']['placement']['tool_call_cpu_policy'] == 'c2'
    old['mechanisms']['placement']['tool_call_cpu_policy'] = 'c0'
    assert old['mechanisms']['placement']['template_affinity'] is True
    for field in ('template_affinity', 'template_balance_slack'):
        old['mechanisms']['placement'].pop(field)
    assert old['mechanisms']['restore'].pop('promotion') == 'off'
    old['evidence'].pop('snapshot_residency_costs')
    # The two compute nodes own the watermarks. Retire the aggregate copies.
    resources = old['environment']['resources']
    for node in resources['compute_nodes']:
        assert node['low_watermark_mib'] == 448 * 1024
        node['low_watermark_mib'] = 464 * 1024
    for name, gib in [('low_watermark', 896), ('high_watermark', 960), ('capacity', 1000)]:
        assert resources.pop(f'local_memory_{name}_mib') == gib * 1024
    mechanisms = old['mechanisms']
    assert mechanisms['admission'].pop('static_tool_memory_mib') == 4
    assert mechanisms['idle_reclaim'].pop('gpu_reclaim_min_remaining_seconds') == 1
    assert mechanisms['idle_reclaim'].pop('gpu_signal_max_age_seconds') == 5
    assert mechanisms['restore'].pop('prewarm_lead_seconds') == 2
    mechanisms['restore']['timing'].update(prewarm_forecast='pressure', demand_restore_headroom=True)
    assert mechanisms['deployment'].pop('lifecycle_reservation_scale') == 1
    runtime_settings = old['mechanisms']['runtime']
    runtime_settings.pop('cpu_release_boost')
    runtime_settings['memory_protection'] = False
    runtime_settings.pop('pressure_control')
    assert runtime_settings.pop('runtime_poll_interval_seconds') == .5
    for retired in ('snapshot_branching', 'snapshot_page_profile', 'snapshot_checkpoint_gate',
                    'idle_page_reclaim', 'tool_placement', 'snapshot_page_management'):
        assert old['execution'].pop(retired) is None
    manifest = json.loads((full / 'manifest.json').read_text())
    runtime = current['environment']['runtime']
    assert runtime['template_id'] == manifest['runtime_template']
    assert runtime['source_image_reference'].endswith('@' + runtime['image_digest'])
    # The new shared Runtime replaces only image identity, never VM resources.
    for key in ('template_id', 'source_image_reference', 'image_digest'):
        old['environment']['runtime'][key] = runtime[key]
    overlay = current['execution'].pop('tool_runtime_overlay')
    for preset in (PRESET, PAPER):
        shared = yaml.safe_load((preset / 'baseline.yaml').read_text())
        restore = shared['mechanisms']['restore']
        assert restore['prewarm'] == 'eta'
        assert restore['timing']['prewarm_forecast'] == 'pressure'
        assert restore['timing']['admission_mode'] == 'queued'
        if preset == PRESET:
            assert overlay == shared['execution']['tool_runtime_overlay']
        else:
            # Paper12 carries the same collector in the image.
            assert shared['execution']['tool_runtime_overlay'] is None
            assert shared['environment']['sandbox']['source_image_reference'].startswith(
                '127.0.0.1:5000/clawbox/collector-prewarmed@sha256:')
        for key in ('template_id', 'source_image_reference', 'image_digest'):
            assert shared['environment']['runtime'][key] == runtime[key]
    assert current == old
    from clawbox.experiments.qualification import QUALIFICATION_SCHEMA_VERSION
    assert manifest['qualification_schema_version'] == QUALIFICATION_SCHEMA_VERSION
    host = yaml.safe_load((full / manifest['host_config']).read_text())
    for key in ('runtime_template', 'tool_template'):
        assert manifest[key] == host[key]
    assert manifest['qualification_receipt'] is None
    assert manifest['status'] == 'selected-c0-requalification-required'
    assert manifest['baseline_sha256'] == hashlib.sha256((full / 'baseline.yaml').read_bytes()).hexdigest()


def test_deprecated_catalog_has_no_additional_current_policy():
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    assert len(manifest['deprecated_variants']) == 8
    for record in manifest['deprecated_variants']:
        assert record['status'] == 'deprecated'
        assert 'deprecated' in (PRESET / record['reference']).read_text(encoding='utf-8').lower()
    assert not (PRESET / '../candidates/feedback-v1/baseline.yaml').exists()


def test_archived_catalog_matches_retained_sources():
    # The archived catalog was last frozen here. Current Paper12 source
    # changes must never be used to rewrite its historical digests.
    frozen = '42b3fd4d5d05c68db8f810e88ad6bd4924ff2048'
    if not (ROOT / '.git').exists():
        pytest.skip('archived source verification requires a Git checkout')
    manifest = json.loads((PRESET / 'manifest.json').read_text())
    sources = manifest['catalog_source']['sha256']
    assert 'clawbox/experiments/mpam_predictive.py' in sources
    for name, expected in sources.items():
        source = subprocess.check_output(['git', 'show', f'{frozen}:{name}'], cwd=ROOT)
        assert hashlib.sha256(source).hexdigest() == expected, name
