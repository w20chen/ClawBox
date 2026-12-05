"""Run native-scheduler simulations and write columnar outputs and explicit configuration."""
import json
import math
import time
from pathlib import Path

from serving_sim.core import tables
from serving_sim.client.client import Sim
from serving_sim.core.paths import DEFAULT_CACHE
from serving_sim.engine.config import load_params
from serving_sim.workload.workload import Workload

def run_config(cfg: dict, workload: Workload, out: Path) -> dict:
    from serving_sim.engine.topology import announce
    announce(cfg)
    start = time.monotonic()
    sim = Sim(cfg, load_params(cfg), workload)
    from serving_sim.core.steplog import StepSpill
    spill_dir = out / '.step-spill'
    if spill_dir.exists():
        raise FileExistsError(f'{spill_dir} is left from another run')
    sim.step_spill = StepSpill(spill_dir)
    sim.run()
    if any(engine.v.reuse_prompt for engine in sim.engines):
        out.mkdir(parents=True, exist_ok=True)
        (out/'prompt-reuse.json').write_text(json.dumps(
            [dict(engine=engine.idx, **engine.v.prompt_reuse_stats()) for engine in sim.engines], indent=2))
    if sim.decode_spans:
        out.mkdir(parents=True, exist_ok=True)
        (out/'decode-span.json').write_text(json.dumps(
            [dict(engine=span.e.idx, **span.stats()) for span in sim.decode_spans], indent=2))
    if any(engine.v.decode_fast.mode != 'off' for engine in sim.engines):
        out.mkdir(parents=True, exist_ok=True)
        (out/'decode-fast.json').write_text(json.dumps(
            [dict(engine=engine.idx, **engine.v.decode_fast.stats()) for engine in sim.engines], indent=2))
    res = sim.results()
    res['stats']['wall_s'] = time.monotonic() - start
    write_results(cfg, res, out, sim.p)
    import shutil
    shutil.rmtree(spill_dir)
    caches = {}
    for engine in sim.engines:
        memo = getattr(engine.sm, 'decode_costs', None)
        if memo is not None:
            row = caches.setdefault(id(memo), dict(engines=[], **memo.stats()))
            row['engines'].append(engine.idx)
    if caches:
        (out/'step-runtime.json').write_text(json.dumps(dict(caches=list(caches.values())), indent=2))
    if cfg.get('kv_pool') == 'mooncake':
        from serving_sim.engine.kv_pool.lookup_loops import runtime_info, runtime_source, runtime_helper_source
        (out/'lookup-runtime.json').write_text(json.dumps(runtime_info(), indent=2))
        (out/'lookup-source.py').write_text(runtime_source())
        (out/'lookup-helpers.py').write_text(runtime_helper_source())
    return res


def write_results(cfg: dict, res: dict, out: Path, params: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for name in ('calls', 'tasks'):
        tables.save(res[name], out / f'{name}.npz')
    for name, frame in res['frames'].items():
        tables.save(frame, out / f'{name}.npz')
    if 'request_signals' in res:
        (out/'request_signals.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in res['request_signals']))
    (out/'stats.json').write_text(json.dumps(res['stats'], indent=2))
    (out/'config.json').write_text(json.dumps(dict(cfg=cfg, params=params), indent=2))
    (out/'validity.json').write_text(json.dumps(cfg['validity'], indent=2))


def experiment(topology: str, out: Path, *, scheduling_policy: str = 'native',
               continuum_profile: Path | None = None, source: Path | None = None,
               rate: float | None = None, concurrency: int | None = None, workload: str | None = None, seed: int = 0,
               stop_s: float | None = None, window: tuple[float, float] | None = None, cache: Path = DEFAULT_CACHE,
               extra: dict | None = None) -> dict:
    """One configuration on one workload, written to `out` with summary.json (serving_sim.metrics.run_row over the
    measurement window). The workload is a TraceLab source in open loop (`rate`) or closed loop (`concurrency`),
    or a prepared workload with its own arrivals. `scheduling_policy` selects the comparable GPU arm.
    `extra` key exclude_timingless_sessions (default True) keeps
    TraceLab sessions without call timings out of the workload (tracelab_trace.kept_pieces)."""
    from serving_sim import metrics
    from serving_sim.engine.topology import configure, read, standard
    from serving_sim.workload import tracelab_replay
    spec = read(Path(topology)) if Path(topology).is_file() else standard(topology)
    open_client = dict(concurrency=10**6, replacements=False, client_timeout=True, client_timeout_s=3600.,
                       kv_census_s=0., request_signals=False, arrival='poisson', seed=seed)
    if (source is None) == (workload is None) or (source is not None and (rate is None) == (concurrency is None)):
        raise ValueError('give --source with --rate or --concurrency, or --workload')
    timingless = (extra or {}).get('exclude_timingless_sessions', True)   # tracelab_trace.kept_pieces
    if source is not None and rate is not None:
        stop_s = stop_s or 27000.
        window = window or (5400., 19800.)
        client = open_client
        wl = tracelab_replay.open_loop(source, rate, seed, stop_s, timingless)
    elif source is not None:
        stop_s = stop_s or 3600.
        window = window or (1800., 3600.)
        client = dict(open_client, concurrency=concurrency, client_timeout=False, arrival='allatonce')
        wl = tracelab_replay.closed_pool(source, seed, concurrency, timingless)
    else:
        meta = json.loads((cache / 'workloads' / f'{workload}_workload.json').read_text())
        schedules = set(meta['tasks'][0]['manifest'])
        arrival = 'poisson' if 'poisson' in schedules else schedules.pop()
        client = dict(open_client, workload=workload, arrival=arrival, **meta.get('client_defaults', {}))
        wl = Workload.load(cache, workload, arrival)
        if window is None:
            span = math.ceil(max(t.arrival_s for t in wl.tasks))
            window = tuple(meta['window']) if 'window' in meta else (span / 4, float(span))
        stop_s = stop_s or float(meta.get('stop_s', window[1] + 1800.))
    cfg = configure(spec, **{**client, 'stop_s': stop_s, **(extra or {})})
    from serving_sim.policies.config import configure_policy
    configure_policy(cfg, scheduling_policy, continuum_profile)
    cfg.update(source=None if source is None else str(source), offered_rate=rate,
               timingless_excluded=wl.timingless_excluded)
    res = run_config(cfg, wl, out)
    summary = dict(window=list(window), **metrics.run_row(out, tuple(window), gpus=len(cfg['layout'])),
                   preemptions=res['stats']['preemptions'], wall_s=res['stats']['wall_s'])
    (out / 'summary.json').write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary), flush=True)
    return summary

