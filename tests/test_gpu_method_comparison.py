from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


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


def test_screen_uses_exact_frozen_arrival_prefix():
    source = {'name': 'full', 'submission': {
        'concurrency_levels': [1280], 'session_arrival_offsets_seconds': list(range(1280)),
        'measurement_window_seconds': None}}
    result = methods.screen_workload(deepcopy(source), 256, 240.)
    assert result['submission']['concurrency_levels'] == [256]
    assert result['submission']['session_arrival_offsets_seconds'] == list(range(256))
    assert result['submission']['measurement_window_seconds'] == 240.
    assert source['submission']['concurrency_levels'] == [1280]
