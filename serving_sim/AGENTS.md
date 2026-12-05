# Set up and operate the CPU-only GPU simulator

Run commands from the repository root. Do not use the research GPU-host setup script.
Do not launch CPU agents, create their environments, collect traces, or download model weights.

## System prerequisites

Linux x86-64, `python3` (bootstrap Python 3.10+), `uv`, git, Cargo/Rust with edition-2024 support,
a C/C++ compiler and a working local Docker daemon. The setup command checks these prerequisites;
it does not install OS packages or change Docker permissions. Python 3.12 is installed/selected by uv.
Allow several GB of disk space for the Python environment and native sources. First setup can take
20–30 minutes; later runs reuse package, source and compiler caches.

## Required sequence

```bash
./sim setup --cores 4
./sim check --cores 4
./sim smoke --cores 4 --out outputs/smoke-4
```

Use a new output directory each time. `setup` installs the locked simulator environment in
`.venv-sim`, fetches pinned tokenizer/processor files, builds the simulator native library and the Dynamo/Mooncake shims,
and runs the native dependency check. It never installs or activates the research `.venv`.
`check` must return `ready:true`, vLLM 0.31.0 and exactly the selected allowed logical CPUs.
`smoke` uses the included **synthetic format-5 protocol example**, not a benchmark trace. It starts
and stops a temporary simulator and ordinary HTTP client, checks call 2→3 and status signals, and
writes `check.json`, server logs, responses and signals. It does not validate model accuracy or QPS.

For different CPU budgets, repeat check/smoke with e.g. 1, 2 and 4. Do not change the simulated GPU
count when changing `--cores`: a budget of 4 CPUs can still simulate topology 8A. This bounds all
subsequent native/Python threads to four allowed CPU ids; it does not promise linear speedup of one
cluster. Build concurrency is capped at min(cores,6); the native Docker compile uses the selected cpuset too.
Initial image construction uses an N-core CPU quota on modern Docker, or the same cpuset with
the legacy builder. It fails rather than silently building unbounded if neither is supported.
The wrapper sets deterministic hash seed, disables CUDA execution and limits OMP/OpenBLAS threads.

## Start the service

```bash
./sim serve --cores 4 --topology 8A --trace-catalog serving_sim/examples/catalog.json --out outputs/service-4
```

The packaged catalog is for protocol checks only. For actual work, supply a GPU-local catalog
mapping opaque trace ids to existing format-5 files; select a recorded agent for multi-agent files.
The CPU sends a GUID, request ID and actual messages/tools. Its first request binds `replay.trace_id`;
optional integer `replay.call_id` seeks, and the next implicit call is selected+1. A duplicate request
ID returns 409 and does not execute again. See README.md in this directory for request examples.
Signals and token output share the listener, TLS and API keys. `--k` controls virtual pacing,
not CPU allocation. Do not use multiple uvicorn workers to pretend one shared cluster scales:
workers would own independent clocks/cache state.

## Agent scheduler comparison

Use `--scheduling-policy native`, `continuum` or `thunderagent` for both `run` and `serve`. Continuum additionally
requires `--continuum-profile FILE`; use the bundled `serving_sim/params/continuum/qwen36-r2-sim-prefill.json` only
with the frozen qwen36-r2 stack. ThunderAgent requires aggregated A cards and configures its native YAML plus 1,800 s
soft affinity. Do not combine Continuum/ThunderAgent comparisons with CPU refill. Every arm needs a new output/run ID;
the workload and images do not change, but `./sim setup` must rebuild the shim after switching to this branch.

Before a formal comparison: run the required native smoke, then one small workload per policy and inspect
`config.json.policy`; Continuum engine stats must show its pin counters and no live pins after completed programs,
while ThunderAgent must write `ta_transitions`, `ta_waits`, `ta_log` and final-session counts. These checks establish
protocol and policy plumbing only. They do not qualify Full1280 or prove performance.

## Sizing the simulated GPUs for a target load and TPOT

**Set the TPOT** (non-physical; recorded in `config.json` and `validity.json` `non_physical`):
- `--tpot-ms T` (`serve`; `"tpot_ms": T` in a `serve-many` spec; `--extra '{"tpot_ms": T}'` offline): every decode
  step lasts T x the mean tokens MTP emits per step (2.698 with k=2), so the time per output token is about T.
  Measured mean per-call TPOT is 8–11% above T at low load (short calls accept fewer MTP drafts).
- `--decode-time-scale S`: multiplies the decode part of each step by S, keeping how TPOT varies with batch and
  context; the default deployment's TPOT is about 12 ms, so S = target / 12. The two options are exclusive.

**Clusters needed.** One 8A cluster (Qwen3.6-27B FP8, MTP k=2, 52 GiB/card host pool) sustains, on TraceLab Codex v3
(`python -m serving_sim.workload.tracelab_trace derive` of v2; seed 5, the heaviest development seed; capacity = steady over 36,000 s with >= 90% of
solo-feasible calls within the TTFT SLO of 1 s + 62.5 ms per 1K prompt tokens):

| TPOT | Sessions/s per cluster | Requests/s per cluster |
|---:|---:|---:|
| 5 ms | 0.0257 | 2.17 |
| 10 ms | 0.0195 | 1.71 |
| ~12 ms (default) | 0.0195 | 1.69 |
| 20 ms | 0.0195 | 1.63 |
| 40 ms | 0.0128 | 0.99 |

