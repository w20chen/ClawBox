# Paper12 on kunpeng

This is the single maintained Full1280 profile. Use [baseline.yaml](baseline.yaml),
[workload.yaml](workload.yaml) and [host.yaml](host.yaml) together.
[manifest.json](manifest.json) records file hashes, version pins and storage
targets for review. The CLI reads the YAML. The manifest and previous
qualification are historical evidence. Preserve the actual resolved configuration,
binary hashes and receipts with every run.

## Default and comparison choices

| Area | Selected behavior | Controlled alternatives |
| --- | --- | --- |
| Submission | 1,280 fixed offsets, round-robin SWE-rebench, seed 20261025, one 900 s window | Change load separately. Preserve the offset prefix for screening. |
| CPU | Two NUMA pools, load-aware placement, C0, QoS off | Use `--llc-policy c2`, `b` or `mpam` on the same files. Keep the selection through qualification and run. |
| Memory | LOW/HIGH of 376/384 GiB on node 0 and 464/472 GiB on node 1, 500 GiB capacity each before local reserve, 100 GiB shared WARM | Admission leaves 16,640 MiB for startup headroom. Pressure borrowing competes with snapshots. |
| GPU | 2 × 6A, qwen36-r2, calibrated timing, ThunderAgent | Native and Continuum require compatible collaboration settings. Requalify after any change. |
| Coordination | CPU-KV, all signals, 5 s pause horizon, demand-driven lending, native KV order, no Return Cache | Compare information levels under the same resource budget. The five-method generator selects raw storage and uses joint-kv with a cache in its enhanced arms. |
| VM | Predicted Tool admission, GPU-aware reclaim, amortized Runtime checkpoint, ETA with pressure-based quantile | For ETA off use raw increments in both arms. For prefetch vary the zero MiB budget separately. |
| Storage | Shared SSD, direct reads, Tool increments in WARM if a fresh return forecast is within 30 s and space permits | Use the cold, prefetch and predictive controls to test placement, fault history and compression. |
| Resume | Home node | Peer migration requires a separate two-device calibration. |

The previous [16-engine and LLC profiles](../../../../archive/experiments/README.md)
are historical. The simulator uses logical CPUs 240 and 242 so its two
processes occupy separate physical cores on this machine. Confirm the SMT map
and lag on the run host. Check the snapshot library digest and prewarmed Tool
images before use. The workload can override Tool template and VM size by case.

These watermarks reflect the available memory on the shared host during
screening. The extra 16 GiB of ordinary budget and startup headroom cancel
for new admissions. This leaves space for speculative restores when the
ordinary budget would otherwise block them. This is a policy threshold.
The machine still has to supply the memory. Review physical headroom and
pressure on both nodes before reusing this profile.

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

## Before a run

1. Check the shared SSD projection against the 85% limit, the WARM tmpfs
   and the pinned input hashes. Keep the verified template and workload
   files under `/data/clawbox-full1280-validation-20261225`. The collector
   is in the images. Reinstalling an overlay would change the startup cost.
2. Follow the [control guide](../../../../docs/full1280-controls.zh-CN.md).
   For the one-hour window derive `--variant full --seconds 3600` and a fresh
   output directory. Validate, qualify and run with the derived pair.
3. Check both simulator configs, native failures and late completions,
   the full window, dispatches and cleanup. Report completed agent tools
   by scope, workload flags, failures and unfinished work separately.
   Pass the finalized `gpu-service` directory to the audit with `--gpu-root`.
   Check the per-cluster Runtime signal timings and ThunderAgent yield
   decisions separately from service-wide forecast counts.
