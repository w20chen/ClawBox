# Kunpeng LLC policies: C0 (default), C2, B and MPAM feedback-v1

Only these four strategies are retained. All other LLC/MPAM variants are
[deprecated](../DEPRECATED.md), with historical inputs/results preserved.
The CLI requires an explicit baseline file; C0 is the documented default and
also the CPU policy in the maintained Full1280 baseline. The schema default
is already C0. There is no implicit baseline-file selection.

| Policy | Baseline | Fixed behavior |
| --- | --- | --- |
| C0 (default) | [baseline-c0.yaml](baseline-c0.yaml) | Linux schedules vCPUs in their full assigned NUMA CPU pool; shared full LLC. |
| C2 | [baseline-c2.yaml](baseline-c2.yaml) | After one second of admission age, try four physical cores with one logical thread per core. No MPAM partition. |
| B | [baseline-b.yaml](baseline-b.yaml) | ToolKB p50 strictly above one second requests four physical cores with both SMT threads (eight logical CPUs). No fixed utilization cutoff or spillover. |
| MPAM feedback-v1 | [baseline-mpam.yaml](baseline-mpam.yaml) | C0 CPU pool, full 28-way LLC by default; online guest-PMU trials and bounded holds. |

Host SMT stays enabled for all four. C2/B change affinity, not VM vCPU count,
core ownership or host SMT state. Each binding group admits at most two bound
VMs; unavailable optimization slots fall back immediately without waiting.
C2/B poll every 0.25 seconds and expand to the full pool after CPU PSI reaches
10% for two consecutive samples; B additionally requires two accumulated seconds.
B uses least binding count, previous-group preference, then lower utilization.
Dependency installation has no tool-specific concurrency cap.

MPAM samples four single-call VMs per LLC after five seconds of admission age.
The two highest-miss-rate VMs share an eight-way trial pool; peers retain all
28 ways. Full/restricted/full windows check rate gain, peer CPI/misses and
bounded losses. Two accepted trials permit a 30-second hold before rechecking.
Four/two-way trials require the preceding donor-loss guard to pass. Invalid
evidence, completion or conflicting calls restores full width. No tool-name,
exact-command or predicted-duration gating is used. Masks overlap, so this
does not reserve private cache capacity or limit memory bandwidth.
See [feedback settings and requirements](../candidates/feedback-v1/README.md).
Its completed diagnostic accepted zero holds; stable throughput gain is unproven.

All four inputs share workload, templates, resources, memory/snapshot policy,
prediction artifacts, observation and GPU settings. The workload offers 1280
sessions with a 1800-second measurement window; this does not mean all sessions
finish. GPU timing is native serving_sim, 8A x 2 clusters (16 engines), with
null TPOT/decode overrides. Historical results are not a matched evaluation
of these newly assembled inputs. Qualification must use the current source.

From the project root on a configured Kunpeng host:

```bash
policy=c0  # c0 (default), c2, b, mpam (feedback-v1)
preset=configs/experiments/llc/kunpeng
args=(--baseline "$preset/baseline-$policy.yaml" --workload "$preset/workload.yaml")
bash scripts/clawbox experiment validate "${args[@]}" --inputs
bash scripts/clawbox experiment describe "${args[@]}" --json
```

For a separately authorized future run:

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
# Stop and clean only this run when needed:
# cli abort "$run_id"
```

Changing policy/settings requires a new run ID and qualification, not an image
rebuild or retraining. MPAM requires boot-enabled arm64.mpam, mounted resctrl,
28-way L3 and supported guest PMU counters; enabling boot support requires
coordinated host configuration/reboot. Existing enabled hosts need no host apply.
Keep the official145 kernel, display-off boot configuration, creation standard,
CubeAPI NOFILE >=65536 and at least 2560 actually Ready/unowned TAPs for Full1280.
Host paths/template IDs are Kunpeng-specific; follow installation documentation
and qualify actual assets on a new host. No real-VM experiments are resumed
by this catalog update; current C0 default revision requires qualification.

The [manifest](manifest.json) pins input hashes, default and deprecated status.
[Historical results](../history/README.md) and frozen archived inputs are retained.
All-call and successful-call throughput must be reported separately; matched
latency must state sample coverage. Selection does not establish performance gains.
