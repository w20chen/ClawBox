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


# The named comparison isolates the change. In particular, prewarming and page
# prefetch are different operations and must not be switched off together.
REFERENCE = {
    'full': None,
    'resident': 'full',
    'no-cpu-feedback': 'full',
    'cold': 'full',
    'warm-target': 'full',
    'demand': 'cold',
    'prefetch': 'cold',
    'prefetch-small': 'cold',
    'cold-no-history': 'cold',
    'encode-ssd': 'cold-no-history',
    'predictive': 'encode-ssd',
}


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
            or storage['private_storage'] != 'tool_warm' or storage['hot_prefetch_mib']
            or storage.get('tool_warm_target_mib') is not None
            or not storage['restore_fault_history'] or storage.get('tool_return_history')):
        raise ValueError('expected shared-SSD Paper12 with tiered Tool snapshots and 2 x 6A CPU-KV')
    sub['measurement_window_seconds'] = float(seconds)
    if variant == 'warm-target':
        storage['tool_warm_target_mib'] = 128
    elif variant == 'no-cpu-feedback':
        # Keep GPU -> CPU response forecasts and therefore the same swap policy.
        launch['collaboration_policy'] = 'off'
        launch.pop('cpu_kv', None)
        signals.update(gpu_scheduler_bridge=False, pytest_eta_smoothing=False)
    elif variant != 'full':
        storage['private_storage'] = 'raw'
        if variant == 'resident':
            mechanisms['idle_reclaim'].update(policy='off', runtime_checkpoint='always',
                                              cost_aware=False, order='lru')
            mechanisms['admission'].update(restore_growth_margin_mib=None, reuse_paused_capacity=False)
            mechanisms['restore'].update(prewarm='off', timing=None)
            storage['restore_fault_history'] = False
        elif variant == 'demand':
            mechanisms['restore']['prewarm'] = 'off'
            mechanisms['restore']['timing']['runtime_respect_prewarm'] = False
        elif variant in ('prefetch', 'prefetch-small'):
            storage['hot_prefetch_mib'] = 4 if variant == 'prefetch' else 1
        elif variant in ('cold-no-history', 'encode-ssd', 'predictive'):
            storage['restore_fault_history'] = False
            if variant != 'cold-no-history':
                storage['private_storage'] = 'predictive'
            if variant == 'encode-ssd':
                storage['encoded_placement'] = 'ssd'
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
