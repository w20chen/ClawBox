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

[Paper12 on kunpeng](configs/experiments/full1280/paper12/README.md) is
the single maintained experiment profile. It offers 1,280 sessions over a
900-second measurement window. Two 6A clusters simulate 12 GPU engines
with ThunderAgent and CPU-KV feedback. The default CPU policy is C0.
Select C2, B or MPAM with `--llc-policy` on the same inputs.

Follow the [run guide](docs/guide.md#full1280-paper-comparison-on-kunpeng).
Cost-aware resume requires two independently provisioned SSD domains, an
applied receipt and measured calibration. Each run needs fresh qualification.
[Archived experiments](archive/experiments/README.md) retain the old
16-engine profiles and historical results.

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
