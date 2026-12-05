"""CPU-only cluster simulation and agent-facing serving."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
from serving_sim.core.paths import DEFAULT_CACHE


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run', help='simulate one configuration on one workload')
    run.add_argument('--topology', default='8A', help='shortcut (8A, 3P5D, 2x8A): the standard deployment, '
                     'engine/topology.py standard(); or a JSON/YAML topology file')
    run.add_argument('--scheduling-policy', choices=['native', 'continuum', 'thunderagent'], default='native',
                     help='GPU scheduling arm; continuum also requires --continuum-profile')
    run.add_argument('--continuum-profile', type=Path,
                     help='calibrated Continuum prefill profile JSON (required for continuum)')
    run.add_argument('--source', type=Path, help='rendered TraceLab source (.npz)')
    run.add_argument('--rate', type=float, help='with --source: open loop, pieces per second (Poisson)')
    run.add_argument('--concurrency', type=int, help='with --source: closed loop of this many sessions')
    run.add_argument('--workload', help='a prepared workload in CACHE/workloads, with its own arrivals')
    run.add_argument('--seed', type=int, default=0, help='arrival and client seed')
    run.add_argument('--stop-s', type=float, help='virtual horizon (open TraceLab 27000 s, closed 3600 s)')
    run.add_argument('--window', type=float, nargs=2, help='measurement window (open TraceLab 5400-19800 s, closed '
                     '1800-3600 s)')
    run.add_argument('--cache', type=Path, default=DEFAULT_CACHE)
    run.add_argument('--out', type=Path, required=True)
    run.add_argument('--extra', type=json.loads, default={}, help='other client fields (JSON)')
    serve = sub.add_parser('serve')
    serve.add_argument('--cores', type=int, default=1, help='logical CPU budget for this one cluster')
    serve.add_argument('--topology', default='8A', help='standard shortcut or JSON/YAML topology file')
    serve.add_argument('--trace-catalog', type=Path, required=True)
    serve.add_argument('--v0', type=float, default=0.)
    serve.add_argument('--k', type=float, default=1.)
    serve.add_argument('--prompt-source', choices=['actual', 'trace'], default='actual',
                       help='actual: tokenize the received messages (GPU twin); trace: the recorded call\'s prepared '
                            'prompt (replay; python -m serving_sim.joined.prompts prepare)')
    serve.add_argument('--scheduling-policy', choices=['native', 'continuum', 'thunderagent'], default='native',
                       help='GPU scheduling arm; continuum also requires --continuum-profile')
    serve.add_argument('--continuum-profile', type=Path,
                       help='calibrated Continuum prefill profile JSON (required for continuum)')
    serve.add_argument('--warmup', type=float, nargs=2, metavar=('K', 'UNTIL'),
                       help='pace K until virtual time UNTIL, then --k (a faster warm-up; exclude it from measurements)')
    serve.add_argument('--decode-time-scale', type=float,
                       help='non-physical: multiply the decode part of each step time (engine_real SWITCHES)')
    serve.add_argument('--tpot-ms', type=float,
                       help='non-physical: decode part of each step = this x mean tokens per decode step '
                            '(engine_real SWITCHES; excludes --decode-time-scale)')
    serve.add_argument('--cpu-refill-mode',
                       choices=['off', 'decode-first', 'decode-admission-first'], default='off')
    serve.add_argument('--cpu-refill-feedback-interval-seconds', type=float, default=1.)
    serve.add_argument('--cpu-refill-activation-floor-utilization', type=float, default=0.)
    serve.add_argument('--cpu-refill-enter-utilization', type=float, default=.90)
    serve.add_argument('--cpu-refill-exit-utilization', type=float, default=.95)
    serve.add_argument('--cpu-refill-enter-samples', type=int, default=2)
    serve.add_argument('--cpu-refill-stale-seconds', type=float, default=3.)
    serve.add_argument('--cpu-refill-throttle-steps', type=int, default=3)
    serve.add_argument('--cpu-refill-release-steps', type=int, default=1)
    serve.add_argument('--tokenizer-dir', type=Path)
    serve.add_argument('--out', type=Path, default=Path('outputs/joined'))
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8000)
    serve.add_argument('--ssl-keyfile')
    serve.add_argument('--ssl-certfile')
    serve.add_argument('--api-key', action='append')
    many = sub.add_parser('serve-many', help='several clusters forked from one parent (joined.many)')
    many.add_argument('spec', type=Path, help='JSON list of per-cluster serve options')
    args = ap.parse_args(argv)
    if args.command == 'run':
        from serving_sim.client.runner import experiment
        experiment(args.topology, args.out, scheduling_policy=args.scheduling_policy,
                   continuum_profile=args.continuum_profile, source=args.source, rate=args.rate,
                   concurrency=args.concurrency, workload=args.workload, seed=args.seed, stop_s=args.stop_s,
                   window=args.window, cache=args.cache, extra=args.extra)
    elif args.command == 'serve-many':
        from serving_sim.joined.many import serve_many
        return serve_many(args.spec)
    else:
        from serving_sim.setup import cpu_budget
        cpu_budget(args.cores)
        import uvicorn
        from serving_sim.joined.joined import create_app
        uvicorn.run(create_app(args.out, args.topology, args.trace_catalog, v0=args.v0, k=args.k,
                               tokenizer_dir=args.tokenizer_dir, api_keys=args.api_key, warmup=args.warmup,
                               prompt_source=args.prompt_source, decode_time_scale=args.decode_time_scale,
                               scheduling_policy=args.scheduling_policy,
                               continuum_profile=args.continuum_profile,
                               tpot_ms=args.tpot_ms, cpu_refill_mode=args.cpu_refill_mode,
                               cpu_refill_feedback_interval_seconds=args.cpu_refill_feedback_interval_seconds,
                               cpu_refill_activation_floor_utilization=args.cpu_refill_activation_floor_utilization,
                               cpu_refill_enter_utilization=args.cpu_refill_enter_utilization,
                               cpu_refill_exit_utilization=args.cpu_refill_exit_utilization,
                               cpu_refill_enter_samples=args.cpu_refill_enter_samples,
                               cpu_refill_stale_seconds=args.cpu_refill_stale_seconds,
                               cpu_refill_throttle_steps=args.cpu_refill_throttle_steps,
                               cpu_refill_release_steps=args.cpu_refill_release_steps), host=args.host, port=args.port,
                    ssl_keyfile=args.ssl_keyfile, ssl_certfile=args.ssl_certfile)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
