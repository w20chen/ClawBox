#!/usr/bin/env python3
"""Summarize bounded GPU-method runs using their explicit measurement window."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
from typing import Any, Iterable


WINDOW_EVENTS = {
    'tool_completed': 'tools',
    'model_response_ready': 'turns',
    'session_complete': 'sessions_completed',
    'session_failed': 'sessions_failed',
    'tool_admission_failed': 'tool_admission_failures',
}
VM_EVENTS = (
    'sandbox_created', 'sandbox_paused', 'sandbox_restored', 'sandbox_destroyed',
)
SIGNAL_EVENTS = {
    'gpu_scheduler_signal': 'accepted',
    'gpu_scheduler_signal_dropped': 'dropped',
    'gpu_scheduler_signal_failed': 'failed',
}


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = fraction * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def json_lines(path: Path) -> Iterable[dict[str, Any]]:
    with path.open(encoding='utf-8') as stream:
        for number, line in enumerate(stream, 1):
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f'invalid JSON at {path}:{number}: {exc}') from exc
            if isinstance(value, dict):
                yield value


def unique_file(root: Path, pattern: str) -> Path:
    matches = list(root.glob(pattern))
    if len(matches) != 1:
        raise ValueError(f'expected exactly one {pattern} under {root}, found {len(matches)}')
    return matches[0]


def event_time(row: dict[str, Any]) -> float | None:
    value = row.get('monotonic_time_ns')
    if isinstance(value, int):
        return value / 1_000_000_000
    if isinstance(value, str) and value.isdigit():
        return int(value) / 1_000_000_000
    return None


def signal_summary(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    outcomes: Counter[str] = Counter()
    types: Counter[str] = Counter()
    drop_reasons: Counter[str] = Counter()
    delivery: list[float] = []
    client_timing: dict[str, list[float]] = {
        'loop_queue_seconds': [],
        'program_lock_wait_seconds': [],
        'http_seconds': [],
    }
    for row in rows:
        outcome = SIGNAL_EVENTS.get(str(row.get('event')))
        if outcome is None:
            continue
        outcomes[outcome] += 1
        types[f"{outcome}:{row.get('signal') or 'unknown'}"] += 1
        if outcome == 'dropped':
            drop_reasons[str(row.get('reason') or 'unknown')] += 1
        value = row.get('delivery_seconds')
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            delivery.append(float(value))
        timing = row.get('client_timing')
        if isinstance(timing, dict):
            for name, values in client_timing.items():
                value = timing.get(name)
                if isinstance(value, (int, float)) and math.isfinite(float(value)):
                    values.append(float(value))
    return {
        'outcomes': dict(sorted(outcomes.items())),
        'types': dict(sorted(types.items())),
        'drop_reasons': dict(sorted(drop_reasons.items())),
        'delivery_seconds': {
            'count': len(delivery),
            'p50': percentile(delivery, .50),
            'p90': percentile(delivery, .90),
            'p99': percentile(delivery, .99),
            'max': max(delivery) if delivery else None,
        },
        'client_timing_seconds': {
            name: {
                'count': len(values),
                'p50': percentile(values, .50),
                'p90': percentile(values, .90),
                'p99': percentile(values, .99),
                'max': max(values) if values else None,
            }
            for name, values in client_timing.items()
        },
    }


def summarize(method: str, run: Path) -> dict[str, Any]:
    events_path = unique_file(run, 'attempts/*/*/events/*.jsonl')
    rows = list(json_lines(events_path))
    opened = [row for row in rows if row.get('event') == 'measurement_window_open']
    closed = [row for row in rows if row.get('event') == 'measurement_window_closed']
    if len(opened) != 1 or len(closed) != 1:
        raise ValueError(f'{run} needs one complete measurement window')
    start = float(opened[0]['origin_monotonic_s'])
    end = float(closed[0]['observed_end_monotonic_s'])
    duration = float(closed[0]['actual_observed_seconds'])
    if duration <= 0 or abs((end - start) - duration) > .01:
        raise ValueError(f'{run} has inconsistent measurement window')
    window = [row for row in rows
              if (stamp := event_time(row)) is not None and start <= stamp <= end]
    counts: Counter[str] = Counter()
    for row in window:
        label = WINDOW_EVENTS.get(str(row.get('event')))
        if label:
            counts[label] += 1
    vm_operations = {
        event: sum(1 for row in window if row.get('event') == event)
        for event in VM_EVENTS
    }
    overlay_times = [float(row['service_seconds']) for row in rows
                     if row.get('event') == 'tool_runtime_overlay_installed'
                     and isinstance(row.get('service_seconds'), (int, float))]
    state = json.loads((run / 'run-state.json').read_text(encoding='utf-8'))
    arms = list((state.get('arms') or {}).values())
    if len(arms) != 1:
        raise ValueError(f'{run} does not contain exactly one arm')
    arm = arms[0]
    scheduler_files = sorted(run.glob('attempts/*/*/gpu-service/clusters/*/output/scheduler-signals.jsonl'))
    gpu_signals = Counter()
    gpu_programs: set[str] = set()
    for path in scheduler_files:
        for row in json_lines(path):
            gpu_signals[str(row.get('event') or 'unknown')] += 1
            if row.get('program_id') is not None:
                gpu_programs.add(str(row['program_id']))
    failure_rows = [row for row in rows if row.get('event') == 'arm_failed']
    return {
        'method': method,
        'run': str(run.resolve()),
        'status': arm.get('status'),
        'cleanup_verified': arm.get('cleanup_verified'),
        'terminal_failure': failure_rows[-1].get('error') if failure_rows else None,
        'window': {
            'seconds': duration,
            'reason': closed[0].get('reason'),
            'cutoff_reached': closed[0].get('cutoff_reached'),
            'all_futures_terminal': closed[0].get('all_futures_terminal'),
        },
        'window_counts': dict(sorted(counts.items())),
        'throughput': {
            'tools_per_second': counts['tools'] / duration,
            'turns_per_second': counts['turns'] / duration,
        },
        'vm_operations_in_window': vm_operations,
        'host_scheduler_signals_in_window': signal_summary(window),
        'host_scheduler_signals_total': signal_summary(rows),
        'gpu_scheduler_signals': {
            'files': len(scheduler_files),
            'events': dict(sorted(gpu_signals.items())),
            'programs': len(gpu_programs),
        },
        'tool_runtime_overlay': {
            'installs': sum(1 for row in rows if row.get('event') == 'tool_runtime_overlay_installed'),
            'service_seconds_p50': percentile(overlay_times, .50),
            'service_seconds_p90': percentile(overlay_times, .90),
            'service_seconds_max': max(overlay_times) if overlay_times else None,
        },
    }


def parse_run(value: str) -> tuple[str, Path]:
    method, separator, path = value.partition('=')
    if not separator or not method or not path:
        raise argparse.ArgumentTypeError('--run must be METHOD=/absolute/run/path')
    return method, Path(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='append', type=parse_run, required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    methods = [summarize(method, path) for method, path in args.run]
    comparisons = []
    by_name = {row['method']: row for row in methods}
    for baseline, enhanced in (('t0', 'tplus'), ('c0', 'cplus')):
        if baseline not in by_name or enhanced not in by_name:
            continue
        differences = {}
        for metric in ('tools_per_second', 'turns_per_second'):
            left = by_name[baseline]['throughput'][metric]
            right = by_name[enhanced]['throughput'][metric]
            differences[metric] = {
                'absolute': right - left,
                'percent': (right / left - 1) * 100 if left else None,
            }
        comparisons.append({'baseline': baseline, 'enhanced': enhanced,
                            'differences': differences})
    result = {'schema_version': 1, 'methods': methods, 'comparisons': comparisons}
    rendered = json.dumps(result, indent=2) + '\n'
    if args.output:
        if args.output.exists():
            raise FileExistsError(f'refusing to overwrite {args.output}')
        args.output.write_text(rendered, encoding='utf-8')
    print(rendered, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