clusters = target requests/s ÷ requests/s per cluster at the chosen TPOT (round up); e.g. 256 req/s at 20 ms TPOT
needs ceil(256 / 1.63) = 158 clusters (1,264 GPUs). Above this load the cluster's KV cache thrashes and the backlog grows, so do not pack more load per
cluster. Measured 2026-11-16 on the research branch; the run records are not part of this release.

## Many clusters on one host (online capacity)

One cluster is one simulated 8-GPU node (8A: eight vLLM engines, Dynamo router, one Mooncake pool) in one
single-threaded process. Higher request rates use more independent clusters, not a bigger one.

1. **Replay mode.** Prepare each catalog's prompts once, then serve with `--prompt-source trace`; the service then
   tokenizes nothing at runtime:
   `python -m serving_sim.joined.prompts prepare --catalog C/catalog.json --tokenizer-dir D`
   (`--tracelab` for catalogs written by `serving_sim.joined.tracelab_load catalog`).
2. **`serve-many`.** `./sim` has no `serve-many` command; run it with the environment `./sim` sets:
   `PYTHONHASHSEED=0 CUDA_VISIBLE_DEVICES= OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 TOKENIZERS_PARALLELISM=false
   .venv-sim/bin/python -m serving_sim serve-many SPEC.json` (`serving_sim/joined/many.py`). It forks one process
   per cluster from a parent that has imported the stack, so module memory is shared. SPEC is a JSON list of each
   cluster's `serve` options: out, port, cpus, trace_catalog, and optionally topology, v0, k, warmup [K, UNTIL],
   prompt_source, tokenizer_dir, host, scheduling_policy and continuum_profile. The parent must be single-threaded when it forks; it refuses to fork
   otherwise. Without `PYTHONHASHSEED=0` results are not reproducible (vLLM iterates string sets).
3. **Warm-up.** `warmup [8, 3600]` reaches the steady cache regime in 450 wall seconds; lag during it is not a
   measurement. Warm each cluster on its own core (several k=8 warm-ups overload one core), then move it to its
   shared core with `taskset -acp CORE PID` (all threads).
4. **Clusters per core** (measured: replay 8A, TraceLab Codex rate 0.0298 ≈ 1.2 calls/s per cluster, ~75–80 ms
   CPU per call, EPYC 7702P without SMT):

   | Per core | Core busy | First-chunk lag p99 | Max | Calls/s per core |
   |---:|---:|---|---:|---:|
   | 1 | ~9% | 7.5–10 ms | — | 1.2 |
   | 3 | 27% | 10–14 ms | 33 ms | 3.6 |
   | 4 | 36% | 11–19 ms | 50 ms | 4.8 |
   | 6 | 55% | 17–33 ms | 86 ms | 7.1 |
   | 8 | 77% | 62–97 ms | 332 ms | 9.5 |

   Real-time criterion (user, 2026-11-16): a packing is usable when (a) the simulation keeps pace with wall time
   (each shared core busy below 1, lag not growing) and (b) the TPOT a client sees within a call matches the
   simulated one: per call, (finish - first chunk)/(n - 1) observed over the same simulated, for calls with >= 10
   output tokens; the planning target is p99 inflation <= 10%. Individual-token lateness is not the criterion
   (first-chunk lateness includes CPU-side handling of a whole new prompt and is small against the TTFT budget).
   `validity.json` records lag statistics only, with no threshold. Measured at six per core: in-call TPOT
   inflation p99 +1.7 / +6.2 / +2.6 / +1.1 / +0.4% at the default TPOT / 5 / 10 / 20 / 40 ms (decode_time_scale
   gives the same); eight per core: +5.1% at the default TPOT but +32% at 5 ms; ten per core at the default TPOT:
   +41% with the core 96% busy. So: at most six per core at TPOT 5 ms, eight at 12 ms and longer (measured
   2026-11-16 on the research branch). SMT siblings are not measured; count physical cores until they are.
5. **Memory.** A forked replay cluster holds ~0.6 GB private when idle, ~1.1–1.2 GB after ~4,000 calls, then grows
   ~20 KB per call; the parent ~0.5 GB. Compare PSS within one run: it shifts when other processes exit.
6. **Sizing.** clusters = target calls/s ÷ calls/s per cluster; cores = clusters ÷ clusters per core;
   memory ≈ clusters × 1.2 GB + target calls/s × 20 KB × run seconds. Example: 256 calls/s ≈ 213 clusters,
   ~36 cores at six per core, ~250 GB plus ~18 GB per hour.

## Failures and evidence

Stop on nonzero exit. Inspect the printed failing stage or smoke `server.log`; do not mark setup
complete merely because dependencies installed. Missing native libraries require rerunning setup;
missing pinned metadata requires setup with network access. Once setup succeeds, checks and service
can run offline. Do not loosen token/timing/cursor checks to make a smoke pass.

`SIM_VENV` may select a separate simulator environment, and `SERVING_SIM_CACHE`/
`FLASHINFER_WORKSPACE_BASE` may select writable cache locations. Never point setup at an unrelated
research environment. Keep failed outputs; do not delete inputs/results to rerun. No automatic push.
