# ClawBox

ClawBox runs controlled experiments on virtual machines used by coding agents.
It starts standalone CubeSandbox sessions, uses ClawTune predictions and
measurements, and compares when work starts, where it runs, and when VM state is
saved or restored.

Each session contains a Runtime VM running OpenClaw and a Tool VM executing task
commands. Configure and run experiments through `clawbox experiment`.

## Start here

- [Install a host](docs/installation.md): install CubeSandbox, import images,
  register templates, and verify the VM path.
- [Run experiments](docs/guide.md): configure comparisons, train predictions,
  validate, launch, resume, and clean up.
- [Prepare workloads](docs/workloads.md): import recordings, build task images,
  refresh collectors, prove template sharing, and cache downloads.
- [Command and configuration reference](docs/reference.md): commands, fields,
  units, defaults, and requirements.
- [Read results](docs/results.md): artifacts, completion endpoints, logging,
  and overhead attribution.
- [Execution model](docs/design.md): VM execution, prediction, memory accounting,
  CPU and NUMA placement, snapshots, and hardware counters.
- [Option relationships](docs/option-relations.md): configuration ownership,
  prerequisites, and supported mechanism combinations.

The smallest inputs are
[`baseline`](examples/baselines/neutral.yaml) and
[`workload`](examples/workloads/smoke.yaml). The workload refers to
[`smoke.jsonl`](examples/traces/smoke.jsonl). See the
[example index](examples/README.md) for configuration and supporting assets.

The selected kunpeng Full1280 defaults are the maintained
[baseline](configs/experiments/full1280/kunpeng/baseline.yaml) and
[workload](configs/experiments/full1280/kunpeng/workload.yaml), with source and
host asset references in the [manifest](configs/experiments/full1280/kunpeng/manifest.json).
They use 16 GPU engines and retained collector templates. Full1280 and all four
LLC presets use load-aware initial placement.
They still validate [physical template sharing](docs/workloads.md#prove-template-sharing).
The paths refer to assets on kunpeng. Use the generic examples above for a new host.

The [paper12 comparison](docs/guide.md#full1280-paper-comparison-on-kunpeng)
uses 12 engines, ThunderAgent with `cpu-kv`, C0 and two node-local SSDs.
CPU forecasts guide pause ranking and reservation lending. KV block order stays native.
Cost-aware resume requires an applied peer receipt and measured calibration. Compare variants
within that profile to isolate a single mechanism.

For CPU/LLC comparisons, use one [shared baseline for C0, C2, B and MPAM](configs/experiments/llc/kunpeng/README.md).
**C0 is the default**, including the maintained Full1280 baseline. MPAM selects
`clawtune-predictive-v1`; all other LLC/MPAM variants are [deprecated](configs/experiments/llc/DEPRECATED.md).
They share one workload; their [experiment index](configs/experiments/llc/history/README.md)
separates retained references from archived variants and unproven performance claims.
These optional policies do not replace the Full1280 snapshot standard above.

Use [LS/BE CPU scheduling](docs/reference.md#lsbe-cpu-qos) to measure how
background work affects latency-sensitive sessions. It defaults to off.
Keep C0 fixed when isolating this effect from LLC placement.

From a configured checkout:

```bash
bash scripts/clawbox experiment --help
bash scripts/clawbox experiment host check "$HOME/.config/clawbox/host.yaml"
```

Continue with the [smoke experiment](docs/guide.md#2-run-a-smoke-experiment).

Use `experiment schema baseline` and `experiment schema workload` for the complete public field catalog and each
subcommand's `--help` for current options. Generated results, host audits,
credentials, prompts, and local research files are intentionally ignored by
Git. Checked-in examples and canonical traces are repository assets.
