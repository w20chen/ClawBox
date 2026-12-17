> Deprecated on 2026-12-17. Historical procedure only. The current
> [MPAM preset](../../kunpeng/baseline.yaml) with `--llc-policy mpam` uses ClawTune estimates.
> Frozen inputs are in [the archive](../../archive/feedback-v1-20261217/).

# Adaptive MPAM feedback candidate

This historical candidate preceded the [current MPAM selection](../../MPAM_SELECTION.md).

Implemented research candidate; not a validated throughput optimization.
The first clean 32-session screen completed 18 full/restricted/full decisions:
none qualified for a provisional hold. This candidate is not promoted to a
default, and the predeclared repeat gate was not met. Frozen results live in
`.artifacts/mpam-feedback-20261216/`; the diagnostic uses resident replay with
zero LLM wait and must not be presented as Full1280 GPU16 evidence.
For reproduction use the [archived input](../../archive/feedback-v1-20261217/baseline-mpam.yaml) with the Kunpeng workload and host files through
`clawbox experiment`. CPU placement remains C0. No tool-type concurrency cap,
repository allowlist, duration prediction requirement or exact-command rule.

After five seconds of tool admission age, four single-call Tool VMs per LLC
form a guest-PMU cohort. The two largest LLC-miss-rate members share a pool tested
at 8 ways, then (if neither is harmed and no gain) 4 and 2, while peers keep all
28 ways. One shared donor pool per LLC is controlled. Four-second full/restricted/full windows, with one-second
settling, compare per-VM normalized instruction rates and CPI. Large baseline
drift, counter multiplexing, idle samples or cohort changes invalidate the probe.
LLC accesses/instruction must remain stable through the trial, and peers must
show lower misses/instruction as well as better CPI. Cohorts randomize equal-priority
VMs so grouped replay order does not select only one tool family.
When phase/cohort changes invalidate a trial, subsequent measurement windows
halve down to one second; sensitivity and gain requirements do not weaken.
Per-phase donor occupancy and bandwidth counters are recorded for diagnosis.
Two positive trials permit only a 30-second provisional hold before rechecking.
This is an online proxy, not measured tool throughput or statistical proof.
Completion and conflicting calls restore full width; short calls incur no dynamic
cache switch. Unknown commands remain eligible through observed runtime.

The host needs boot-enabled MPAM/resctrl, 28-way L3, and root access to guest-only
perf instructions/cycles/LLC-loads/LLC-load-misses on vCPU threads. Unsupported counters or
control errors fail explicitly. The small cohort bounds monitoring cost and
uses one mutable allocation group per LLC, not one group per tool. It measures
whole-VM vCPU activity, including guest background work. No memory-bandwidth
throttle or CPU-affinity change is made. Masks overlap; capacity is not reserved.

From the project root on the configured host:

```bash
export CLAWBOX_NOFILE_LIMIT=65536 CLAWBOX_POLICY_PORT=18110 CLAWBOX_MODEL_GATEWAY_PORT=18111
preset=configs/experiments/llc/kunpeng
args=(--baseline configs/experiments/llc/archive/feedback-v1-20261217/baseline-mpam.yaml --workload "$preset/workload.yaml" --host-config "$preset/host.yaml" --creation-standard /home/weitianc/.config/clawbox/standards/creation-145-20261108/manifest.json)
bash scripts/clawbox --sudo experiment validate "${args[@]}"
bash scripts/clawbox --sudo experiment qualify "${args[@]}" --concurrency 16 --receipt /tmp/mpam-feedback-qualification.json
bash scripts/clawbox --sudo experiment preflight "${args[@]}" --qualification /tmp/mpam-feedback-qualification.json
```

Use the same arguments with `experiment run --run-id NEW_ID`; owned cleanup uses
`experiment abort NEW_ID`. Changing feedback settings needs a new run ID and
qualification, not a template rebuild, KB retraining or host apply on an enabled
host. `feedback.enabled: false` disables sampling and perturbations for an explicit
full-width diagnostic control. Results and validation are kept separately in
`.artifacts/mpam-feedback-20261216/`. An existing-host test is not fresh-install proof.
