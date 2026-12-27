#!/usr/bin/env python3
"""Create the five explicit GPU-method inputs from one reviewed baseline."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import yaml


METHODS = {
    'native': ('native', 'off', False),
    't0': ('thunderagent', 'off', False),
    'c0': ('continuum', 'off', False),
    'tplus': ('thunderagent', 'joint-kv', True),
    'cplus': ('continuum', 'joint-kv', True),
}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def method_baseline(source: dict[str, Any], method: str, *,
                    tool_runtime_overlay: str | None = None,
                    tool_runtime_overlay_sha256: str | None = None) -> dict[str, Any]:
    scheduling, collaboration, enhanced = METHODS[method]
    result = copy.deepcopy(source)
    result['name'] = f"{source['name']}-{method}"
    # Reactive controls have no forecast. Use the same raw storage for all
    # five arms so that enabling GPU feedback does not also switch tiers.
    storage = result.get('environment', {}).get('resources', {}).get('managed_snapshot', {})
    if storage:
        storage.update(private_storage='raw', hot_prefetch_mib=0)
        storage.pop('encoded_placement', None)
    launch = result['inference']['configuration']['serving_sim_launch']
    launch.update(scheduling_policy=scheduling, collaboration_policy=collaboration)
    if collaboration != 'cpu-kv':
        launch.pop('cpu_kv', None)
    if enhanced:
        launch['return_cache'] = launch.get('return_cache') or dict(trigger='tool-finished', budget_mib=4096)
    else:
        launch.pop('return_cache', None)
    signals = result['execution']['clawtune_signals']
    signals.update(gpu_scheduler_bridge=enhanced, gpu_response_forecasts=enhanced,
                   runtime_session_signals=False)
    if bool(tool_runtime_overlay) != bool(tool_runtime_overlay_sha256):
        raise ValueError('Tool runtime overlay path and SHA256 are required together')
    if tool_runtime_overlay:
        if not tool_runtime_overlay.startswith('/'):
            raise ValueError('Tool runtime overlay must be an absolute host path')
        if len(tool_runtime_overlay_sha256 or '') != 64:
            raise ValueError('Tool runtime overlay SHA256 must contain 64 hex characters')
        try:
            int(tool_runtime_overlay_sha256, 16)
        except ValueError as exc:
            raise ValueError('Tool runtime overlay SHA256 must contain 64 hex characters') from exc
        result['execution']['tool_runtime_overlay'] = {
            'path': tool_runtime_overlay,
            'sha256': tool_runtime_overlay_sha256,
        }
    idle = result['mechanisms']['idle_reclaim']
    checkpoint = result['mechanisms']['checkpoint']
    restore = result['mechanisms']['restore']
    if enhanced:
        expected = {
            'idle_reclaim.policy': idle['policy'],
            'idle_reclaim.runtime_checkpoint': idle['runtime_checkpoint'],
            'checkpoint.residency': checkpoint['residency'],
            'restore.prewarm': restore['prewarm'],
        }
        required = {
            'idle_reclaim.policy': 'gpu',
            'idle_reclaim.runtime_checkpoint': 'amortized',
            'checkpoint.residency': 'next-use',
            'restore.prewarm': 'eta',
        }
        if expected != required:
            raise ValueError(f'reviewed baseline no longer has the enhanced CPU policy: {expected}')
    else:
        idle.update(policy='wait', cost_aware=False,
                    runtime_checkpoint='response_pending', order='lru')
        # The managed snapshot store has one supported residency mode.  With
        # the scheduler bridge disabled it receives no GPU next-use deadlines,
        # so this is the supported unknown-next-use/reactive fallback rather
        # than a predictive policy.  LRU still controls idle VM victim choice.
        checkpoint['residency'] = 'next-use'
        restore['prewarm'] = 'off'
        # Keep demand headroom identical when turning off speculation.
        timing = restore.get('timing')
        if timing is not None and timing.get('demand_restore_headroom', True):
            timing.pop('runtime_respect_prewarm', None)
            timing.pop('prewarm_forecast', None)
        else:
            restore.pop('timing', None)
    return result


def screen_workload(source: dict[str, Any], concurrency: int, seconds: float) -> dict[str, Any]:
    result = copy.deepcopy(source)
    result['name'] = f"{source['name']}-screen-c{concurrency}-w{seconds:g}"
    submission = result['submission']
    offsets = submission.get('session_arrival_offsets_seconds')
    if not isinstance(offsets, list) or len(offsets) < concurrency:
        raise ValueError('screening requires at least concurrency explicit frozen arrival offsets')
    submission['concurrency_levels'] = [concurrency]
    submission['session_arrival_offsets_seconds'] = offsets[:concurrency]
    submission['measurement_window_seconds'] = seconds
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--workload', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--screen-concurrency', type=int, default=256)
    parser.add_argument('--screen-seconds', type=float, default=240.)
    parser.add_argument('--tool-runtime-overlay')
    parser.add_argument('--tool-runtime-overlay-sha256')
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(f'refusing to overwrite {args.output}')
    args.output.mkdir(parents=True)
    baseline = yaml.safe_load(args.baseline.read_text(encoding='utf-8'))
    workload = yaml.safe_load(args.workload.read_text(encoding='utf-8'))
    written = {}
    receipts = {}
    for method in METHODS:
        path = args.output / f'baseline-{method}.yaml'
        row = method_baseline(
            baseline, method,
            tool_runtime_overlay=args.tool_runtime_overlay,
            tool_runtime_overlay_sha256=args.tool_runtime_overlay_sha256)
        launch = row['inference']['configuration']['serving_sim_launch']
        receipts[method] = dict(scheduling_policy=launch['scheduling_policy'],
                                private_storage=row.get('environment', {}).get('resources', {}).get(
                                    'managed_snapshot', {}).get('private_storage', 'predictive'),
                                collaboration_policy=launch['collaboration_policy'],
                                return_cache=launch.get('return_cache'),
                                bidirectional_coordination=METHODS[method][2])
        path.write_text(yaml.safe_dump(row, sort_keys=False), encoding='utf-8')
        written[path.name] = digest(path)
    screen = args.output / 'workload-screen.yaml'
    screen.write_text(yaml.safe_dump(screen_workload(
        workload, args.screen_concurrency, args.screen_seconds), sort_keys=False), encoding='utf-8')
    written[screen.name] = digest(screen)
    manifest = {
        'schema_version': 1,
        'source': {'baseline': str(args.baseline.resolve()), 'baseline_sha256': digest(args.baseline),
                   'workload': str(args.workload.resolve()), 'workload_sha256': digest(args.workload)},
        'methods': receipts,
        'screen': {'concurrency': args.screen_concurrency, 'seconds': args.screen_seconds,
                   'arrivals': 'unchanged prefix of frozen Full1280 offsets'},
        'tool_runtime_overlay': (
            {'path': args.tool_runtime_overlay, 'sha256': args.tool_runtime_overlay_sha256}
            if args.tool_runtime_overlay else baseline['execution'].get('tool_runtime_overlay')),
        'files': written,
    }
    (args.output / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
