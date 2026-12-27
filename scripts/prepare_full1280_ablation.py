"""Derive one auditable control from the prepared, shared-SSD Paper12 input pair."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path

import yaml

from clawbox.experiments.configuration import (
    BaselineConfig, WorkloadConfig, compile_configuration, resolved_documents,
)


REFERENCE = {'full': None, 'naive': 'full'}


def derive(baseline, workload, variant, seconds):
    if variant not in REFERENCE or seconds not in (900, 3600):
        raise ValueError('unknown control or window')
    b, w = copy.deepcopy(baseline), copy.deepcopy(workload)
    sub = w['submission']
    offsets = sub['session_arrival_offsets_seconds']
    if (sub['concurrency_levels'] != [1280] or sub.get('max_active_sessions') is not None
            or len(offsets) != 1280 or offsets != sorted(offsets)
            or offsets[0] != 0 or offsets[-1] >= seconds):
        raise ValueError('expected 1280 explicit arrivals within the window and no active-session cap')
    resources = b['environment']['resources']
    storage = resources['managed_snapshot']
    mechanisms = b['mechanisms']
    launch = b['inference']['configuration']['serving_sim_launch']
    signals = b['execution']['clawtune_signals']
    if (launch['topology'] != '6A' or launch['cluster_count'] != 2
            or launch['scheduling_policy'] != 'thunderagent' or launch['collaboration_policy'] != 'cpu-kv'
            or not signals['gpu_response_forecasts'] or not signals['gpu_scheduler_bridge']
            or resources.get('snapshot_scheduling_storage') or b.get('peer_storage')
            or mechanisms['idle_reclaim']['policy'] != 'gpu'
            or mechanisms['checkpoint']['storage'] != 'tiered'
            or mechanisms['restore']['prewarm'] != 'eta' or not mechanisms['restore']['timing']
            or launch.get('decode_time_scale') is not None or launch.get('tpot_ms') is not None
            or b['inference']['configuration']['time_scale'] != 1
            or not launch.get('cpu_kv', {}).get('reorder_kv')
            or storage['private_storage'] != 'predictive'
            or storage.get('encoded_placement', 'next-use') != 'next-use'
            or not storage['restore_fault_history']):
        raise ValueError('expected shared-SSD Paper12 with predictive placement and native 2 x 6A CPU-KV')
    sub['measurement_window_seconds'] = float(seconds)
    if variant == 'naive':
        # The same arrival schedule, physical budgets, Tool predictions,
        # monitoring and admission policy apply to the resident control.
        mechanisms['idle_reclaim'].update(policy='off', runtime_checkpoint='always',
                                          cost_aware=False, order='lru')
        mechanisms['admission'].update(restore_growth_margin_mib=None, reuse_paused_capacity=False)
        mechanisms['restore'].update(prewarm='off', timing=None)
        storage.update(private_storage='raw', restore_fault_history=False, hot_prefetch_mib=0)
        launch.update(scheduling_policy='native', collaboration_policy='off')
        launch.pop('cpu_kv')
        signals.update(gpu_scheduler_bridge=False, pytest_eta_smoothing=False,
                       gpu_response_forecasts=False)
    compile_configuration(BaselineConfig.model_validate(b), WorkloadConfig.model_validate(w))
    return b, w


def generate(baseline, workload, variant, seconds, output):
    b, w = resolved_documents(baseline, workload)
    candidate, tasks = derive(b, w, variant, seconds)
    output.mkdir(parents=True, exist_ok=False)
    hashes = {}
    for name, data in [('baseline.yaml', candidate), ('workload.yaml', tasks)]:
        content = yaml.safe_dump(data, sort_keys=False).encode()
        (output/name).write_bytes(content)
        hashes[name] = hashlib.sha256(content).hexdigest()
    receipt = dict(variant=variant, comparison=REFERENCE[variant], window_seconds=seconds,
                   source_sha256={name: hashlib.sha256(path.read_bytes()).hexdigest()
                                  for name, path in [('baseline', baseline), ('workload', workload)]},
                   generated_sha256=hashes)
    (output/'ablation.json').write_text(json.dumps(receipt, indent=2)+'\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--workload', type=Path, required=True)
    parser.add_argument('--variant', choices=REFERENCE, required=True)
    parser.add_argument('--seconds', type=int, choices=(900, 3600), default=900)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    generate(args.baseline, args.workload, args.variant, args.seconds, args.output)


if __name__ == '__main__':
    main()
