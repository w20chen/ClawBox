# Paper12 on kunpeng

This is the single maintained Full1280 profile. Use [baseline.yaml](baseline.yaml),
[workload.yaml](workload.yaml) and [host.yaml](host.yaml) together.
[manifest.json](manifest.json) records file hashes, version pins and storage
targets for review. The CLI reads the YAML. The manifest and previous
qualification are historical evidence. Preserve the actual resolved configuration,
binary hashes and receipts with every run.

## Paper12 configuration

Use [the six-arm comparison](../../../../docs/full1280-controls.zh-CN.md)
to derive A through F in separate output directories. All use 1,280
explicit arrivals, the same 502 SWE-rebench cases, seed 20261025, C0,
predicted Tool admission, two 6A clusters with calibrated timing and the
same templates and resource budgets. The screen is 900 s. Use 3,600 s
for the paper runs.

| Resource | Setting |
| --- | --- |
| Compute | Two 500 GiB NUMA domains. LOW/HIGH 420/428 GiB on each. Startup headroom 16,640 MiB. |
| Shared memory | 100 GiB for pressure borrowing and hot snapshots. |
| GPU | Qwen36-r2 on two 6A clusters. No Return Cache. |
| Replay | Collector in the Tool image, five pinned system-Python cases and the prepared preflight bundle. |

F combines CPU-KV scheduling with decode-state retention, bounded priority
for cached continuations and a prefill watermark checked at each ordinary queue head,
a 5 s pause horizon, GPU-aware reclaim, pressure-aware ETA preparation,
amortized Runtime checkpoints and home restore. It uses direct SSD reads,
background block compression and placement by expected next use. A uses native GPU scheduling without cross-device signals
or VM swapping. B and C retain resident sandboxes with ThunderAgent, without
and with CPU feedback respectively. D and E retain F's swap policy with native
and ThunderAgent scheduling respectively, both without CPU feedback.
Keep the six arms on one build.

The previous [16-engine and LLC profiles](../../../../archive/experiments/README.md)
are historical. The simulator uses logical CPUs 240, 242, 244, 246, 248, 250, 252 and 254 so its two
processes occupy separate physical cores on this machine. Confirm the SMT map
and lag on the run host. Check the snapshot library digest and prewarmed Tool
images before use. The workload can override Tool template and VM size by case.

Verify the host's available memory and pressure on both nodes before each run.
Changing a budget or placement requires a new qualification and run ID.

## Restore queue estimate

Paper12 starts with 4 seconds per missing VM. In the 2026-12-14 12-engine
900-second runs, the P90 restore admission waits were 3.95 s (demand, 524
restores) and 4.49 s (opt, 514 restores). These were home restores on raw
storage. Use them as a starting estimate only. The first observation in
each NUMA domain, role and size group replaces the estimate. Subsequent
preparation budgets use the P90 of up to 32 recent samples. Runtime estimates
sent to the GPU use separate preparation and demand histories. A promoted
request contributes only the time from promotion to readiness to the demand
history. The estimate uses the median or P75 under contention.

When no sampled Tool covers the LOCAL creation gap, Paper12 can save an
idle, unshared Runtime alone on its first save. It requires more measured
useful bytes per estimated second of both checkpoint and round trip.
Otherwise Tool goes first. Inspect `sandbox_paused.victim_selection.primary_role`.
Before saving Runtime, Paper12 checks the earliest fresh forecast again.
It saves Runtime only if the remaining time covers its checkpoint, the
pair's preparation lead and more than one second of released memory.
The lead includes admission, restore, readiness and a safety margin.
Without a fresh forecast Runtime stays resident. This check cannot guarantee
one second of actual release because subsequent forecasts can change.

## Before a run

1. Check the shared SSD projection against the 85% limit, the WARM tmpfs
   and the pinned input hashes. Keep the template sharing proof at
   `/data/clawbox-full1280-validation-20261225/template-base-sharing.json`.
   Use the pinned bundle and direct library in the baseline. The collector
   is in the images. Reinstalling an overlay would change the startup cost.
2. Follow the [control guide](../../../../docs/full1280-controls.zh-CN.md).
   For the one-hour window derive `--variant F --seconds 3600` and a fresh
   output directory. Validate, qualify and run with the derived pair.
3. Check both simulator configs, native failures and late completions,
   the full window, dispatches and cleanup. Report completed agent tools
   by scope, workload flags, failures and unfinished work separately.
   Pass the finalized `gpu-service` directory to the audit with `--gpu-root`.
   Check the per-cluster Runtime signal timings and ThunderAgent yield
   decisions separately from service-wide forecast counts.
