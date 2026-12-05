"""Several joined clusters from one parent, sharing read-only memory by fork.

Each cluster is the same service as `python -m serving_sim serve`: its own process, port, CPU affinity, clock and
output. The parent imports the simulator, vLLM, torch and the HTTP stack once, freezes its objects for the
garbage collector and forks one child per cluster, so imported module code and data stay shared (copy-on-write)
instead of being loaded once per cluster. The parent creates no engine and no thread before forking.

    python -m serving_sim serve-many SPEC.json

SPEC is a JSON list; each item holds the `serve` options of one cluster: out, port, cpus (list of logical CPU ids),
trace_catalog, and optionally topology, v0, k, warmup [K, UNTIL], prompt_source, tokenizer_dir, host,
decode_time_scale, tpot_ms, scheduling_policy and continuum_profile.
"""
from __future__ import annotations

import gc
import json
import os
import signal
import sys
from pathlib import Path

# Imported in the parent so every cluster shares them; modules first imported later stay private to a child.
SHARED_MODULES = ('torch', 'transformers', 'fastapi', 'uvicorn', 'vllm.v1.core.sched.scheduler',
                  'vllm.v1.core.sched.async_scheduler', 'vllm.v1.core.kv_cache_manager',
                  'vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.connector',
                  'vllm.distributed.kv_transfer.kv_connector.v1.mooncake.store.worker',
                  'vllm.renderers.hf', 'serving_sim.joined.joined', 'serving_sim.engine.engine_real',
                  'serving_sim.engine.kv_pool.mooncake', 'serving_sim.routers.dynamo')


def run_cluster(spec: dict) -> None:
    """One cluster in this (child) process: the `serve` command's path."""
    import uvicorn
    from serving_sim.joined.joined import create_app
    os.sched_setaffinity(0, set(spec['cpus']))
    warmup = tuple(spec['warmup']) if spec.get('warmup') else None
    tokenizer_dir = Path(spec['tokenizer_dir']) if spec.get('tokenizer_dir') else None
    continuum_profile = Path(spec['continuum_profile']) if spec.get('continuum_profile') else None
    uvicorn.run(create_app(Path(spec['out']), spec.get('topology', '8A'), Path(spec['trace_catalog']),
                           v0=spec.get('v0', 0.), k=spec.get('k', 1.), tokenizer_dir=tokenizer_dir, warmup=warmup,
                           prompt_source=spec.get('prompt_source', 'actual'),
                           decode_time_scale=spec.get('decode_time_scale'), tpot_ms=spec.get('tpot_ms'),
                           scheduling_policy=spec.get('scheduling_policy', 'native'),
                           continuum_profile=continuum_profile),
                host=spec.get('host', '127.0.0.1'), port=spec['port'])


def serve_many(spec_path: Path) -> int:
    import importlib
    specs = json.loads(Path(spec_path).read_text())
    for name in SHARED_MODULES:
        importlib.import_module(name)
    threads = len(os.listdir('/proc/self/task'))
    if threads != 1:
        raise RuntimeError(f'parent has {threads} threads after imports; forking it is unsafe')
    gc.collect()
    gc.freeze()
    children = {}
    for spec in specs:
        pid = os.fork()
        if pid == 0:
            signal.signal(signal.SIGINT, signal.default_int_handler)
            run_cluster(spec)
            os._exit(0)
        children[pid] = spec['port']
        print(f'cluster port={spec["port"]} pid={pid}', flush=True)

    def forward(signum, _frame):
        for pid in children:
            os.kill(pid, signum)
    signal.signal(signal.SIGINT, forward)
    signal.signal(signal.SIGTERM, forward)
    status = 0
    while children:
        pid, code = os.wait()
        children.pop(pid, None)
        status = status or os.waitstatus_to_exitcode(code)
    return status


if __name__ == '__main__':
    raise SystemExit(serve_many(Path(sys.argv[1])))
