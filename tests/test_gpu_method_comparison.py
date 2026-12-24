from copy import deepcopy
import json
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import yaml

from clawbox.experiments.configuration import BaselineConfig, WorkloadConfig, compile_configuration


path = Path(__file__).parents[1] / 'scripts' / 'prepare_gpu_method_comparison.py'
spec = spec_from_file_location('gpu_methods', path)
methods = module_from_spec(spec)
spec.loader.exec_module(methods)


def baseline():
    return {
        'name': 'base',
        'inference': {'configuration': {'serving_sim_launch': {
            'scheduling_policy': 'native', 'collaboration_policy': 'off'}}},
        'execution': {'clawtune_signals': {'runtime_session_signals': False}},
        'mechanisms': {
            'idle_reclaim': {'policy': 'gpu', 'runtime_checkpoint': 'amortized', 'order': 'lru'},
            'checkpoint': {'residency': 'next-use'},
            'restore': {'prewarm': 'eta'},
        },
    }


def test_five_methods_do_not_inherit_paper12_cpu_kv_options():
    root = path.parents[1] / 'configs/experiments/full1280/paper12'
    source = yaml.safe_load((root / 'baseline.yaml').read_text(encoding='utf-8'))
    source['environment']['resources']['managed_snapshot']['private_storage'] = 'raw'
    for name, (_, mode, _) in methods.METHODS.items():
        row = methods.method_baseline(source, name)
        launch = BaselineConfig.model_validate(row).inference.configuration['serving_sim_launch']
        assert launch['collaboration_policy'] == mode
        assert 'cpu_kv' not in launch
    assert source['inference']['configuration']['serving_sim_launch']['cpu_kv']['rank_native_pauses']


def test_reactive_methods_retain_demand_headroom():
    source = baseline()
    source['mechanisms']['restore']['timing'] = dict(
        demand_restore_headroom=True, runtime_respect_prewarm=True)
    for name in ('native', 't0', 'c0'):
        timing = methods.method_baseline(source, name)['mechanisms']['restore']['timing']
        assert timing == {'demand_restore_headroom': True}


def test_comparison_inherits_headroom_default_and_explicit_opt_out():
    source = baseline()
    timing = {'initial_checkpoint_seconds': 2, 'initial_restore_seconds': 3,
              'prewarm_memory_budget_mib': 4096}
    source['mechanisms']['restore']['timing'] = timing
    for name in methods.METHODS:
        assert methods.method_baseline(source, name)['mechanisms']['restore']['timing'] == timing
    timing['demand_restore_headroom'] = False
    for name, (_, _, enhanced) in methods.METHODS.items():
        restore = methods.method_baseline(source, name)['mechanisms']['restore']
        assert restore.get('timing') == (timing if enhanced else None)


def test_five_methods_change_only_declared_coordination_contract():
    source = baseline()
    overlay = '/data/tool-runtime-overlay.tar.gz'
    overlay_sha256 = 'a' * 64
    rows = {name: methods.method_baseline(
        source, name, tool_runtime_overlay=overlay,
        tool_runtime_overlay_sha256=overlay_sha256) for name in methods.METHODS}
    assert source == baseline()
    assert [(rows[name]['inference']['configuration']['serving_sim_launch']['scheduling_policy'],
             rows[name]['inference']['configuration']['serving_sim_launch']['collaboration_policy'])
            for name in rows] == [
        ('native', 'off'), ('thunderagent', 'off'), ('continuum', 'off'),
        ('thunderagent', 'joint-kv'), ('continuum', 'joint-kv')]
    for name in ('native', 't0', 'c0'):
        row = rows[name]
        assert row['mechanisms']['idle_reclaim']['policy'] == 'wait'
        assert row['mechanisms']['idle_reclaim']['runtime_checkpoint'] == 'response_pending'
        assert row['mechanisms']['checkpoint']['residency'] == 'next-use'
        assert row['mechanisms']['restore']['prewarm'] == 'off'
        assert 'timing' not in row['mechanisms']['restore']
        assert row['mechanisms']['idle_reclaim']['cost_aware'] is False
        assert row['execution']['clawtune_signals']['gpu_scheduler_bridge'] is False
        assert row['execution']['clawtune_signals']['gpu_response_forecasts'] is False
    for name in ('tplus', 'cplus'):
        assert rows[name]['mechanisms'] == source['mechanisms']
        assert rows[name]['execution']['clawtune_signals']['gpu_scheduler_bridge'] is True
        assert rows[name]['execution']['clawtune_signals']['gpu_response_forecasts'] is True
    assert {(
        row['execution']['tool_runtime_overlay']['path'],
        row['execution']['tool_runtime_overlay']['sha256']) for row in rows.values()
    } == {(overlay, overlay_sha256)}


