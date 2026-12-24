> **DEPRECATED (2026-12-17):** historical reproduction only. Use C0 by default
> or the retained MPAM clawtune-predictive-v1. This notice supersedes earlier selection labels.
> See [deprecation record](../../DEPRECATED.md).

# Pressure-duration MPAM candidate

This experimental candidate keeps C0 CPU scheduling and all existing workload,
GPU, memory and concurrency settings. It is not a demonstrated speedup or a
replacement for the four retained presets. Use `baseline.yaml` with the retained
Kunpeng `workload.yaml` and `host.yaml` through `clawbox experiment`.

The 2026-12-16 Full1280 30-minute evaluation had 3.30% lower successful throughput
than historical C0, despite shorter matched successful exec latency. Light-load
and heavy-load control were exercised; retain this as a research candidate, not
a recommended performance setting. See the
[evaluation report](../../../../../.artifacts/mpam-pressure-eval-20261216/RESULTS.md).

Each LLC domain enters protection after two consecutive 0.25-second samples with
CPU utilization at least 70%, eight active Tool VMs, and two active protected
Tool VMs. A protected VM has a recognized test/build/install call whose predicted
p50 or observed admission age is at least five seconds. These families are
explicit cache-demand priors, not measured cache sensitivity. Search/inspection
calls do not activate protection even when long. Utilization is a contention
gate; it does not measure LLC pressure or physical-core capacity under SMT.

Protection ends at CPU utilization <=50%, insufficient active/protected VMs,
or missing load observations. Admissions reject observations older than one
second. State is independent per LLC domain and never queues tools for slots.

While enabled, recognized calls with p50 <1 second and admission age <1 second
use low-bit masks: test/build 24 ways, installation 16, search/inspection 8.
All other calls, including unknown commands, missing predictions, non-exec tools,
medium/long calls and Runtime VMs, retain all 28 ways. Known calls with missing
predictions can become protected after five seconds of observed admission age.
The full pool overlaps the restricted pools: long tools lose no permitted ways,
but their capacity is not reserved. Neither bandwidth nor L3 priority is changed.
Composite and concurrent requests take the largest permission; any full-width
request requires full width for the VM. The included YAML lists all prefix rules.

An overrun restores full width on the next placement poll; age includes host
launch delay. A restricted VM can retain its mask while idle for at most 0.5 s
plus a poll delay, allowing consecutive same-class calls to avoid writes. Unknown
or longer next calls restore full width before execution. Idle retention applies
to guest background vCPU work too. Runtime and VMM/I/O threads are not restricted.
This optimization does not remove the cost of required membership changes.

Groups and masks are configured once before the workload. Membership operations
hold a per-VM lock, not the shared metadata lock. Hardware errors propagate;
the experiment must not report a policy success after an assignment failure.
`pressure`, `switch`, `assign` and `adjust` events record load, gates, actual
changes and switch cost. Occupancy sampling remains diagnostic, every 30 seconds.

## Run on the prepared Kunpeng host

From the repository root in a fresh shell:

```bash
export CLAWBOX_NOFILE_LIMIT=65536 CLAWBOX_POLICY_PORT=18110 CLAWBOX_MODEL_GATEWAY_PORT=18111
candidate=configs/experiments/llc/candidates/pressure-duration-v1
preset=configs/experiments/llc/kunpeng
results=/data/clawbox-mpam-pressure-results
run_id="full1280-mpam-pressure-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$results"
args=(--baseline "$candidate/baseline.yaml" --workload "$preset/workload.yaml"
      --host-config "$preset/host.yaml"
      --creation-standard /home/weitianc/.config/clawbox/standards/creation-145-20261108/manifest.json)
cli() { bash scripts/clawbox --sudo --output-root "$results" experiment "$@"; }
cli validate "${args[@]}"
cli qualify "${args[@]}" --concurrency 16 --receipt "$results/$run_id.qualification.json"
cli preflight "${args[@]}" --qualification "$results/$run_id.qualification.json" --json
cli run "${args[@]}" --qualification "$results/$run_id.qualification.json" --run-id "$run_id"
```

Host prerequisites and recovery are the same as the retained MPAM preset. These
changes require a new run ID and qualification, but no host apply, template
rebuild or KB retraining on an already enabled MPAM host. Parameter defaults,
units and constraints are in `docs/reference.md`. No clean-host installation
claim is made by an existing-host experiment.
