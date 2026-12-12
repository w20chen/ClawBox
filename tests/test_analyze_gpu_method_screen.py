import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


path = Path(__file__).parents[1] / 'scripts' / 'analyze_gpu_method_screen.py'
spec = spec_from_file_location('analyze_gpu_method_screen', path)
module = module_from_spec(spec)
spec.loader.exec_module(module)


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


def test_summarize_uses_only_the_explicit_window(tmp_path):
    run = tmp_path / 'run'
    events = run / 'attempts' / 'a' / 'arm' / 'events' / 'events.jsonl'
    rows = [
        {'event': 'tool_completed', 'monotonic_time_ns': 9_000_000_000},
        {'event': 'measurement_window_open', 'monotonic_time_ns': 10_000_000_000,
         'origin_monotonic_s': 10., 'cutoff_monotonic_s': 20.},
        {'event': 'tool_completed', 'monotonic_time_ns': 11_000_000_000},
        {'event': 'tool_completed', 'monotonic_time_ns': 12_000_000_000},
        {'event': 'model_response_ready', 'monotonic_time_ns': 13_000_000_000},
        {'event': 'gpu_scheduler_signal', 'signal': 'tool.finished',
         'delivery_seconds': .2, 'client_timing': {
             'loop_queue_seconds': .01, 'program_lock_wait_seconds': .02,
             'http_seconds': .15,
         }, 'monotonic_time_ns': 14_000_000_000},
        {'event': 'measurement_window_closed', 'monotonic_time_ns': 20_000_000_000,
         'observed_end_monotonic_s': 20., 'actual_observed_seconds': 10.,
         'reason': 'cutoff', 'cutoff_reached': True, 'all_futures_terminal': False},
        {'event': 'tool_completed', 'monotonic_time_ns': 21_000_000_000},
        {'event': 'arm_failed', 'error': 'one future unfinished',
         'monotonic_time_ns': 22_000_000_000},
    ]
    write_jsonl(events, rows)
    scheduler = run / 'attempts' / 'a' / 'arm' / 'gpu-service' / 'clusters' / '000' / 'output' / 'scheduler-signals.jsonl'
    write_jsonl(scheduler, [{'event': 'tool.finished', 'program_id': 'p'}])
    (run / 'run-state.json').write_text(json.dumps({'arms': {'arm': {
        'status': 'failed', 'cleanup_verified': True}}}), encoding='utf-8')

    result = module.summarize('tplus', run)

    assert result['window_counts']['tools'] == 2
    assert result['window_counts']['turns'] == 1
    assert result['throughput']['tools_per_second'] == .2
    assert result['host_scheduler_signals_in_window']['outcomes'] == {'accepted': 1}
    assert result['host_scheduler_signals_in_window']['client_timing_seconds'][
        'http_seconds']['p50'] == .15
    assert result['gpu_scheduler_signals']['events'] == {'tool.finished': 1}
    assert result['terminal_failure'] == 'one future unfinished'
