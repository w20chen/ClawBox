# Kunpeng: C0, C2, B and MPAM

These are historical reference presets. The single current provisional MPAM
selection is [feedback-v1](../candidates/feedback-v1/README.md), not the
class-duration `baseline-mpam.yaml` below. See the
[2026-12-17 selection record](../MPAM_SELECTION.md). No stable speedup has been
established, and experiments are paused. Frozen preset inputs remain unchanged.

Choose one baseline below with the shared `workload.yaml` and `host.yaml`, using
the existing `clawbox experiment` workflow. These are independent research
policies, not proven speedups. C0 is the primary control. No candidate has
demonstrated a repeatable joint throughput and Tool execution-time improvement.

| Selection | Baseline | Fixed policy |
| --- | --- | --- |
| C0 | [baseline-c0.yaml](baseline-c0.yaml) | Linux schedules within the full assigned NUMA CPU pool; default shared LLC. |
| C2 | [baseline-c2.yaml](baseline-c2.yaml) | Original elapsed-time policy: after 1 s, try a 4-physical-core group with one thread per core. No MPAM partition. |
| B | [baseline-b.yaml](baseline-b.yaml) | Original ToolKB policy: predicted p50 strictly greater than 1 s requests a 4-physical-core / 8-logical-CPU group. No utilization cutoff, spillover or MPAM partition. |
| MPAM | [baseline-mpam.yaml](baseline-mpam.yaml) | Class-duration v1 (unmeasured): C0 CPU pool; tool-family rules plus ToolKB p50; 16/24/28-way nested limits with elapsed-time promotion. |

Host SMT remains enabled for all four. `tool_call_cpu_include_smt` changes
C2/B's binding group, not host SMT. C2/B use 0.25 s polling, at most two bound
VMs per group, and 10% pressure / two samples for expansion; B also requires
2 s accumulated pressure. B uses original preferred-group ordering after
binding-count selection. No available optimization group means immediate
fallback, never waiting for a slot. Group limits do not limit Tool execution
concurrency. Dependency installation is unrestricted by tool type.

MPAM class-duration v1 uses `mechanisms.placement.mpam_class_policy`:

| Family | Examples of prefix rules | p50 < 1 s | 1 <= p50 < 5 s | p50 >= 5 s |
| --- | --- | ---: | ---: | ---: |
| Test | `pytest`, `python -m unittest`, `cargo test`, `npm test` | 24 | 28 | 28 |
| Build | `make`, `cmake`, `ninja`, compilers, `cargo build` | 24 | 28 | 28 |
| Install | `pip install`, `python -m pip install`, `apt-get install`, `npm ci` | 16 | 24 | 28 |
| Search | `rg`, `grep` | 16 | 24 | 28 |
| Inspect | `ls`, `cat`, `head`, `tail`, `wc`, selected `git` subcommands | 16 | 24 | 28 |

The YAML lists every prefix. Rules match executable/module and leading argument
tokens, independent of repository, filename and remaining arguments; the longest
matching prefix wins. Absolute executable paths, leading environment assignments,
simple `env`, `command`, `exec`, `sudo -n`, `timeout DURATION`, `sh/bash -c/-lc`
and Python `-m` are recognized. Only the documented simple forms are unwrapped;
other wrapper options remain unknown. `cd` and assignment-only `export` are setup.
For `&&`, `||`, `;` and pipelines, use the largest requirement of all operations.
Ordinary file redirects and fd redirects such as `2>&1` are ignored for matching.
Any unknown operation, arbitrary script, shell expansion, here document, background job
or unsupported shell syntax makes the whole call unknown. It receives full LLC;
so does a known family with unavailable duration. Invalid available predictions
fail rather than being silently treated as short. There are no command hashes.

Allocation starts before exec. At each 0.25 s placement poll, the larger of the
pre-call prediction and elapsed time since host placement admission determines
the band. A mispredicted short install/search/inspect call moves to 24 ways at
1 s and 28 at 5 s; test/build moves to 28 at 1 s. Poll delays may delay promotion.
Elapsed time includes host-side launch overhead, not just guest CPU execution.
No extra KB query is made; the existing ToolKB duration p50 is reused. These
thresholds and way counts are design priors, not measured optima. Duration is
not a cache-footprint measurement. Testing/building gets a higher floor to avoid
aggressively constraining potentially cache-sensitive computation.

All active agent-tool calls in a Tool VM share the largest requested mask; an unknown call
explicitly requests full width. Completion recomputes the remaining requests;
non-exec operations such as filesystem access also request full width. Backend
maintenance is outside this call policy. Idle Tool VMs and all Runtime VMs use
full width. These are overlapping low-bit
allocation permissions, not private cache reservations: on this 28-way/70 MiB
host, 16/24/28 ways correspond to nominal 40/60/70 MiB accessible capacity.
Other VMs can compete for those ways, and existing cache lines may persist.
Only Tool vCPU threads are dynamically controlled; VMM/I/O threads are excluded.
There is no CPU-affinity narrowing, dependency concurrency cap, slot wait or
memory-bandwidth control. L3 priority is inherited, not tuned by this candidate.

