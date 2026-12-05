"""Measure offline replay throughput on a fixed logical-CPU budget.

Each worker replays the same real workload as an independent cluster. Workers
pause at the warmup boundary, start together, and pause again before results are
assembled or written. The common wall interval includes the slowest worker and
coordinator overhead; it is not a sum of independently chosen QPS intervals.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import multiprocessing as mp
import os
import resource
import subprocess
import sys
import time
from multiprocessing.connection import Connection, wait
from multiprocessing import resource_tracker
from typing import Callable
from pathlib import Path


def _completed(sim) -> int:
    return sum(r.finish is not None and not r.aborted and not r.rejected
               for session in sim.sessions for r in session.calls)


def _state_memory(sim) -> dict:
    """Estimate retained Python containers without walking every prefix integer.

    Lists shared by calls, PD legs and workload cache are counted once. Scalar
    payload sizes and row sizes are upper estimates (scalars may be shared
    between distinct slices); native/allocator memory remains
    in the separately measured process RSS/PSS.
    """
    storage = {}
    def retain(value, owner: str) -> None:
        if value is None:
            return
        key = id(value)
        if key not in storage:
            if hasattr(value, 'nbytes'):
                size = int(value.nbytes)
            else:
                size = sys.getsizeof(value) + len(value)*sys.getsizeof((1 << 64)-1)
            storage[key] = dict(values=len(value), estimated_upper_bytes=size, owners=set())
        storage[key]['owners'].add(owner)
    calls = [r for session in sim.sessions for r in session.calls]
    for call in calls:
        state = 'terminal' if call.finish is not None or call.aborted or call.rejected else 'active'
        retain(call.pkeys, f'call_pkeys_{state}')
        retain(call.pk, f'call_pk_{state}')
        if call.p_req is not None:
            retain(call.p_req.pkeys, f'pd_pkeys_{state}')
            retain(call.p_req.pk, f'pd_pk_{state}')
    for value in sim.wl._cache.values():
        retain(value[0], 'workload_cache')
    groups = {}
    for item in storage.values():
        owners = ','.join(sorted(item['owners']))
        group = groups.setdefault(owners, dict(containers=0, values=0, estimated_upper_bytes=0))
        group['containers'] += 1
        group['values'] += item['values']
        group['estimated_upper_bytes'] += item['estimated_upper_bytes']
    steps = []
    for engine in sim.engines:
        log = engine.steps_log
        steps.append(dict(engine=engine.idx, rows=len(log), estimated_upper_bytes=log.nbytes(),
                          scheduler_requests=len(engine.v.sched.requests)))
    return dict(calls=len(calls), terminal_calls=sum(r.finish is not None or r.aborted or r.rejected for r in calls),
                workload_cache_entries=len(sim.wl._cache), unique_key_containers=len(storage),
                key_element_references=sum(x['values'] for x in storage.values()),
                estimated_key_upper_bytes=sum(x['estimated_upper_bytes'] for x in storage.values()),
                key_owners=groups, steps=steps)


def _worker(connection: Connection, args: argparse.Namespace, cpu: int, out: Path) -> None:
    os.sched_setaffinity(0, {cpu})
    with (out / 'console.log').open('w') as log:
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
    from serving_sim.client import runner
    sim_type = runner.Sim
    original_event, original_run = sim_type.process_event, sim_type.run
    original_init = sim_type.__init__
    sim_ref = None
    boundaries = sorted({x for x in (3600., 5400., args.warmup_s) if 0 < x < args.stop_s})
    def snapshot(label: str, sim) -> None:
        if args.memory_profile:
            record = dict(label=label, wall=time.monotonic(), virtual_s=sim.t,
                          memory=_memory(os.getpid()), state=_state_memory(sim))
            with (out/'state-memory.jsonl').open('a') as file:
                file.write(json.dumps(record)+'\n')
    def init(self, *a, **k):
        nonlocal sim_ref
        original_init(self, *a, **k)
        if args.memory_profile:
            sim_ref = self
            snapshot('initialized', self)
    sim_type.__init__ = init
    if args.memory_profile:
        original_results, original_write = sim_type.results, runner.write_results
        def results(self):
            value = original_results(self)
            snapshot('results_assembled', self)
            return value
        def write(*a, **k):
            value = original_write(*a, **k)
            snapshot('results_written', sim_ref)
            return value
        sim_type.results, runner.write_results = results, write
    started = None
    initial_completed = 0
    before = {}

    def process_event(self, t, kind, obj):
        nonlocal started, initial_completed, before
        if args.memory_profile:
            while boundaries and t >= boundaries[0]:
                snapshot(f'before_event_{boundaries.pop(0):g}', self)
        if started is None and t >= args.warmup_s:
            initial_completed = _completed(self)
            before = self.kv_pool.stats() if hasattr(self, 'kv_pool') else {}
            connection.send(dict(stage='ready', completed=initial_completed))
            command = connection.recv()
            if command != 'start':
                raise RuntimeError(f'expected start, got {command!r}')
            started = (time.monotonic(), time.process_time())
        return original_event(self, t, kind, obj)

    def run(self):
        result = original_run(self)
        ended = (time.monotonic(), time.process_time())
        snapshot('measurement_end', self)
        if started is None or self.t != args.stop_s:
            raise RuntimeError(f'run did not cover the requested measurement interval: t={self.t}')
        report = dict(stage='done', cpu=cpu, completed=_completed(self)-initial_completed,
                      wall_s=ended[0]-started[0], cpu_s=ended[1]-started[1],
                      peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                      pool_before=before,
                      pool_after=self.kv_pool.stats() if hasattr(self, 'kv_pool') else {})
        connection.send(report)
        command = connection.recv()
        if command != 'write':
            raise RuntimeError(f'expected write, got {command!r}')
        return result

    sim_type.process_event, sim_type.run = process_event, run
    runner.experiment(args.topology, out, source=args.source, rate=args.rate, seed=args.seed,
                      stop_s=args.stop_s, window=(args.warmup_s, args.stop_s))
    connection.send(dict(stage='written', peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))
    command = connection.recv()
    if command != 'exit':
        raise RuntimeError(f'expected exit, got {command!r}')
    connection.close()


def _collect(connections: list[Connection], stage: str, sample: Callable[[str], None] | None = None) -> list[dict]:
    pending = dict(enumerate(connections))
    reports = {}
    next_sample = time.monotonic()
    while pending:
        if sample is not None and time.monotonic() >= next_sample:
            sample(stage)
            next_sample = time.monotonic()+1.
        for connection in wait(list(pending.values()), timeout=max(0., next_sample-time.monotonic()) if sample else None):
            index = next(i for i, c in pending.items() if c is connection)
            report = connection.recv()  # EOF propagates a failed worker; no partial throughput result.
            if report['stage'] != stage:
                raise RuntimeError(f'worker {index}: expected {stage}, got {report["stage"]}')
            reports[index] = report
            del pending[index]
            print(f'{stage}: {len(reports)}/{len(connections)}', flush=True)
    if sample is not None:
        sample(stage+'_complete')
    return [reports[i] for i in range(len(connections))]


def _memory(pid: int) -> dict:
    wanted = {'Rss:', 'Pss:', 'Private_Dirty:', 'Private_Clean:', 'Shared_Clean:', 'Shared_Dirty:'}
    with Path(f'/proc/{pid}/smaps_rollup').open() as file:
        record = {parts[0][:-1].lower() + '_kib': int(parts[1])
                  for line in file if (parts := line.split())[0] in wanted}
    for line in Path(f'/proc/{pid}/status').read_text().splitlines():
        if line.startswith('VmSwap:'):
            record['swap_kib'] = int(line.split()[1])
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--cores', type=int, required=True, help='one replay worker per logical CPU; coordinator shares this budget')
    parser.add_argument('--topology', default='8A')
    parser.add_argument('--rate', type=float, default=.0298)
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--memory-profile', action='store_true', help='diagnostic container snapshots and 1 s PSS sampling; not a clean QPS measurement')
    parser.add_argument('--source-metadata', type=Path,
                        help='host Git record (source_root, commit, source_patch) for a container without Git')
    parser.add_argument('--warmup-s', type=float, default=1800.)
    parser.add_argument('--stop-s', type=float, default=3600.)
    args = parser.parse_args(argv)
    available = sorted(os.sched_getaffinity(0))
    if not 1 <= args.cores <= len(available):
        parser.error('--cores must fit the available logical-CPU affinity')
    if not 0 <= args.warmup_s < args.stop_s:
        parser.error('require 0 <= warmup-s < stop-s')
    args.source = args.source.resolve(strict=True)
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    cpus = available[-args.cores:]
    os.sched_setaffinity(0, cpus)
    os.environ.update(PYTHONHASHSEED='0', OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1',
                      CUDA_VISIBLE_DEVICES='', HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
    os.environ.setdefault('FLASHINFER_WORKSPACE_BASE', '/tmp/sim-profiling-flashinfer')
    root = Path(__file__).resolve().parents[1]
    if args.source_metadata is None:
        commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
        source_patch = subprocess.check_output(['git', 'diff', '--', 'serving_sim', 'tests'], cwd=root, text=True)
    else:
        metadata = json.loads(args.source_metadata.read_text())
        if metadata['source_root'] != str(root):
            raise ValueError('host Git record belongs to another source directory')
        commit, source_patch = metadata['commit'], metadata['source_patch']
    (args.out/'source.patch').write_text(source_patch)
    (args.out/'benchmark-source.py').write_bytes(Path(__file__).read_bytes())
    config = dict(source=str(args.source), source_root=str(root), cpus=cpus, topology=args.topology,
                  rate=args.rate, seed=args.seed, warmup_s=args.warmup_s,
                  stop_s=args.stop_s, cores=args.cores, memory_profile=args.memory_profile,
                  decode_fast=os.environ.get('SERVING_SIM_DECODE_FAST', 'on'),
                  decode_span=os.environ.get('SERVING_SIM_DECODE_SPAN', os.environ.get('SERVING_SIM_DECODE_FAST', 'on')),
                  prompt_reuse=os.environ.get('SERVING_SIM_PROMPT_REUSE', 'on' if os.environ.get('SERVING_SIM_DECODE_FAST', 'on') == 'on' else 'off'),
                  commit=commit,
                  versions={name: importlib.metadata.version(name) for name in ('vllm', 'torch', 'numpy')})
    (args.out/'benchmark-config.json').write_text(json.dumps(config, indent=2))
    context = mp.get_context('spawn')
    children, connections = [], []
    launched = time.monotonic()
    peak_sample = None
    def owned_memory() -> list[dict]:
        pids = [p.pid for p in children]+[os.getpid()]
        tracker = resource_tracker._resource_tracker._pid
        if tracker is not None:
            pids.append(tracker)
        return [dict(pid=pid, **_memory(pid)) for pid in pids]
    def sample(stage: str) -> None:
        nonlocal peak_sample
        memory = owned_memory()
        record = dict(stage=stage, wall=time.monotonic(), processes=memory,
                      total_pss_kib=sum(m['pss_kib'] for m in memory))
        if peak_sample is None or record['total_pss_kib'] > peak_sample['total_pss_kib']:
            peak_sample = record
        with (args.out/'group-memory.jsonl').open('a') as file:
            file.write(json.dumps(record)+'\n')
        available = next(int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:'))
        if (record['total_pss_kib'] > 14*1024**2 or available < 4*1024**2
                or any(m['swap_kib'] for m in memory)):
            raise RuntimeError('memory-profile exceeded the planned group/system memory budget')
    observer = sample if args.memory_profile else None
    try:
        for index, cpu in enumerate(cpus):
            out = args.out / f'worker-{index}'
            out.mkdir()
            parent, child = context.Pipe()
            process = context.Process(target=_worker, args=(child, args, cpu, out))
            process.start()
            child.close()
            children.append(process)
            connections.append(parent)
        _collect(connections, 'ready', observer)
        warmup_wall = time.monotonic()-launched
        started = time.monotonic()
        for connection in connections:
            connection.send('start')
        reports = _collect(connections, 'done', observer)
        ended = time.monotonic()
        memory = owned_memory()
        for connection in connections:
            connection.send('write')
        final_reports = _collect(connections, 'written', observer)
        final_memory = owned_memory()
        for connection in connections:
            connection.send('exit')
        for process in children:
            process.join()
            if process.exitcode:
                raise RuntimeError(f'worker exited with {process.exitcode}')
        completed = sum(r['completed'] for r in reports)
        measured_wall = ended-started
        summary = dict(cores=args.cores, completed=completed, wall_s=measured_wall,
                       memory_profile=args.memory_profile, timing_use='diagnostic_only' if args.memory_profile else 'clean',
                       qps=completed/measured_wall, qps_per_core=completed/measured_wall/args.cores,
                       projected_80_core_qps=completed/measured_wall*80/args.cores,
                       projection_note='Linear extrapolation; not measured on 80 logical cores.',
                       warmup_wall_s=warmup_wall, finalization_wall_s=time.monotonic()-ended,
                       end_memory_including_coordinator=memory, final_memory=final_memory,
                       sampled_peak_memory=peak_sample, worker_finalization=final_reports,
                       end_total_pss_kib=sum(m['pss_kib'] for m in memory), workers=reports)
        (args.out/'benchmark.json').write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary), flush=True)
    finally:
        for connection in connections:
            connection.close()
        for process in children:
            if process.is_alive():
                process.terminate()
            process.join()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
