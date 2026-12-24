# Paper12 on kunpeng

This is the single maintained Full1280 profile. Use [baseline.yaml](baseline.yaml),
[workload.yaml](workload.yaml) and [host.yaml](host.yaml) together.
[manifest.json](manifest.json) records file hashes, version pins and storage
targets for review. The CLI reads the YAML and the applied storage receipt.
It does not apply the manifest. Preserve the actual resolved configuration,
binary hashes and receipts with every run.

## Default and comparison choices

| Area | Selected behavior | Controlled alternatives |
| --- | --- | --- |
| Submission | 1,280 fixed offsets, round-robin SWE-rebench, seed 20261025, one 900 s window | Change load separately. Preserve the offset prefix for screening. |
| CPU | Two NUMA pools, load-aware placement, C0, QoS off | Use `--llc-policy c2`, `b` or `mpam` on the same files. Keep the selection through qualification and run. |
| Memory | 448/480/500 GiB per node before 256 MiB local reserve, 100 GiB shared WARM | Pressure borrowing competes with snapshots. Keep the pool fixed. |
| GPU | 2 × 6A, qwen36-r2, calibrated timing, ThunderAgent | Native and Continuum require compatible collaboration settings. Requalify after any change. |
| Coordination | CPU-KV, all signals, 5 s pause horizon, demand-driven lending, native KV order, no Return Cache | Compare information levels under the same resource budget. The five-method generator selects raw storage and uses joint-kv with a cache in its enhanced arms. |
| VM | Predicted Tool admission, GPU-aware reclaim, amortized Runtime checkpoint, ETA with pressure-based quantile | For ETA off use raw increments in both arms. For prefetch vary the zero MiB budget separately. |
| Storage | Local SSD per node, shared Tool increments if a valid return forecast is within 30 s and space permits, direct reads | Raw and predictive are separate storage modes. Recalibrate by mode. |
| Resume | Cost-aware for fully paused pairs, strictly over 0.25 s predicted saving | Compare home and load-aware on the same two SSDs. |

The previous [16-engine and LLC profiles](../../../../archive/experiments/README.md)
are historical. The simulator uses logical CPUs 240 and 242 so its two
processes occupy separate physical cores on this machine. Confirm the SMT map
and lag on the run host. Check the snapshot library digest and the Tool
archive before use. The workload can override Tool template and VM size by case.

## Restore queue estimate

Paper12 starts with 4 seconds per missing VM. In the 2026-12-14 12-engine
900-second runs, the P90 restore admission waits were 3.95 s (demand, 524
restores) and 4.49 s (opt, 514 restores). These were home restores on raw
storage. Use them as a starting estimate only. The first observation in
each NUMA domain, role and size group replaces the estimate. Subsequent
predictions use the P90 of up to 32 recent samples.

## Before a run

1. Follow the [storage guide](../../../../docs/guide.md#cross-node-resume-study).
   Bind two verified devices, check capacity including the 85% limit and
   match WARM to the host. Verify the applied network against the manifest.
   The target of 400,000 Mbit/s per direction with 0 ms added delay and MTU
   1500 limits aggregate TCP traffic. Disk and CPU costs still apply.
2. For initial calibration use a temporary copy with `resume_policy: home`
   and no `peer_storage.restore_calibration`. Keep the two SSDs. Measure
   missing-payload throughput in both directions, import per VM, native restore
   and blocked wait. Bind the measurements to the applied receipt SHA-256.
   No sample costs or single-disk fallback are supplied.
3. Follow the [Paper12 run guide](../../../../docs/guide.md#full1280-paper-comparison-on-kunpeng).
   Check both simulator configs, the full window, dispatches and cleanup.
   Report completed agent tools by scope, failures and unfinished work separately.