def test_tool_runtime_overlay_requires_an_absolute_digest_pinned_pair():
    source = baseline()
    for kwargs in (
        {'tool_runtime_overlay': '/data/overlay.tar.gz'},
        {'tool_runtime_overlay_sha256': 'a' * 64},
        {'tool_runtime_overlay': 'relative.tar.gz',
         'tool_runtime_overlay_sha256': 'a' * 64},
        {'tool_runtime_overlay': '/data/overlay.tar.gz',
         'tool_runtime_overlay_sha256': 'not-a-digest'},
    ):
        try:
            methods.method_baseline(source, 'tplus', **kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f'accepted invalid overlay settings: {kwargs}')


def test_comparison_manifest_records_inherited_overlay(tmp_path, monkeypatch):
    root = path.parents[1] / 'configs/experiments/full1280/kunpeng'
    out = tmp_path / 'comparison'
    monkeypatch.setattr(sys, 'argv', [str(path), '--baseline', str(root / 'baseline.yaml'),
        '--workload', str(root / 'workload.yaml'), '--output', str(out)])
    assert methods.main() == 0
    overlay = json.loads((out / 'manifest.json').read_text())['tool_runtime_overlay']
    assert overlay == yaml.safe_load((root / 'baseline.yaml').read_text())['execution']['tool_runtime_overlay']
    for method in methods.METHODS:
        assert yaml.safe_load((out / f'baseline-{method}.yaml').read_text())['execution']['tool_runtime_overlay'] == overlay


def test_full1280_five_methods_and_one_way_controls_compile():
    root = path.parents[1] / 'configs/experiments/full1280/kunpeng'
    source = yaml.safe_load((root / 'baseline.yaml').read_text(encoding='utf-8'))
    raw = yaml.safe_load((root / 'workload.yaml').read_text(encoding='utf-8'))
    # Inline two cases so compilation never opens the host-only dataset.
    raw['tasks']['cases'] = [
        dict(case_id=name, source='swe_rebench', source_reference=name) for name in ('a', 'b')
    ]
    workload = WorkloadConfig.model_validate(raw)
    for name, (scheduler, mode, enhanced) in methods.METHODS.items():
        row = methods.method_baseline(source, name)
        spec = compile_configuration(BaselineConfig.model_validate(row), workload)
        launch = spec.inference.model_dump(mode='json')['configuration']['serving_sim_launch']
        assert (launch['scheduling_policy'], launch['collaboration_policy']) == (scheduler, mode)
        if enhanced:
            assert launch['return_cache']['trigger'] == 'tool-finished'
            assert launch['return_cache']['budget_mib'] == 4096
        else:
            assert not launch.get('return_cache')
        assert spec.policies[0].consumes_gpu_signals is enhanced
        assert spec.policies[0].snapshot_timing.demand_restore_headroom is True
        assert spec.policies[0].gpu_prewarm == ('eta' if enhanced else 'off')
        if enhanced:
            assert spec.policies[0].snapshot_timing.prewarm_forecast == 'pressure'
        assert spec.execution.clawtune_signals.gpu_scheduler_bridge is enhanced

    for control, mode, forecasts in [('t0', 'joint-kv', False), ('tplus', 'off', True)]:
        row = methods.method_baseline(source, control)
        row['inference']['configuration']['serving_sim_launch']['collaboration_policy'] = mode
        if mode == 'off':
            row['inference']['configuration']['serving_sim_launch'].pop('return_cache')
        row['execution']['clawtune_signals']['gpu_scheduler_bridge'] = mode == 'joint-kv'
        spec = compile_configuration(BaselineConfig.model_validate(row), workload)
        assert spec.policies[0].consumes_gpu_signals is forecasts
        assert spec.execution.clawtune_signals.gpu_scheduler_bridge is not forecasts


def test_screen_uses_exact_frozen_arrival_prefix():
    source = {'name': 'full', 'submission': {
        'concurrency_levels': [1280], 'session_arrival_offsets_seconds': list(range(1280)),
        'measurement_window_seconds': None}}
    result = methods.screen_workload(deepcopy(source), 256, 240.)
    assert result['submission']['concurrency_levels'] == [256]
    assert result['submission']['session_arrival_offsets_seconds'] == list(range(256))
    assert result['submission']['measurement_window_seconds'] == 240.
    assert source['submission']['concurrency_levels'] == [1280]
