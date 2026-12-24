# Kunpeng MPAM-P1

This is the final MPAM implementation selected for the December LLC study.
Its performance acceptance is recorded in `manifest.json`; selection does not
mean that a throughput improvement has been demonstrated. It does not replace
the default Full1280 standard.

Point 29 did not meet the joint throughput and execution-time goal. This preset
is retained for reproducibility, not recommended as a throughput improvement.

The three YAML files are byte-identical copies of point 29's frozen inputs.
The baseline's inherited display name is retained to preserve its digest.
Use this preset only on the prepared Kunpeng host with the recorded assets.
For another host, follow the [installation guide](../../../../docs/installation.md),
configure its actual assets and topology, and qualify with a new run ID.

| Decision | Fixed behavior |
| --- | --- |
| CPU scheduling | C0: Linux schedules vCPUs in their full selected NUMA CPU pool. Host SMT stays enabled. `tool_call_cpu_include_smt: false` is inactive for this MPAM policy; it does not disable host SMT. |
| Default LLC | Runtime and unmatched Tool calls use all 28 ways, priority 0. There is no `'*'` rule. |
| Historical rules | The 70 exact UTF-8 command SHA-256 rules in `baseline.yaml` take precedence: 29 request 28 ways and 41 request 4 ways. They are frozen before evaluation, not learned from the evaluation result. |
| Tool-name fallback | `apt-get`, `pip3`, `pytest`, `py.test`, `python3`: 28 ways, L3PRI 3. `find`, `git`: low 4 ways, L3PRI 0. Unmatched commands keep the default. |
| Activation | At least 1 second after host placement admission, checked every 0.25 seconds. This is not exactly 1 second of guest execution. No arrival-rate gate. |
| Allocation scope | All vCPU threads of the Tool VM share its resctrl group. This is allocation permission, not reserved cache capacity or guest-process isolation. Unmatched concurrent calls can inherit another call's allocation. Conflicting explicit requests use shared full width. |
| Release | On call completion, recompute the VM's group from remaining requests; with none left, restore the default. Remove run-owned groups at cleanup. |
| Observation | Read occupancy at most once every 30 seconds while active. Policy errors propagate. |

The editable fields are under `mechanisms.placement`. Their units, defaults and
requirements are in the [option reference](../../../../docs/reference.md#tool-call-cpu-placement).
The 70 exact rules come from the prior command profiling artifact
`/data/clawbox-mpam-20261214-01/resume02/evidence/profile20-frozen.json`.
It selected 29 sensitive and 41 insensitive commands, leaving 348 short and
113 uncertain commands unclassified. This is a fixed historical classifier;
the current implementation does not continuously learn or resize partitions.
Changing a rule or timing requires a new run ID and qualification; an already
prepared MPAM host needs no image rebuild or retraining. Enabling MPAM at boot
requires host configuration and a coordinated reboot.

For comparison, C0 uses the full CPU pool and shared LLC; C2 narrows long-running
calls to four physical cores with one thread per core after one second; B uses
ToolKB p50 strictly greater than one second to request four physical cores with
both SMT siblings. B uses its frozen slot/load/pressure rules. C2 and B do not
partition LLC. No comparison point changes the host's SMT setting.

## Reproduce with the existing workflow

On the prepared Kunpeng host, use the recorded implementation checkout. The
current point has already passed its own 16-session real-VM qualification and
preflight. The commands below are for a future explicitly requested run; they
do not describe an additional run scheduled by this study.

```bash
cd /data/clawbox-mpam-20261214-01/source20
export CLAWBOX_NOFILE_LIMIT=65536 CLAWBOX_POLICY_PORT=18110 CLAWBOX_MODEL_GATEWAY_PORT=18111
preset=/home/weitianc/.config/clawbox/standards/mpam-p1-20261216
results=/data/clawbox-mpam-20261214-01/results
run_id="full1280-mpam-p1-$(date -u +%Y%m%dT%H%M%SZ)"
receipt="$results/$run_id.qualification.json"
args=(--baseline "$preset/baseline.yaml" --workload "$preset/workload.yaml"
      --host-config "$preset/host.yaml"
      --creation-standard /home/weitianc/.config/clawbox/standards/creation-145-20261108/manifest.json)
cli() { bash scripts/clawbox --sudo --output-root "$results" experiment "$@"; }
cli validate "${args[@]}"
cli qualify "${args[@]}" --concurrency 16 --receipt "$receipt"
cli preflight "${args[@]}" --qualification "$receipt" --json
cli run "${args[@]}" --qualification "$receipt" --run-id "$run_id"
```

Keep the official 145 kernel, `arm64.mpam`, mounted resctrl with 28-way L3 and
L3PRI support, SMT enabled, verified VGA isolation, IRQ batching/legacy IRQFD,
at least 2560 Ready/unowned TAPs and CubeAPI NOFILE >= 65536. The host YAML is
the actual study input, not a complete description of boot state; do not apply
it blindly to reconfigure a shared machine. Use the existing host recovery and
preflight checks. Preserve unrelated workloads and old templates.

The workload fixes original arrivals, LLM timing, resource budgets and native
GPU16 timing (8A x 2, simulator `ab16142d`). Its measurement window is 1800
seconds, not completion of every one of the 1280 sessions. Inspect the run's
`summary.json` and `run-state.json`: a window cutoff can leave unfinished
sessions and a failed terminal state. Verify `cleanup_verified`, distinguish
within-window errors from cutoff, and exclude events after the window from
performance analysis. Qualification on this existing host is not evidence of
a fresh-machine installation.
