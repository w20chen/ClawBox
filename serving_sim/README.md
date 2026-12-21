# Serving simulator

This CPU program runs the real vLLM **0.31.0** scheduler, the real Dynamo **d66ae1a** router and the real Mooncake
Store master under a virtual clock, modeling **Qwen3.6-27B FP8** on RTX PRO 6000 cards. GPU steps, KV copies and
frontend delays use calibrated cost models (stack `qwen36-r2`). It loads no model weights and runs no GPU kernels.
Every result is a **prediction**; `validity.json` names every assumed or extrapolated input.

For the quick guide (choose TPOT, number of clusters, host sizing) see the [top-level README](../README.md).

## Setup and CPU budget

Use the same isolated entrypoint on main and sim-release:

```bash
./sim setup --cores 4
./sim check --cores 4
./sim smoke --cores 4 --out outputs/NEW_SMOKE
```

Linux x86-64, bootstrap python3 (3.10+), uv, git, Cargo/Rust, a C/C++ compiler and a working local Docker
daemon are prerequisites. Setup creates `.venv-sim` from the hash-locked simulator requirements,
fetches pinned tokenizer/processor metadata only, and builds the native shims. It never downloads
model weights or changes the research `.venv`. First setup can take 20–30 minutes; caches are reused.
See [the Agent guide](AGENTS.md) for the complete sequence, expected outputs and failure handling.
Do not use the research GPU-host setup script or manually sync the root research environment.
`--cores` is the real logical-CPU budget; topology independently controls simulated GPUs.

## Run

For the lower-level Python commands below, activate the simulator environment first:

```bash
source .venv-sim/bin/activate
export PYTHONHASHSEED=0 CUDA_VISIBLE_DEVICES=""
```

```bash
python -m serving_sim run --source WORKLOADS/tracelab-codex-v2.npz --rate 0.0256 --seed 0 --out OUT
python -m serving_sim run --source ... --concurrency 64 --out OUT                       # closed loop
python -m serving_sim run --workload NAME --cache CACHE --out OUT                       # a prepared workload
```

### Native, Continuum and ThunderAgent arms

This branch exposes three mutually exclusive policy arms while retaining the same arrivals, prompts, recorded
outputs, Tool times, card model and virtual clock:

```bash
python -m serving_sim run --scheduling-policy native       --source SOURCE.npz --rate 0.0256 --seed 0 --out OUT/native
python -m serving_sim run --scheduling-policy continuum    --continuum-profile serving_sim/params/continuum/qwen36-r2-sim-prefill.json --source SOURCE.npz --rate 0.0256 --seed 0 --out OUT/continuum
python -m serving_sim run --scheduling-policy thunderagent --source SOURCE.npz --rate 0.0256 --seed 0 --out OUT/thunderagent
```

`native` is the unchanged vLLM scheduler plus Dynamo KV routing. `continuum` adds the paper's program-FCFS queue,
cost-derived Tool TTL, real vLLM KV ownership pin, expiry and pressure eviction on aggregated A cards. The profile
is required rather than guessed; its absolute path and SHA-256 are stored in `config.json`. The bundled profile is
for the frozen `qwen36-r2` simulated card and `prefill` mode. `thunderagent` runs Dynamo d66ae1a's native request
classifier and worker selector with its documented default YAML and 1,800 s soft session affinity. The offline
driver sends a separate final-session request. The joined service accepts explicit terminal notices.
Its decision evidence is in `ta_transitions.npz`, `ta_waits.npz`,
`ta_log.npz` and `stats.json.ta`.

Use a new output directory/run ID for every arm. Changing only the arm/profile needs no image or workload rebuild,
but switching to this branch requires `./sim setup` once so the native shim includes ThunderAgent. These arms have
not inherited any old Full1280 qualification: run `./sim check`, a new small smoke, then real-VM qualification
before a formal Full1280 comparison. Policy comparisons require CPU refill to remain off.

Online ClawBox runs use `clawbox-serving-sim serve --collaboration-policy off`
by default. Select `joint-kv` with `--scheduling-policy thunderagent` or
`continuum` to update KV retention deadlines from CPU forecasts and readiness
events. The scheduler retains its own worker selection and queue ordering.
The ClawBox launcher also accepts `--return-cache '{"trigger":"tool-finished"}'`
for joint KV on hybrid A cards. This partitions 4 GiB per worker from the
existing Mooncake budget. It protects reusable hybrid pages for a single exec
and can reload missing pages on completion. See the ClawBox option reference
for the timing controls, demand and timer comparisons, and qualification.
The timing knobs are `--collaboration-forecast-horizon-seconds`,
`--collaboration-event-grace-seconds`, and `--collaboration-late-grace-seconds`,
all in seconds. Decision counts are persisted in `validity.json`.