`mpam_placement` records classes, prediction/source, reason, requested/effective
masks and elapsed promotions. Occupancy is sampled at most every 30 s, independently
of promotion. Missing MPAM capability or invalid hardware masks fail the run.
The former point-41 MPAM24equal configuration is preserved in
[archive](../archive/mpam24equal-20261216/); its results do not evaluate this design.

Resources, templates, arrivals, memory/snapshot policies, prediction artifact,
measurement and inference settings are identical across these four files.
The workload offers 1280 sessions over a fixed 1800 s measurement window, not
completion of all sessions. LLM latency comes from `serving_sim`, qwen36-r2,
8A x 2 clusters (16 engines), native scheduling/timing, `time_scale=1`,
`tpot_ms=null`, `decode_time_scale=null`. Responses come from trace; Tools run
in real VMs. Realized LLM queues can change with Tool timing.

The [manifest](manifest.json) records source inputs and digests. Original C2/B
placement parameters are retained; their new presets enable the same host
scheduler observation as C0/MPAM. These newly named, normalized inputs require
new qualification; historical receipts cannot qualify them. This catalog does
not change the separate Full1280 snapshot standard, which still selects C2.
Select an explicit filename; there is no ambiguous `baseline.yaml` alias.

## Use the existing workflow

From this repository's root on the prepared Kunpeng host, choose `c0`, `c2`,
`b` or `mpam`. Validate and inspect first (no VMs):

```bash
policy=c0
preset=configs/experiments/llc/kunpeng
args=(--baseline "$preset/baseline-$policy.yaml" --workload "$preset/workload.yaml")
bash scripts/clawbox experiment validate "${args[@]}" --inputs
bash scripts/clawbox experiment describe "${args[@]}" --json
```

For a future performance run, after reviewing those settings:

```bash
export CLAWBOX_NOFILE_LIMIT=65536 CLAWBOX_POLICY_PORT=18110 CLAWBOX_MODEL_GATEWAY_PORT=18111
results=/data/clawbox-llc-selected-results
run_id="full1280-llc-$policy-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$results"
receipt="$results/$run_id.qualification.json"
args+=(--host-config "$preset/host.yaml"
       --creation-standard /home/weitianc/.config/clawbox/standards/creation-145-20261108/manifest.json)
cli() { bash scripts/clawbox --sudo --output-root "$results" experiment "$@"; }
cli qualify "${args[@]}" --concurrency 16 --receipt "$receipt"
cli preflight "${args[@]}" --qualification "$receipt" --json
cli run "${args[@]}" --qualification "$receipt" --run-id "$run_id"
```

Run one policy at a time, with a new run ID and qualification for every changed
baseline/workload. Keep arrivals, budgets and GPU configuration fixed. This
catalog cleanup schedules no performance runs.

These inputs contain actual Kunpeng paths and asset identities. On another host,
follow [installation](../../../../docs/installation.md), save its actual settings,
adapt inputs, and qualify. Do not apply this host YAML blindly. Preserve official
kernel 6.6.0-145.1.28.165.oe2403sp1.aarch64, SMT, VGA isolation, IRQ batching/legacy
IRQFD, CubeAPI NOFILE >=65536 and at least 2560 actually Ready/unowned TAPs.
MPAM additionally needs boot-enabled `arm64.mpam`, mounted resctrl, 28-way L3
(at least 28 available ways for this preset). Enabling it requires host configuration and a coordinated
reboot. On a prepared host, changing policy/rules needs no image rebuild or
retraining. Changed predictor training inputs need new provenance and artifacts.

## Results and archived variants

[Study index](../history/README.md) and its [JSON](../history/runs-20261214-16.json)
label every run by policy, window, outcome and retention role. Original remote
runs are untouched. C0 is a control, C2/B are historical references, and MPAM is
an **implemented but unmeasured candidate**. Historical MPAM rows describe the archived designs only.

B75, B87.5, cross-LLC B, H70, T12, P1 and early hybrids are archived variants,
not additional baseline selections. The former P1 files are preserved byte for
byte in [archive](../archive/README.md). Low-level controls remain available for
explicitly designed custom experiments; changing them creates a custom version.

Report all-call and exit-code-zero throughput separately. Matched Tool latency
must state sample counts and exclusions. A terminal `failed` can mean unfinished
sessions at cutoff; inspect within-window faults, cleanup and window completion
independently. Qualification and hardware mask readback are not performance
acceptance. This reorganization runs neither real-VM qualification nor fresh-host
installation tests; those remain required for a future launch/new host.