`--topology 8A` (default; also `xPyD`, `2x8A`) is the **standard deployment** (`engine/topology.py` `standard`):
MTP k=2 on every card, a 52 GiB CPU KV tier per card pooled into one Mooncake Store shared by all cards (vLLM's
MooncakeStoreConnector), and Dynamo's soft session affinity of 1,800 s. Anything else takes a topology file (below).
Open-loop TraceLab defaults: horizon 27,000 s, window 5,400-19,800 s; closed loop: 3,600 s and 1,800-3,600 s.
TraceLab sessions with at least 90% of calls recorded under 0.1 s are timing-less and left out (`--extra
'{"exclude_timingless_sessions": false}'` keeps them; the counts are in `config.json` `timingless_excluded`). A call
that follows rounds missing from the trace (a provider cache hit beyond what the replay computed) has those tokens
put into the Mooncake pool when it is sent (`engine/kv_pool/history.py`; `pool_history_seed: false` turns it off).
The standard deployment checkpoints the GDN state where a prompt's prefix shared with another request ends
(`mamba_shared_prefix_checkpoint`, on; `--extra '{"mamba_shared_prefix_checkpoint": false}'` turns it off).
`python -m serving_sim.workload.tracelab_trace derive SOURCE.npz OUT.npz` writes TraceLab v3 from a rendered v2
source: sessions whose first call hit the same provider-cached length share one random prefix of that length.

Non-physical decode speed, for measuring how much load the CPU host carries at other GPU speeds (off by default;
mutually exclusive; `validity.json` lists the one set under `non_physical`): `--extra '{"decode_time_scale": 0.5}'`
multiplies the decode part of every step (the step minus the same step without its decode rows) by the factor,
and `--extra '{"tpot_ms": 10}'` replaces it by 10 ms x the mean tokens a decode row emits per step (with MTP,
1 + the measured mean accepted drafts), so a decode emits a token every 10 ms. `serve` takes them as
`--decode-time-scale` / `--tpot-ms`, `serve-many` as the spec keys `decode_time_scale` / `tpot_ms`.

CPU-aware scheduling is off by default. `serve --cpu-refill-mode decode-first`
accepts authenticated aggregate host feedback at
`POST /v1/clawbox/simulator/cpu-feedback`. The default hysteresis enters after
two one-second samples below 90% CPU, exits at 95%, and treats feedback older
than three seconds as inactive. The activation floor defaults to zero; setting
it above zero keeps native scheduling during an empty cold start and limits
decode-first to the measured CPU-utilization band between the floor and 90%.
Dropping below the floor also restores native scheduling. Ready and
resource-blocked Tool counts remain
recorded evidence but do not globally veto the measured CPU signal. On mixed
decode/prefill steps it calls the native vLLM prefill throttle three times, then
one native release step; pure-decode and prefill-only steps are unchanged. The
`--cpu-refill-feedback-interval-seconds`, `--cpu-refill-activation-floor-utilization`,
`--cpu-refill-enter-utilization`,
`--cpu-refill-exit-utilization`, `--cpu-refill-enter-samples`,
`--cpu-refill-stale-seconds`, `--cpu-refill-throttle-steps`, and
`--cpu-refill-release-steps` options set the recorded policy configuration.
`validity.json.cpu_refill` contains transitions, active time, cadence counts,
affected engines and resulting batch composition.

`serve --cpu-refill-mode decode-admission-first` is the non-throttling
alternative. It retains vLLM's work-conserving token scheduler, enables its
native priority queue, and gives newly arriving decode requests higher
admission priority while the same CPU-headroom hysteresis is active. Outside
that band, new decode and prefill requests have equal FCFS priority.
This targets the queue boundary missed by prefill throttling: a completed
prefill whose decode leg is waiting cannot release CPU work. Off mode keeps
native FCFS and assigns no priorities. `validity.json.cpu_refill` records the
decode/prefill priority assignments and priority-scheduler calls.

Each run writes `calls.npz`, `tasks.npz`, `real_steps.npz` (every engine step), `config.json` (configuration and
step-model parameters), `stats.json`, `validity.json` and `summary.json`, the run's point from
`serving_sim/metrics.py`: interactivity P90 (tokens per second per call, send to last token), total tokens per
GPU-second, TTFT, unfinished share, first- and last-quarter TTFT medians and the prefix hit rate. `metrics.steady`,
`metrics.frontier` and `metrics.throughput_at` read the throughput-interactivity frontier over several runs.

## Offline CPU throughput

Run from the checkout, using the native vLLM environment and prepared TraceLab source:

```bash
python -m serving_sim.benchmark --source WORKLOADS/tracelab-codex-v2.npz --cores 4 --out OUT
```

This runs one independent standard cluster replay per logical CPU, including the coordinator in the CPU affinity
budget. Defaults: rate 0.0298 sessions/s, seed 0, virtual warmup 1800 s, stop 3600 s. All workers finish warmup before
one common wall interval starts, and all finish measurement before results are assembled/written. The full calls,
steps and scientific outputs are retained. `benchmark.json` reports aggregate completed logical calls/s, worker CPU
time, end PSS including the coordinator, peak worker RSS through measurement and a labeled linear projection to 80 logical CPUs. This is a
multi-scenario throughput measurement, not parallel execution of one cluster. Check memory before increasing cores;
startup/initialization/warmup are reported as one duration, separately from measurement and finalization. The selected interval must cover the cache regime
being studied; the script does not certify that it is steady. Keep profiler instrumentation off for timing runs.

Ordinary async decode on aggregated hybrid cards uses exact state transitions by default. All engine events,
batch/worker calls, cost predictions and client deliveries remain in place. Other steps use the native scheduler.
`SERVING_SIM_DECODE_FAST=off` selects the native control; `verify` predicts eligible transitions and checks them
against native execution. Execution counts are saved separately in `decode-fast.json`. Full real-workload checks:
`pytest -m sim_data -xq tests/test_decode_fast.py` (requires the prepared TraceLab source).

Benchmark workers serialize native single-rank process-group initialization and construct the rest independently.
For a container without Git, `--source-metadata FILE` reads a host-generated JSON record with `source_root`,
`commit` and `source_patch` (the host's Git diff). The mounted source directory must match the record.

`--memory-profile` is a diagnostic pass: it writes shared-owner container estimates and approximately 1 s PSS
samples across initialization, replay and output writing. It includes the multiprocessing resource tracker,
records worker RSS high-water through output completion, and labels its QPS `diagnostic_only`. Use clean runs
without this flag for speed comparisons. The local diagnostic budget is 14 GiB group PSS with at least 4 GiB
system memory available and no owned swap; exceeding it fails the run and retains artifacts. Container estimates
are upper bounds, and PSS peaks are sampled observations. Raw scientific outputs remain enabled in both modes.

## Layout

```text
serving_sim/
  core/       clock, paths, tables
  workload/   TraceLab rendering and open/closed replay, prepared workloads, calls
  engine/     the vLLM card (scheduler adapter, hybrid cache, step and MTP costs, connectors), kv_pool/ (Mooncake),
              topology and configuration
  routers/    pinned native Dynamo router and prefill/decode handoff
  client/     offline client, runner (the run entry), agent policies
  metrics.py  per-run point and frontier readings
  signals/, joined/   request signals and the joined (live agent) service
  params/     stacks: qwen36-r2 (frozen step model), qwen36-lbhnc, qwen36-mtp; qwen3-32b only for its measured CPU-tier copy rates
```

## Workloads

| Input | Command | Preserved | Not preserved |
|---|---|---|---|
| TraceLab coding v0.0.2 | `python -m serving_sim.workload.tracelab_trace ... render`; `run --source FILE --rate R` or `--concurrency C` | Call lengths, reasoning positions, prefix sharing, tool gaps | Text (synthetic ordinary token ids) |
| Existing rendered workload | `run --workload NAME --cache CACHE` | Prepared prompt keys, outputs and arrivals | Input preparation is outside this release |

## Topology files

A topology file gives `cards` (role A, P or D; `stack`, `cpu_tier_gib`, `mtp_k`, `hbm_bytes`, engine limits),
`kv_pool` (`"mooncake"` or absent: each card's own tier), `links` (`intra_node`, `inter_node`, `cpu_tier`
bandwidth and latency), `router` (`arm`: agg, load, prefix or local; `local_prefill_threshold`; `affinity_s`;
`cd_ratio`) and `client` fields. A shortcut plus `card_defaults` overrides a field on every card. All cards behind
one router share one block size and are either all A or both P and D. Link cost is latency + bytes / bandwidth with
FIFO ingress and egress per card. The expanded spec is printed and stored in `config.json`.

For MTP k=2, `max_num_seqs` can be reduced from the measured default 512 to an
integer in 1..512 when studying a smaller KV budget. This changes scheduler
admission only; the measured step model is retained. Capacity and limit overrides
are labeled in validity metadata and do not constitute a measurement of new hardware.

Best-effort rules, each recorded in `validity.json`:

| Situation | Rule |
|---|---|
| Context beyond the fitted domain | Continue the fitted operator tables (multilinear / affine extension); negative times floored at zero |
| NIXL post outside measured prompt lengths | Hold the nearest measured endpoint |
| CPU tier or pool without own measurement | Qwen3-32B's measured physical-byte GPU/DRAM copy profile (Qwen3.6 has none); foreign Mooncake replicas additionally use the assumed inter-node link |
| Unmeasured card count, node count or split | Run and label a prediction |

## Joined service

The CPU agent runs its own task and tools. The GPU service owns one native simulated cluster, one
wall-paced clock, a read-only trace catalog and independent replay cursors for each agent GUID.
Its launcher never starts or configures CPU agents. There is no `POST /v1/sessions` setup route.

Create a GPU-local catalog (paths are relative to the catalog file):

```json
{"traces": [{"trace_id": "recording-007", "path": "traces/trace.jsonl", "agent_id": "recorded-agent"}]}
```

Each trace id names one selected agent trajectory. A multi-agent file requires `agent_id`;
duplicate trace ids, missing/empty trajectories and invalid output lengths fail startup.
Canonical format 5 is parsed locally; no trace collection package is required. Only `llm_call` actions are indexed, ordered by `(iteration, ts_start)`.
The public `call_id` is a dense integer starting at zero, not the recorded iteration or action id.
All catalog entries load once at GPU startup; sessions share them without copying trace data.

```bash
python -m serving_sim serve --topology 8A --trace-catalog catalog.json --k 1 --v0 0 --out outputs/gpu-run
```

The same `--scheduling-policy` and `--continuum-profile` options select the joined-service arm; `serve-many` uses
the JSON fields `scheduling_policy` and `continuum_profile`.

`--topology` accepts a standard shortcut (default `8A`) or JSON/YAML file; its stack selects the model.
`--tokenizer-dir` optionally selects local pinned preprocessing files. Existing host/port, TLS and
API-key flags apply to chat and status endpoints. Native initialization and real-trace preprocessing
warmup run in application startup, before the service clock starts or the listener accepts agents.
Session registration never resets that clock. CPU-owned arrival, concurrency, tool-gap, replacement
and timeout configuration is rejected in joined topology files; supported client overrides remain
noise_seed, client_pre_s and client_return_s. The CPU-time diagnostic cannot be combined with signals.

The CPU sends `POST /v1/chat/completions` with its actual messages/tools:

```json
{
  "model": "qwen36-r2",
  "session_id": "<CPU-generated session GUID>",
  "request_id": "<CPU-generated execution ID>",
  "messages": [{"role": "user", "content": "Actual agent input"}],
  "stream": true,
  "replay": {"trace_id": "recording-007", "call_id": 2},
  "scheduler": {"protocol": 1, "program_id": "<same session GUID>", "turn_id": 3,
                "tool_names": ["search"]}
}
```

The `scheduler` object is optional for catalog replay; when supplied it must match the bound session, one-based
catalog turn. The service rejects `final`. `tool_names` describe tools emitted by this current response. They are transported
at admission but Continuum reads them only from the request-finish hook, so they cannot influence earlier scheduling.
The service records their source and consumption boundary in `realized.json`.

CPU-side collaboration events use the same authenticated listener:

```json
POST /v1/scheduler/signals
{"protocol":1,"event":"tool.progress","program_id":"agent-7","turn_id":3,
 "tool_call_id":3,"revision":8,"observed_at":42.5,"remaining_s":1.2,"valid_for_s":0.5,
 "tool_names":["search"]}
```

Supported events are `turn.started`, `tool.started`, `tool.progress`, `tool.finishing`, `tool.finished`,
`runtime.restore_eta`, `runtime.ready`, `handoff.forecast`,
`program.finished` and `program.cancelled`. Revisions are monotonic per program; an identical latest revision is
idempotent, conflicting or stale revisions return 409. `remaining_s` and `valid_for_s` are seconds on the service's
virtual clock and must appear together. A `tool.progress` forecast can also set
`max_delivery_s` in seconds, positive and at most `valid_for_s`. Only arrival before
`observed_at + max_delivery_s` permits the longer validity. A late arrival is recorded
with the shorter validity and is already expired. Omitting the field uses the ordinary
validity for both delivery and use. Terminal
events release Continuum state and ThunderAgent's retained program charge. Send one terminal event when the
program actually ends, including when collaboration is off. All model calls use ordinary admission.
The example TraceLab driver publishes start/tool/terminal lifecycle events but deliberately does not publish
the recorded future Tool gap as an oracle forecast. Accepted events are written to `scheduler-signals.jsonl`.

Both public ids must be nonempty, globally unique strings generated by the CPU runtime/adapter.
The first accepted request binds its GUID to `replay.trace_id`; subsequent requests may omit the
trace id, but cannot change it. The CPU need not load trace files or prerecorded responses.
`replay.call_id` is optional: omitted/null selects the session's next call, initially zero. After
acceptance the next position becomes **selected + 1**, including backward seeks: explicit 2 followed
by an implicit call yields 3. Validation errors do not register sessions or move cursors. Completion,
failure and cancellation do not alter the accepted cursor. Concurrent requests allocate positions
in acceptance order, independently of completion order; use explicit indices when order matters.
Out-of-range/exhausted positions return 400, unknown traces 404, and rebinding a GUID returns 409.
GPU configuration and file paths belong to the launcher, not chat requests.

Request ids identify execution attempts, independently of trace positions. Reusing a request id
returns 409 with `detail.error=duplicate_request`, its original `session_id`, `request_id`, `replay`
and state (`in_flight`, `completed`, `aborted` or `failed`), even after completion or disconnect.
It neither executes again nor changes the cursor. To execute an old call again, send a new request
id and that explicit call id; normal simulation costs are charged. Bindings last for this GPU run.

OpenAI-style token SSE keeps the public request id in `id`. The first **actual output** chunk,
final/error chunk and status events include `session_id`, `request_id` and the resolved `replay`
metadata. No early metadata-only chunk is emitted, so first-token timing keeps its original meaning.
The internal `engine_request_id` remains separate, including P/D legs and late abort observations.
Late events use their immutable request binding, not the session's current cursor.

By default (`--prompt-source actual`, the GPU twin) prefill tokenizes actual received messages/tools and
chat-template kwargs through vLLM 0.31's native request preprocessing. For replay, `--prompt-source trace`
uses the recorded call's prompt instead, prepared once by `python -m serving_sim.joined.prompts prepare`
(`prompts.bin`/`prompts.json` beside the catalog), so the service never tokenizes at runtime. Tokenizer/model revisions remain pinned. Tool results may differ from the
recording: prefix caching follows the actual prompt, while response content, completion/reasoning
lengths and finish reason come from the selected trace call. The simulator determines scheduling,
KV and output timing. Recorded strings retain the existing output-position partitioning without
re-tokenizing decode. Usage reports actual prompt tokens and recorded completion tokens.
A request exceeding cards.max_model_len returns 400; larger contexts require a GPU topology change.

Virtual time is `v0 + k*(wall-w0)`; k=1 is real time. Other values assume a k-times-faster GPU relative
to real CPU tool time. `--warmup K UNTIL` paces K until virtual time UNTIL and k afterwards, a faster
warm-up whose lag is not a measurement; `validity.json` `clock` records the full mapping and its
`time.monotonic()` origin. Joined and offline modes retain the same event heap and dispatcher. Late
arrivals shift to the processed clock and are recorded; arrivals enter schedulers between steps.
`validity.json` records preprocessing, lag statistics and shifts; it applies no lag threshold. Whether a packing
keeps real time is judged client-side by per-call TPOT (`AGENTS.md`, packing). Hook/rendering/transport costs are
not removed from these measurements.
`realized.json` records public ids, the selected replay call, virtual times and lengths in acceptance order.
Each call's actual messages (`realized-inputs.jsonl`) and token ids (`realized-tokens.bin`) are written once
at acceptance as a delta on its session's previous call (`joined.realized`; `read` restores them) and flushed every
30 s of wall time. `realized.json` (the per-call records `read` needs) and `validity.json` are written at startup and
at a clean shutdown (one SIGINT) only, so their cost does not grow with run length: a forced exit (SIGKILL, out of
memory, a second SIGINT) leaves `realized.json` empty and the run unusable.

A separate example client connects to an already-running service; `requests.json` is a JSON list of
ordinary request bodies like the example above. It never reads traces, sleeps recorded tool gaps,
or launches a GPU service:

```bash
python -m serving_sim.joined.joined_client --url http://127.0.0.1:8000 --requests requests.json --out outputs/client-run
```

The client saves responses, signals and wall-clock observations; `--api-key` supplies authentication.

For wall-paced capacity checks on the development workload, `python -m serving_sim.joined.tracelab_load`
writes a format-5 catalog of TraceLab Codex output lengths (`catalog`) and drives open-loop sessions with
the offline client's arrivals and tool gaps (`drive`); `--clock GPU_OUT/validity.json` makes it wait on the
service's own clock (same host). TraceLab token ids become one-token words, so
rendered prompts keep the offline lengths (+10/11 template tokens) and shared prefixes.
For normal completed-call diagnostics, place `client-observations.json` alongside the GPU run and
run `python -m serving_sim.client.fixed_replay GPU_RUN`. It checks the same realized prompts and
arrival times against client-observed token/finish times, within measured lag. Historical observations
with already-mapped virtual times remain readable. This is a protocol/equivalence check, not a CPU
tool-execution benchmark or an HTTP/SSE throughput claim.

## Signals

Schema version 1 fields are `request_id`, `engine_request_id`,
`agent_request_id` (same logical id), `session_id`, `event`, `t`, `engine_id`,
`role`, `engine_step`; joined mode adds resolved `replay` metadata and the corresponding Unix `wall_t`.
SSE uses `/request-signals/events?session_id=...` or `?request_id=...`;
`after=EPOCH:SEQUENCE` resumes after an event id. Omitting `after` starts at the current head; explicit `after=0` requests retained history. Query
`/request-signals/requests/{id}` accepts a request or session id.
Status responses expose `epoch`, `head` (the complete event id) and `head_sequence`.
A cursor preceding retained history returns 409, including explicit `after=0`;
the error body contains the current head under `detail.head`. A cursor ahead of
the head returns 400. An already-connected expired subscriber gets an explicit
`gap` event with the head. Each Feed/process has an epoch; a hub restart or a
switch to another data-parallel API process rejects the previous epoch with 409.
Cursors cover the batch snapshot's head after delivery, including nonmatching
records, so unrelated sessions cannot expire a continuously polling quiet filter.
Events appended while a batch is being sent remain for the next batch.
The real overlay rejects explicit `--api-server-count > 1`; multi-port children
still have separate epochs and endpoints.


| Event | When / extra fields | Meaning |
|---|---|---|
| `queued` | Worker waiting layer or rank changes; `layer`, `rank`, `size`, `queued_since`, `est_wait_s`, `est_basis` | Worker observation, not Rust router-held work. |
| `prefill_start` | Native admission of prompt or recompute work; `prompt_tokens`, `cached_tokens`, `recompute` | Scheduling admission; async GPU execution can start later. Repeats after preemption. |
| `first_token` | First native output appended; `output_tokens` | P leg's first token is its own one-token prefill response, not the CPU agent's answer. |
| `think_start` / `think_end` | Trace output-count boundary (`source=trace`) or live `<think>` tags (`source=token`); `output_tokens` | Trace reasoning positions are workload positions, not inferred model thinking boundaries. Zero trace reasoning emits neither. |
| `finish` | Native free; `output_tokens`, `reason` | Includes completion and abort. |

Wait estimates use outstanding prefill tokens through the request divided by
observed prefill throughput over completed steps in the last 30 engine-clock
seconds. The denominator includes decode steps and excludes idle gaps.
Unadmitted cache hits are unknown; explicit remote-prefilled work is excluded.
D and remote-KV waits emit **null**, with the reason in `est_basis`: no prefill
work model applies. Real D workers spin on empty steps while the simulator
sleeps, so their denominators would differ too; the null makes that moot.
No recent prefill work also means null. This is an observation, not an SLA.

There is no observable Rust router queue layer. Real-worker journals preserve
per-engine emission order, not a global merge of independent workers. Async
stale output after preemption can produce
`queued -> prefill_start -> queued -> first_token -> prefill_start(recompute)`.
In-process simulated signals are delivered at their emission virtual time.
Signal hooks are observation-only unless an agent policy uses their events.
The diagnostic `real_cpu_factor` is refused with signals, since hook CPU time
would otherwise change virtual time. Malformed metadata is rejected before
engine submission; the engine-side observer cannot raise on client metadata.

## Agent policies and determinism

Set `client.agent_policy` to an import path (`package.module:Class`) and
`client.agent_policy_kwargs` to a JSON object. Both are recorded in config.
`serving_sim.client.agent_policy:DefaultPolicy` retains the existing client path.
A policy implements `on_signal(event, ctx)`, `on_call_ready(call, ctx)`, and
`on_call_done(call, ctx)`. `CallView` is immutable; `ctx.now` and `ctx.sessions`
are read-only client observations. `ctx.call(session_id, step)` returns a
trace call view, not scheduler state. `ctx.active_call(request_id)` resolves an active attempt; retries receive distinct request ids so stale P/D observations cannot address a new attempt.

Allowed actions are `ctx.abort(request_id)` (disconnect),
`ctx.send_after(call, delay_s)`, and `ctx.set_timer(delay_s, fn)` (callback gets
`ctx`). Actions are queued on the same event heap; they never re-enter the
scheduler during a signal hook. A later send plan replaces an unsent one.
A retry requires aborting the active attempt first. A next call cannot precede
its trace readiness, including its prior response and tool gap, unless the
policy explicitly sets `before_prior_done=True`; each attempt records that flag.
Aborts are visible in calls and engine counters, including deferred D aborts. Aborting an unknown or finished request is a no-op, counted in `stats.policy_abort_noops`. Joined disconnects enter the event heap at the current paced timestamp, clamped to the processed clock.
Only request metadata can supply routing hints; the policy context has no
engine/router mutation interface. Plugins are trusted Python, not a sandbox.

`serving_sim.client.agent_policy:LoggingPolicy` prints observations.
`serving_sim.client.agent_policy:AbortQueuedPolicy` takes `threshold_s` and
`retry_delay_s`: it disconnects and resends once when the queued estimate
exceeds the threshold. These demonstrate API actions and make no method claim.
In joined mode these decisions belong to the real CPU-side agent via SSE.

Fix workload seed, arrival order, noise seed, PYTHONHASHSEED, dependencies and
native source build to reproduce offline decisions. Wall-paced delivery lag
and CPU-side tool completion are wall-time observations and vary between runs.

## Outputs and validity

GPU startup loads preprocessing files only from a local pinned tokenizer directory and warms native tools/no-tools paths using catalog trace messages before starting the clock. `validity.json.preprocessing` records this cost outside delivery lag. Runtime rendering never fetches metadata; missing files fail startup with their paths. Use `--tokenizer-dir` or prepopulate the pinned HF cache. Scheduler, SSE and client delays retain the existing lag/equivalence rules.

At high k, the joined/offline equivalence tolerance includes only server delivery lag (`lag.max_s * k`), not client receive delay; even an exact simulator replay can therefore fail this check near the boundary.

Tables are NumPy archives with equal-length named arrays; missing numeric
observations are NaN. Times are virtual seconds. A stopped call is retained,
not silently dropped. Each archive can be read with `numpy.load`.

- `calls.npz`: identity `run_instance_id`, `base_task`, `measured`, `iteration`;
  lengths `prompt_tokens`, `cached_prompt_tokens`, `output_tokens` (requested),
  `completion_tokens` (observed); times `t_send`, `first_sched`, `first_token`,
  `finish`, `client_latency_s`, `eng_queue_s`, `preempted_wait_s`;
  `preemptions`; placement `engine`, `kind`, `bypass`, `router_hold_s`, `rejected`;
  reuse `local_hit`, `nixl_tokens`, `tier_tokens`;
  P-leg `p_engine`, `p_local_hit`, `p_tier_tokens`, `p_first_sched`, `p_finish`,
  `p_preempt`, and D arrival `d_wait`. With reasoning, adds
  `reasoning_output_tokens`, `first_visible_token` (client arrival of R+1).
  Timeouts/policies add `aborted`; policies add `before_prior_done`, `request_id`.
  Census adds `pf_engine`, `pf_hbm_tokens`, `pf_tier_tokens`, `pf_here_tokens`,
  `pf_routing_hbm_same_tokens`, `pf_routing_hbm_other_tokens`,
  `pf_routing_tier_same_tokens`, `pf_routing_tier_other_tokens`,
  `pf_capacity_tokens`, `pf_cold_tokens`: prefill placement/reuse accounting.
- `tasks.npz`: `run_instance_id`, `base_task`, `measured`, `manifest_index`,
  `arrival_s`, `admitted_s`, `terminal_s`, `jct_s`, `n_calls`, `failed`; `phase`
  appears for multiphase workloads.
- `real_steps.npz`: `engine`, `t_sched`, `t_start`, `t_end`, `n_dec`, `n_pf`,
  `pt` (prefill tokens), `dctx` (decode-context sum), `attn` (prefill pair work),
  `running`, `waiting`, `wait_remote`, `kv_usage`, `preempted`, `resumed`,
  `tokens`, `sched_cpu_s`, `update_cpu_s`. CPU timing columns are diagnostics.
- `pd_bins.npz`: `engine`, `bin10s`, `tokens` delivered in each ten-second bin.
- `census.npz` (unless `kv_census_s=0`): `t_s`, `engine`, `role`, `total`,
  `decode`, `prefill`, `wait_remote`, `held`, `waiting`, `deferred`, `other_inuse`,
  `cached`, `free_empty`, `usage`; `dup_inuse_{P,D,A,any}` and
  `dup_cached_{P,D,A,any}` count duplicate blocks; `tier_capacity`, `tier_entries`,
  `tier_dup_own`, `tier_dup_{P,D,A,any}`; `node_distinct_hbm` counts unique HBM keys.
  Hybrid census reports native attention/state bytes and group capacities.
- `pool_series.npz` (Mooncake pool runs): at the first 10 ms eviction tick at or after each 300 s of virtual
  time, plus one row at the end (it can repeat the last `t_s`): `t_s`, `used_bytes`, `used_ratio`, `objects`
  (both include puts still in transfer), cumulative `evicted_objects`, `evicted_bytes` (the master's
  memory-eviction counters, BatchEvict), `put_bytes` (completed adapter puts, including puts whose put_end then
  failed; excluding history seeds), `get_bytes`.
- `stats.json`: per-engine step/work/transfer/preemption/abort counters,
  makespan, stop/unfinished counts and measured wall time; `kv_pool` (Mooncake pool runs) adds the pool's
  end-of-run use, `evicted_objects` / `evicted_bytes` and put/get counters. `evicted_objects == 0` alone does not
  mean nothing left the pool: puts unfinished after 600 s are discarded and a second PutStart on a key unfinished
  for > 30 s replaces it, both uncounted (in-transfer data only). A run counts as eviction-free only with
  `evicted_objects == 0`, `put_failed == 0` and `objects_end == put_allocated + history_seed_objects`.
- `config.json`: expanded topology, all client/router settings and run constants.
- `validity.json`: card/link provenance, all assumptions/extrapolations/warnings;
  joined mode adds clock and lag observations.
- `request_signals.jsonl` when enabled: the schema above. Joined mode serves
  the same records over SSE and writes its realized/equivalence/client checks.

**Qwen3.6 (stack qwen36-r2):** opened once against sealed real runs on 2026-10-30: fixed replay passed 18 of 20
ratios and 3 of 4 decisions; within +-1.5% on the long-context coverage cells, 5-7% fast on decode batches of 24-41.
MTP acceptance and verify costs are measured (params/qwen36-mtp.json). The 8-card PD path, the Mooncake pool's
data path and the placement policies have no real-run check; their results are predictions.

### Refusals on the execution path

A means contradictory input, an unavailable native implementation, or broken
runtime/data invariants; these remain explicit errors. B means outside measured
coverage; the recorded best-effort rule continues the run. Source locations below
refer to the standalone release tree. Table-fitting helpers are not run paths.
Missing stack/input files name the missing file in their filesystem error.
Native CPU offloading is in engine/connectors.py; the removed disk adapter has no caller.

| Location (relative to serving_sim) | Class | Rule |
|---|---|---|
| engine/cluster.py:28, engine/cluster.py:44, engine/cluster.py:47, engine/cluster.py:49, engine/cluster.py:59, engine/cluster.py:63 | A | Unsupported frontend, mixed native engine/block units, or an incompatible/missing layout. |
| engine/stack.py:32, engine/stack.py:60, engine/stack.py:68, engine/stack.py:70, engine/stack.py:73, engine/stack.py:75, engine/stack.py:80, engine/stack.py:82, engine/stack.py:84, engine/stack.py:88, engine/stack.py:90 | A | Missing cost form, malformed profile, incompatible model/cache geometry or selected model. |
| engine/config.py:29, engine/config.py:32, engine/config.py:34, engine/config.py:39, engine/config.py:49, engine/config.py:52, engine/config.py:54 | A | Invalid role/field/TP, contradictory native layout or unknown regression configuration. |
| engine/stepmodel.py:42, engine/stepmodel.py:50, engine/stepmodel.py:68, engine/stepmodel.py:72, engine/stepmodel.py:90 | A | Unknown fitted form or missing decode-context features required by that form. |
| engine/kvcensus.py:104, engine/kvcensus.py:106, engine/kvcensus.py:131, engine/kvcensus.py:134, engine/kvcensus.py:217, engine/kvcensus.py:332 | A | Missing native cache/group metadata or inconsistent live-block accounting. |
| client/client.py:36, client/client.py:64, client/client.py:66, client/client.py:89, client/client.py:297, client/client.py:302, client/client.py:310, client/client.py:332 | A | Invalid workload phases/markers, events inserted into the past, unknown events, or a nonprogressing call lifecycle. |
| workload/call.py:52 | A | Reasoning count outside the declared output length. |
| workload/tracelab_replay.py:56, workload/tracelab_replay.py:84 | A | Malformed token arrays or a source that violates its declared workload context cap. |
| engine/connectors.py | A | No explicit refusal; native transfer invariants are checked in hybrid_transfers. |
| engine/hybrid_transfers.py:21, engine/hybrid_transfers.py:23, engine/hybrid_transfers.py:42, engine/hybrid_transfers.py:54, engine/hybrid_transfers.py:63, engine/hybrid_transfers.py:69 | A | Malformed/nonfinite lookup or inconsistent group/slot metadata; TP/DCP>1 has no implementation. |
| engine/hybrid_stepmodel.py:40, engine/hybrid_stepmodel.py:42, engine/hybrid_stepmodel.py:44, engine/hybrid_stepmodel.py:47, engine/hybrid_stepmodel.py:51, engine/hybrid_stepmodel.py:55, engine/hybrid_stepmodel.py:60, engine/hybrid_stepmodel.py:63, engine/hybrid_stepmodel.py:68, engine/hybrid_stepmodel.py:75, engine/hybrid_stepmodel.py:83, engine/hybrid_stepmodel.py:87, engine/hybrid_stepmodel.py:102, engine/hybrid_stepmodel.py:161, engine/hybrid_stepmodel.py:168, engine/hybrid_stepmodel.py:171, engine/hybrid_stepmodel.py:219 | A | Malformed cost tables/features, no usable fitted simplex, or contradictory native physical layout. |
| engine/hybrid.py:40, engine/hybrid.py:80, engine/hybrid.py:82, engine/hybrid.py:84, engine/hybrid.py:106, engine/hybrid.py:128, engine/hybrid.py:129, engine/hybrid.py:130, engine/hybrid.py:148, engine/hybrid.py:150, engine/hybrid.py:159, engine/hybrid.py:162 | A | Wrong pinned model metadata, unimplemented adapter or speculative worker path, incompatible grouping/layout/hash unit. |
| engine/engine_real.py:60, engine/engine_real.py:66, engine/engine_real.py:68, engine/engine_real.py:86, engine/engine_real.py:360 | A | Unavailable worker/version/form, incompatible role/connector or CPU-time diagnostic, or impossible pipeline output. |
| engine/scheduler_adapter.py:26, engine/scheduler_adapter.py:37 | A | Unknown KV pool or direct construction of the abstract protocol. |
| engine/vllm031.py:35, engine/vllm031.py:42, engine/vllm031.py:60, engine/vllm031.py:62, engine/vllm031.py:66 | A | Wrong native version, absent sequence limit or inconsistent KV tensor/pipeline geometry. |
| routers/dynamo.py:20, routers/dynamo.py:37, routers/dynamo.py:41, routers/dynamo.py:44, routers/dynamo.py:51, routers/dynamo.py:84, routers/dynamo.py:89, routers/dynamo.py:91, routers/dynamo.py:149 | A | Unsupported native router/policy/ratio, invalid wire geometry or an impossible held request in the KV selector. |
| engine/topology.py:18, engine/topology.py:34, engine/topology.py:44, engine/topology.py:47, engine/topology.py:84, engine/topology.py:87, engine/topology.py:89, engine/topology.py:94, engine/topology.py:104, engine/topology.py:109, engine/topology.py:113, engine/topology.py:119, engine/topology.py:121, engine/topology.py:124, engine/topology.py:127, engine/topology.py:136, engine/topology.py:141, engine/topology.py:167, engine/topology.py:169, engine/topology.py:172, engine/topology.py:181, engine/topology.py:184, engine/topology.py:188, engine/topology.py:191, engine/topology.py:196, engine/topology.py:210, engine/topology.py:212, engine/topology.py:225, engine/topology.py:227, engine/topology.py:230, engine/topology.py:233, engine/topology.py:235, engine/topology.py:238, engine/topology.py:240, engine/topology.py:256 | A | Unknown/unused fields, invalid card/node/link units or unsupported routing controls; inactive nondefault controls are errors. |
| joined/joined.py:35, joined/joined.py:180, joined/joined.py:186, joined/joined.py:190, joined/joined.py:195, joined/joined.py:201, joined/joined.py:203, joined/joined.py:312, joined/joined.py:318, joined/joined.py:330, joined/joined.py:334, joined/joined.py:336 | A | Invalid clock/reference/identity/template ownership, unsupported CPU-owned client settings or requests above the declared model limit. |
| engine/stepmodel.py:57 (step_ms) | B | Continue the fitted dense formula; actual scheduled context outside measured coverage is noted. |
| engine/topology.py:100 (configure) | B | Record measured/assumed card limits, donor/user link and tier rates, and predicted topology. |
| engine/hybrid_stepmodel.py:78 (lookup) | B | Multilinear/nearest-simplex continuation, with negative extrapolated operator times floored at zero. |
| engine/hybrid_stepmodel.py:164 (predict_ms) | B | Larger decode batches use the eager launch size and fitted extension. |
| engine/hybrid_stepmodel.py:206 (scheduled_step_ms) | B | Scale maintenance work by actual bytes per page when physical page size changes. |
| engine/hybrid_transfers.py:14 (nixl_post_seconds) | B | Hold the nearest measured post endpoint outside the prompt-length hull. |

## Mooncake replica locality

There is one cluster Mooncake Pool/Master. Each single-GPU instance registers its DRAM segment
with its virtual node HostId; instances on one node have the same HostId. Capacities are segment
contributions, so a node's configured DRAM total is the sum of its instances' contributions.
Native Mooncake retains allocation/replica/lease/eviction decisions; the simulator does not force
local allocation. Put uses the actual destination segment, and get uses the returned replica segment.

Single-node transfer timing retains its existing path. Multi-node copies use the local GPU/DRAM
copy profile; a foreign replica additionally contends on the source/destination node NIC directions,
uses min(copy bandwidth, inter_node bandwidth), and adds the inter_node latency. NICs are shared
with cross-node P/D copies; local sibling-instance DRAM access does not consume the network.
This FIFO/bottleneck rule is a prediction, not a claim of measured multi-node calibration. Supply
links.inter_node for the deployment; defaults derived from the stack remain marked assumed.
Local/remote byte counters and per-node contributed capacity are reported separately. The existing cooperative worker completion path is retained.
