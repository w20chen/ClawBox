# Command and configuration reference

Use the [experiment walkthrough](guide.md) for command order and the
[installation guide](installation.md) for host setup and update requirements.
This page describes the baseline/workload interface. The complete machine-readable
field catalog and command flags are available from the installed code:

```bash
bash scripts/clawbox experiment schema baseline > /tmp/clawbox-baseline-schema.json
bash scripts/clawbox experiment schema workload > /tmp/clawbox-workload-schema.json
bash scripts/clawbox experiment --help
bash scripts/clawbox experiment resolve --help
```

Defaults below are model defaults. Only explicit values in the two files replace
them; host profiles do not override them. Unknown fields and invalid
combinations fail validation. `SPEC` below means `--baseline baseline.yaml
--workload workload.yaml`, or a positional internal snapshot produced by `resolve`.
Explicit recorded-trace and snapshot-branching case `source_reference` paths
are relative to workload.yaml, including synthetic branching cases. They are
frozen as absolute paths; changing the shell directory does not change the input.

## Commands

`clawbox experiment` is the public experiment interface. Prefer `launch` with a
baseline/workload pair; `qualify`, `run` and `resume` belong to the same workflow.
The worker module is internal to the supervisor.

All commands in this table follow `bash scripts/clawbox experiment`.
Use wrapper option `--sudo` before `experiment` for privileged VM/host operations.
Root option `--output-root DIRECTORY` also precedes `experiment`.
SSH policy admission and completion reuse one HTTP connection per invocation
when it remains open; each request retains its own timeout. A closed idle
connection is replaced, and transport retries retain the same execution ID.
HTTP rejections are not retried or redirected. The worker precompiles the
stdlib-only shim once per Runtime using that guest's Python; compilation failure
fails setup. These are internal transport optimizations with no policy or
prediction-setting changes. Deploy worker changes with a new run ID; existing
templates can be reused without host apply or retraining.
Session observers activate on the first execution hook, so unused plugin
registrations do not create additional preview requests or heartbeat snapshots.
This plugin change requires a Runtime image rebuild and a new run ID; it does
not change the prediction model or require retraining.
The ClawTune model proxy caches its HTTPX TLS context for the process lifetime;
certificate verification remains enabled and clients/cookies remain request-local.
CA file or `SSL_CERT_FILE` / `SSL_CERT_DIR` changes require a sidecar restart.
Deploy with an updated ClawTune source, Runtime image refresh, qualification and
a new run ID; no Tool image rebuild, host apply or retraining is needed.
Host-KB messages retain full schema, body-size and command-digest validation.
The compiled validator is cached per schema and resolves only bundled schemas;
`jsonschema-rs==0.63.2` is installed by the project and image build. Upgrades to
this path require updated host dependencies, a Runtime image rebuild and a new
run ID, but no host apply or KB retraining.
Use `--sudo` for `collect` and `report` when the run was launched as root, because
they rewrite result artifacts.

| Command | Purpose and main options |
| --- | --- |
| `prepare DIRECTORY --baseline B --workload W --machine-env M` | Create editable copies plus `experiment.sh` bound to the selected checkout, environment and output root. Optional `--host-config H`, `--creation-standard S`; never overwrite. Does not apply settings or validate live readiness. |
| `preflight SPEC [--json] [--qualification FILE]` | Aggregate read-only launch checks and remedies; exit 0 if ready, 2 for failed checks, 1 for configuration/read errors. An explicit invalid receipt fails; without one, launch decides reuse/qualification. |
| `schema baseline\|workload` | Print the full editable JSON Schema, including defaults and constraints. |
| `host inspect` | Read NUMA topology, CPUs, and memory. |
| `host init FILE [--detect] [--from-profile PROFILE]` | Write a new editable host YAML; existing files are preserved. |
| `host check FILE` | Check the plan and prerequisites without applying it. |
| `host apply FILE [--profile PROFILE]` | Apply a reviewed plan on an idle host; default profile is `~/.config/clawbox/host.json`. |
| `host recover FILE --profile PROFILE [--apply] [--timeout-seconds 1200]` | Preview reboot recovery; explicit apply starts CubeAPI/CubeMaster dependencies and Cubelet/egress in dependency order, waits for heartbeat, then runs host apply and its VM probe. Timeout is a positive integer in seconds for service readiness, separate from host apply. Refuses occupied/leased VM domains. |
| `host clean [--apply]` | Preview or remove recognized crash dumps; `--root`, `--older-than-hours` (24), `--min-size-mib` (100). |
| `setup` | Direct single-compute-node setup using template/node and LOCAL/WARM options; the editable `host` workflow is preferred. |
| `images [--role runtime\|sandbox]` | Build/register integration images using an existing profile. Repeat `--role` or omit it for both. |
| `resolve SPEC --output FILE` | Freeze effective settings without starting VMs; refuses existing outputs. |
| `import-trace SOURCE --output FILE` | Convert a recording to replay schema 6; workspace mapping and `--python` are optional. |
| `import-corpus SOURCE --output DIRECTORY` | Import unique tasks; optional `--count`, repeated `--prefer`, workspace mapping, and `--python`. |
| `prepare-serving-sim SPEC --output DIRECTORY` | Prepare a new GPU catalog and CPU binding manifest from selected replay cases. Optional `--source-map FILE` maps case IDs to original format-5 paths; relative paths use that JSON file's directory. Existing output directories are rejected. |
| `trace FILE` | Inspect a replay without creating VMs. |
| `validate SPEC [--inputs]` | Validate the design; `--inputs` also parses and hashes workload/prediction inputs. |
| `describe SPEC [--json]` | Show VM shapes, policies, budgets, and arm count. JSON also includes inference settings, simulator CPU/port assignment and configuration ownership. |
| `plan SPEC` | Print the expanded trial matrix. |
| `doctor SPEC [--probe-vm]` | Check services, templates, and resources; optionally probe a real VM. |
| `prove-template-sharing SPEC --output FILE` | Prove physical RAM-base sharing; `--artifact-root`, repeated `--resume-result`. Reuses matching template IDs from prior raw proofs and retains their file hashes; replaced IDs are omitted. |
| `qualify SPEC [--concurrency N] [--receipt FILE]` | Run capability/case probes and save a reusable receipt. |
| `launch SPEC [--run-id ID] [--detach]` | Validate, qualify as needed, and run/resume. Also accepts `--apply-host HOST.yaml`, `--qualification FILE`, `--qualification-concurrency N`, `--force-qualify`, and `--cleanup-timeout-seconds N` (180 seconds by default). |
| `run SPEC` | Lower-level execution with a valid receipt; `--run-id`, `--attempt-id`, `--owner-id`, `--qualification`, `--cleanup-timeout-seconds` (180), `--detach`. Prefer `launch`. |
| `resume ID [--attempt-id ID] [--detach]` | Reopen the saved attempt; preserve completed traces, continue traces that never began VM preparation, and mark unrecoverable interrupted traces incomplete. A different explicit attempt ID reruns cold. `--cleanup-timeout-seconds` defaults to 180 seconds. |
| `status ID` | Read supervisor, trial, and cleanup state. |
| `collect ID`, `report ID` | Expand canonical arm results or regenerate reports without rerunning work. The stored `summary.json` is a compact arm index. |
| `abort ID`, `destroy ID` | Stop/clean owned VMs while preserving results; `--cleanup-workers` (8), `--cleanup-timeout-seconds` (180). |
| `train RUN_DIRECTORY... --trace FILE --repository NAME --output FILE` | Fit frozen KBs and measured host-memory calibration from completed training runs. |

### Configuration ownership

`environment.resources.target_node` selects the node for both host checks and
VM creation. `CLAWBOX_WORKER_NODE` cannot override it; a conflicting value fails
preflight and worker startup. Remove that variable from the shell/machine.env
and edit the baseline to select another node.

Results use root CLI `--output-root DIRECTORY`, then `CLAWBOX_OUTPUT_ROOT`, then
`results` relative to the launch directory. There is no baseline output-directory
field. Prepared wrappers save an explicit root and reuse it for all run commands.

Commands accepting `SPEC`, plus `resume`, accept `--host-config H` and
`--creation-standard S`. These select readiness constraints, not resource or
template overrides. Defaults are `CLAWBOX_HOST_CONFIG` and
`CLAWBOX_CREATION_STANDARD` when set; otherwise no optional plan/manifest is
selected. Explicit flags win and are inherited by detached execution. The
prepared wrapper passes its saved selections on each invocation. `prepare`
requires explicit paths for the bindings it saves; it does not copy these files.

Creation manifests use schema version 1 and check kernel, boot parameters,
Full1280 TAP reserve and CubeAPI NOFILE. They do not establish the provenance
of a later native build; retain installation evidence and real-VM qualification
for IRQ/snapshot changes. Readiness is checked again at launch; it is not a
reservation against another concurrent launch. Full1280 requires 2560 distinct
Ready/unowned TAPs for 1280 active Runtime/Tool pairs. Smaller active limits use
the actual VM demand. Managed simulator ports must be free and outside the host
ephemeral range, or explicitly listed in `ip_local_reserved_ports`.

Prepared `experiment.sh` accepts `[--sudo] COMMAND ...`, including `host`,
`status`, `resume`, `abort`, and `report`, and fixes the output root for all of
them. Its generated README lists command order. Editing the baseline/workload
requires a new run ID; changing a binding requires preparing a new directory.

Edit the baseline and workload YAML directly. Each baseline selects one policy.
Each baseline defines one policy. Repetitions, cases and offered concurrency
levels can still produce multiple trials using that same policy.

| Input | Sections |
| --- | --- |
| baseline.yaml | `kind: clawbox-baseline`, `name`, `environment`, `agent`, `inference`, `conditions`, `mechanisms`, `evidence`, `execution`, `measurement` |
| workload.yaml | `kind: clawbox-workload`, `name`, `tasks`, `submission`, `validation` |

Relative input/evidence paths resolve against the owning YAML, manifest trace
paths against the manifest.
Linux host storage paths must be absolute. Model and endpoint selection must
come from the baseline or its explicit ClawTune configuration reference;
OPENCLAW_MODEL_REF/OPENCLAW_BASE_URL no longer supply hidden defaults.
API credentials still use the named environment variable. YAML does not expand shell variables.
See [option relationships](option-relations.md) for dependencies and exclusions.

`sudo bash scripts/clawbox-pypi-cache {start|status|stop}` manages the host PyPI
cache. Docker and curl are required. `start` waits for its HTTP status endpoint;
verify an actual package install before freezing an experiment.

| Option | Default | Meaning |
| --- | --- | --- |
| `--bind-address` | required for start | Host IP reachable from Tool VMs |
| `--port` | `3141` | TCP port, integer 1–65535 |
| `--data-root` | `/var/lib/clawbox/pypi-cache` | Persistent cache root; reuse the existing path |
| `--upstream-proxy` | unset | HTTP(S) proxy URL used by the cache for upstream downloads |
| `--network-host` | false | Linux host networking; required for a host-loopback proxy, with the server bound to the selected address/port |

Changing container proxy/network settings requires stopping and retaining the
old container under a backup name before replacement with the same data root.
Use a new experiment run ID; no host apply, guest image rebuild, or retraining.

## Files, units, and schema layout

| Location | Meaning |
| --- | --- |
| `machine.env` | Shell settings for API addresses, source paths, image/template IDs, and default output root |
| `host.yaml` | Editable host topology, budgets, mounts, and service settings |
| `host.json` | Applied host profile and reusable image-build settings |
| baseline.yaml + workload.yaml | The two editable experiment inputs |
| `RUN/experiment.yaml` | Frozen input for one run ID |

Host-plan capacities and CLI options ending in `-gib` use GiB. VM YAML and
admission fields ending in `_mib` use MiB. One GiB is 1024 MiB; one MiB is
1,048,576 bytes. Durations are seconds unless named `_ms` or `_ns`. CPU lists use
Linux logical CPU IDs; vCPU counts do not reserve physical cores.

| Baseline section (unless marked workload) | Contents |
| --- | --- |
| `environment.runtime`, `environment.sandbox` | Shared Runtime/Tool VM identities and shapes |
| `environment.resources` | Physical scope, compute nodes, LOCAL/shared capacities, snapshot paths |
| Workload `tasks` | Input/manifest, cases, assignment, repetitions |
| `agent`, `inference` | OpenClaw driver and replay/API model configuration |
| `conditions` | Prediction source common to the comparison |
| `mechanisms` | Admission, runtime, placement, reclaim, shared memory, checkpoint, restore, deployment and coordination |
| Workload `submission` | Offered sessions, arrivals, repetition ordering, active-session bound and measurement window |
| `evidence` | Prediction artifacts, measured cost models, sharing proof |
| `execution` | Timeouts, creation/installation limits and diagnostics |
| `measurement` | Sampling and stabilization; final validation is workload `validation` |

### Managed snapshot compatibility

The default uses one managed block store. Peer storage, branching, separate
page-idle profiling and idle-page reclaim study settings are rejected. Old
snapshot codecs and whole-snapshot promotion are no longer public choices.
Use `environment.resources.managed_snapshot` below.

## Host plan

Paths must be absolute Linux paths without spaces or `..`. WARM storage must not
overlap COLD, Cubelet, source, or result paths. `host apply` requires an idle Cube
VM pool and writes a profile only after checks succeed.

| Field | Default | Meaning |
| --- | --- | --- |
| `runtime_template`, `tool_template`, `node` | Placeholders until configured | Actual registered identities |
| `cube_source` | `/home/you/src/CubeSandbox` | Patched SDK source used by the host runtime; replace for this host. Verify native build sources separately against the installed component's build receipt. |
| `compute_nodes[]` | Empty | Named compute domains with `node_id`, `numa_node`, `cpus`, `memory_gib`, `low_gib`, `high_gib` |
| `compute_nodes[].cpus` | Node's CPU list | Disjoint logical CPU ranges; e.g. `0-15,32-47` |
| `memory_gib`, `low_gib`, `high_gib` within a node | 36, 28, 32 | Require `0 < LOW < HIGH < capacity` |
| `local_node`, `local_gib`, `low_gib`, `high_gib` | 0, 36, 28, 32 | Single-domain alternative; omit when using `compute_nodes` |
| `warm`, `warm_node`, `warm_gib` | `true`, 1, 128 | Shared NUMA/WARM pool; node must differ from compute nodes |
| `shared_borrow_percent` | 50 | Maximum live-VM share of the common pool, 0–100%; snapshots and borrowing share one hard capacity |
| `warm_root`, `cold_root` | `/mnt/clawbox-warm`, `/data/clawbox-cold` | Snapshot paths |
| `cubelet_data_root`, `output_root` | `/data/cubelet`, `/data/clawbox-results` | Existing Cubelet storage and experiment outputs |
| `minimum_disk_free_gib` | 20 | Required filesystem headroom |
| `tcp_tw_reuse` | `null` | Preserve current value; explicit 0, 1, or 2 applies that kernel mode |
| `ip_local_port_range` | `null` | Preserve the current host ephemeral TCP range; explicit `[LOW, HIGH]` applies inclusive port bounds until reboot. Large-concurrency Cube command streams should use a reviewed wide range such as `[10000, 65535]`. |
| `cube_proxy_connect_timeout_seconds` | `null` | Preserve Cube default; explicit 3–300 seconds bounds guest connection setup |
| `cubelet_tap_init_num` | `2560` in new `host init` plans; `null` when omitted | Number of TAP devices to preallocate; 2560 covers 1280 Runtime/Tool pairs. Size for the planned live VM count. `null` preserves Cube's target; profile imports preserve saved settings. Changing the target requires host apply on an idle VM pool and may restart Cubelet/egress. Preparation increases service startup time. Use a new run ID; no image rebuild or retraining. This is a preallocation target, not a VM limit. |
| `cubelet_numa_policy` | `local` in new plans; `null` when omitted | `local` sets an explicit local-allocation task policy for Cubelet and inherited VM processes, suppressing automatic NUMA fault migration while retaining VM cpusets, explicit borrowing/return and WARM placement. `default` restores kernel default task policy; `null` preserves the service setting. Requires Linux NUMA and systemd `NUMAPolicy` support. Host apply on an idle VM pool backs up its dedicated drop-in, restarts Cubelet/egress if needed and verifies the live process. New run ID required; no image rebuild/retraining. Record separately from the creation baseline. Other services and the global NUMA balancing switch are unchanged. |
| `cubelet_tap_url` | `http://127.0.0.1:9998/v1/network/taps` | Read-only Cubelet inventory endpoint for preflight. Counts distinct Ready devices without an owner; changing this URL only selects the probe endpoint. |
| `cube_api_nofile` | `65536` in new plans; `null` when omitted/imported without a value | Minimum descriptors per CubeAPI process. Requires installed systemd service and util-linux. Host apply uses the maintained NOFILE helper without restarting CubeAPI and preserves higher limits. `null` leaves configuration unchanged; readiness still checks the actual process. No image rebuild/retraining. |
| `required_kernel` | `null` | Exact host kernel release required by check/apply/preflight when this plan is selected. Does not install or boot a kernel. |
| `required_boot_parameters` | `[]` | Required whitespace-separated kernel command-line tokens, expressed as a YAML list. Check only; changing boot settings requires administrator configuration and reboot. Preserve host-specific display-off settings. |
| `cube_scheduler_overcommit` | `null` | Map actual Cube `InstanceType` to positive `cpu_ratio` and `mem_ratio` |
| `cube_scheduler_vm_count_ratio` | `null` | Positive VM-count quota multiplier by actual `InstanceType` |
| `cube_master_log_level` | `null` | Preserve Cube logging; `debug`, `info`, `warn`, or `error`. `warn` avoids verbose inventory logs in large runs. |
| `cube_master_db_timeout_seconds` | `null` | Preserve Cube's MySQL settings; explicit 5–300 seconds applies both read and write timeouts. Use a reviewed value such as 30 seconds when lifecycle SQL can exceed the upstream 5-second default under high concurrency. Requires idle-host `host apply`, which backs up `conf.yaml` and restarts CubeMaster; use a new run ID. |

Cube's quotas cover configured VM resources and differ from ClawBox's measured
admission limits. Preflight sums both VMs for each session's assigned case and
checks the largest arm demand; one larger case does not enlarge every session.
Size them from reported node quotas and requested VM shapes,
including existing allocations and headroom. Quota changes affect every node of
the selected instance type. Apply changes on an idle host; the helper restarts
affected services when needed. Detection is a starting proposal, not an allocation
of the host's physical capacity.

## Environment and workload

For explicit ClawBox NUMA placement, Cubelet must use the requested node for
both native cgroup allocation and VM CPU affinity. Updating the placement patch
requires a Cubelet rebuild/install on an idle host and a newly qualified run;
it does not require guest image rebuilds or model retraining.

Each VM specifies exactly one of `template_id` or `template_alias`. Optional
`source_image_reference` and `image_digest` identify its immutable image.
`architecture` is `arm64`, `vcpu` defaults to 2, `memory_mib` defaults to 1024
for Runtime and 3072 for Tool, `workspace` defaults to `/workspace`, and
`allow_internet_access` defaults to `true`. `preflight_command` optionally checks
guest prerequisites: after pair creation and before Agent startup, Runtime's
command runs first in `environment.runtime.workspace`, then Tool's command in
its selected workspace. Each uses `execution.command_timeout_seconds`; a nonzero
exit or transport error fails the session and cleans up both VMs. The
`task_environment_checked` event identifies the VM `role`. The default is no
command. Changing it requires a new run ID, not host apply or an image rebuild.
Receipts from before Runtime checks were executed must be renewed if a Runtime
command is configured. Template shape must match the specification. For Tool VMs,
baseline `environment.sandbox.allow_internet_access` is the experiment network policy.
Case `sandbox` selects only template, image, shape, workspace and preflight command;
it rejects `allow_internet_access` rather than silently ignoring it.
Changing the baseline network policy requires a new run ID and
qualification, but no host apply or image rebuild.
When removing legacy case network fields from a serving_sim input, prepare a
new bundle from the original replay workload: its task digest includes the case
template. Update workload input, catalog manifest and launch trace_catalog paths
together; preserve the old bundle. No recorded responses or timing need changing.

`environment.resources` holds the target node, `pool_memory_budget_mib`,
`emergency_free_memory_mib`, `compute_nodes`, `local_memory_cgroup`, LOCAL
capacity/LOW/HIGH values, and shared/WARM capacities and NUMA paths. Use the
applied profile to populate them. Node entries use `node_id`, `numa_node`,
`cpus`, `memory_capacity_mib`, `low_watermark_mib`, and `high_watermark_mib`.
Without `compute_nodes`, use `local_numa_node` and the aggregate LOCAL fields.
For NUMA-bound admission and LOW/HIGH decisions, effective usage is the larger
of charged LOCAL VM memory and `capacity - actual LOCAL MemFree`. Thus HIGH
also preserves `capacity - HIGH` bytes of physical headroom on the selected
node, even when tmpfs, kernel memory or other processes occupy it. Remote free
memory cannot satisfy a LOCAL allocation. This uses existing MiB capacity and
watermark fields; reported VM charges remain separate from `admission_used_bytes`
and `local_free_bytes` in watermark events. Missing NUMA counters fail the run.
`warm_memory_capacity_mib` defaults to 0; `local_memory_cgroup` defaults to
`/sys/fs/cgroup/cube_sandbox/sandbox`.

`resources.cubelet_storage_root` defaults to `/data/cubelet/storage`.
Before launch, host doctor projects physical Cube CoW growth as offered Runtime
and Tool VM count times `resources.cube_cow_headroom_per_vm_mib` (default 144
MiB), and refuses a run that would reach Cube's 85% filesystem rejection
threshold. The default includes headroom over the latest Full-1280 observation;
it is a physical-space allowance, not the VM's logical writable-layer size.
Changing either field needs a new run ID, but no host apply or template rebuild.

`tasks.repetitions` defaults to 1 and `session_assignment` to `unique`.
`single_case` repeats one case; `round_robin` cycles at least two cases; `unique`
requires enough distinct cases for the offered concurrency. Each case records
its `case_id`, source, prompt, repository/revision, replay reference, optional
validation command, and metadata. A case-level `sandbox` is a complete Tool VM
description, not a partial override. Optional `snapshot_reuse_probability` is a
value in `[0,1]` used by value-based snapshot residency.

`grouped` assigns each case a contiguous group of `tasks.rollouts_per_case`
independent sessions (default 1, positive integer).
The only concurrency level must equal case count times rollouts per case.
Each group shares its original replay trace and offered arrival instant; every
session creates separate Runtime and Tool VMs with independent mutable state.
This field does not limit active groups or sessions. Non-grouped assignments
require `rollouts_per_case: 1`. Qualification executes one rollout per case;
formal runs retain the configured group size. Changes require a new run ID and
qualification, but no host apply, image rebuild or retraining.

## Mechanisms

All fields below are under `mechanisms.GROUP`. Groups are independently editable;
validation checks their dependencies.

| Group | Principal fields and defaults |
| --- | --- |
| `admission` | `tool: off` (`off`, `fixed`, `predicted`); `startup_headroom_mib: 256`; `admission_margin_mib: 256`; `restore_growth_margin_mib: null`; fixed/non-command budgets unset; `prediction_reservation_scale: 1.0`; `small_tool_admission_bypass_mib: 4` |
| `runtime` | `memory_protection: false`; `cpu_release_boost: false`; `proactive_memory_reclaim: false`; `runtime_poll_interval_seconds: 0.5`; nested `pressure_control` below |
| `placement` | `policy: round_robin` (`os_default`, `round_robin`, `explicit`, `load_aware`); `template_affinity: false`; `placement_cpu_overcommit: 1024.0`; `template_balance_slack: 0.10`; `session_compute_nodes: []`; Tool-call CPU fields below |
| `idle_reclaim` | `policy: off` (`off`, `wait`, `gpu`); `scope: tool` (`tool`, `agent_and_tool`); `checkpoint_restore_headroom_mib: 1024`; `gpu_reclaim_min_remaining_seconds: 1.0`; `gpu_signal_max_age_seconds: 5.0`. GPU policy requires `serving_sim`; scope is independent; see the inference options below. |
| `shared_memory` | `borrow: off` (`off`, `hard`, `pressure`); `borrow_cooldown_seconds: 5`; `return_cooldown_seconds: 5`; `shared_memory_resident_headroom_mib: null` |
| `checkpoint` | `mechanism: incremental-cow`; `storage: tiered`; `residency: next-use`; transfer limits below |
| `restore` | `prewarm: off` (`off`, `eta`), `prewarm_lead_seconds: 2.0` (positive seconds, restore budget including margin). Requires snapshot reclaim and serving_sim; independent of victim selection and scope. `promotion: off` is fixed; the managed store controls per-version residency. |
| `deployment` | `mode: managed` (`managed`, `os-default`); `resident_capacity_accounting: false`; `lifecycle_reservation_scale: 1.0` |
| `coordination` | `action_selection: context-first` |

Predicted reservations are `ceil(predicted_MiB * prediction_reservation_scale)`,
with minimum zero. `static_tool_memory_mib` sets fixed admission;
`non_command_tool_memory_mib` sets filesystem/maintenance admission and falls
back to the static budget. These explicit fixed budgets are not scaled by the
prediction multiplier. A positive bypass threshold skips ledger accounting for
reservations at or below it; zero disables bypass. It does not cap actual memory.

`mechanisms.admission.defer_tool_reclaim` defaults to false. With predicted
Tool admission and pressure borrowing, true keeps the borrow
attempt at HIGH. If borrowing fails, Tool growth is checked against the LOCAL
capacity (MiB) with outstanding claims, operation headroom, global limits and
the emergency floor. Blocked admission and the watermark controller can still
trigger reclamation when enabled. Creation and prewarm retain their own limits.
Requalify and use a new run ID. No host apply, rebuild or retraining is needed.

`mechanisms.admission.reuse_paused_capacity` defaults to false and requires
idle reclaim. When enabled during HIGH-to-LOW hysteresis, a completed pressure pause while the victim
is waiting permits one new pair to compete at the ordinary limit. The
opportunity expires on demand or restore of the victim and does not stack.
With GPU-aware Tool-only whole-VM reclaim, a queued speculative restore alone
does not cancel that opportunity. In this mode ordinary background pressure
and speculation cannot initiate checkpointing. A blocked creation checks
whether eligible Tools' observed home-node charges cover its LOCAL deficit
in bytes, including pending growth and headroom. It prefers a sufficient Tool
with the most forecast slack, otherwise the largest eligible one. After each
pause the ordinary capacity checks run again. Only actual release counts.
Demand restores, Tool progress and emergency pressure retain their own paths.
`session_placement.after_pause_session` records the pause used. Requalify
and use a new run ID. No host apply, rebuild or retraining is needed.

The below-LOW routing shortcut is automatic for resident Tools whose sampled
LOCAL use, nominal claims, new reservation, and headroom fit below LOW. It skips
pressure routing but retains admission accounting unless the small-call bypass
also applies.

`mechanisms.admission.restore_growth_margin_mib` defaults to `null`, which
reserves configured VM memory for restore. A positive integer in MiB requires
managed lazy snapshot restore, idle reclaim and verified VM leaves under
`environment.resources.local_memory_cgroup`. Each VM samples its own
`memory.current` before checkpoint, including file charges and shared NUMA
residency. For both demand and ETA restores, reserve the smaller of configured
memory and that charge rounded up to MiB plus this margin. A zero sample
retains the configured reservation. Read failures propagate. This estimate
covers the restore operation only. It does not cap later working-set growth.
Creation, the speculative preparation cap, global checks, per-Tool accounting
and emergency floors retain their existing rules. In `sandbox_restored`,
compare `materialization_reservation_mib` with `restore_admission.configured_mib`,
`checkpoint_charge_bytes` and `restored_charge_bytes` (the latter two are VM
cgroup charges sampled before checkpoint and after restore). Requalify and
use a new run ID. No host apply, rebuild or retraining is required.

`mechanisms.shared_memory.shared_memory_resident_headroom_mib` enables
aggregate-resident WARM accounting. `null` keeps the default conservative rule
that charges every borrowed VM's configured capacity, with observed aggregate
shared residency as a lower bound. A completed checkpoint destroys the live VM;
its borrow reservation is retired without migrating its reusable cgroup.
Residual shared file cache remains charged by aggregate observation until
reclaimed. Restore verifies the new VM's LOCAL placement. A positive MiB value
charges sampled shared-NUMA live residency plus that fixed growth reserve;
in-progress rebinds still charge their full configured capacity. The field
requires shared-memory borrowing and must be smaller than
`environment.resources.warm_memory_capacity_mib`. Use it with `tiered` storage
so eligible WARM snapshots can spill to COLD when live growth consumes the
reserve. Changing it requires a new run ID, but no host apply, image rebuild,
retraining, or repeated capability qualification.

`checkpoint.residency: next-use` is the single managed-store policy. With
`serving_sim`, valid forecasts provide each object's earliest expected return
across its owners. Expired or absent forecasts favor SSD without a return-time guarantee. Reclamation favors
idle objects returning later and checks estimated reclaim plus restore time;
active native mappings are protected. Replay does not invent
GPU forecasts. Compression and idle-object SSD demotion are managed
by the same store. Whole-snapshot restore promotion remains off; restore prepares
only the bounded sampled hot set and loads other blocks on demand.

`coordination.action_selection: context-first` does not compare borrowing and
checkpointing with a common cost score. For active Tool admission/progress it
tries borrowing that Tool first and one safe idle checkpoint only as fallback.
For idle/model-wait pressure it tries one safe checkpoint first and one live-VM
borrow only as fallback. Each action is attempted at most once. The requester is
explicitly excluded from checkpoint selection; active Tools remain ineligible.

Resident-capacity accounting requires managed deployment, Tool admission off,
and no shared-memory borrowing or proactive reclaim. Its scale must be greater
than zero and at most one. Resident-capacity accounting holds fixed VM charges
until cleanup; ordinary managed admission tracks measured consumption and
outstanding growth claims.

### Pressure control

These fields are under `mechanisms.runtime.pressure_control`:

| Field | Default | Unit / meaning |
| --- | --- | --- |
| `idle_cpu_weight` | `null` | Optional cgroup CPU weight, integer 1–99. During an actual LLM wait, lower both VM groups only if no Tool is executing or ready to execute. Restore original weights synchronously on response generation, nondeferred Tool demand, lifecycle transition, or cleanup. Requires managed cgroup routing, `agent.subagents: false`, and `cpu_qos_policy: off`. This is proportional CPU scheduling, not a CPU quota or VM freeze. New run ID and qualification; no host apply, image rebuild, or retraining. |
| `release_history_samples` | 3 | Samples, range 3–8 |
| `release_forecast_ttl_factor` | 3 | Dimensionless validity multiplier, greater than 1 |
| `psi_ratio` | 0.10 | Pressure threshold, fraction in `(0,1]` |
| `exit_hysteresis_seconds` | 1 | Seconds before leaving pressure mode |
| `cooldown_seconds` | 10 | Seconds between eligible actions |
| `action_window_seconds` | 2 | Seconds per action window |
| `protection_budget_mib` | 256 | MiB of memory-protection budget |
| `max_boosted_vms` | 1 | VMs, range 0–4 |
| `boost_cpu_weight` | 200 | cgroup weight, range 100–400 |
| `min_release_mib` | 64 | Minimum predicted release, MiB |

### Tool-call CPU placement

Fields are under `mechanisms.placement` in the baseline. Select C0, C2, B or MPAM
explicitly; comparing methods uses separate baseline files and the same workload.

The [four selected Kunpeng presets](../configs/experiments/llc/kunpeng/README.md)
are separate `baseline-c0.yaml`, `baseline-c2.yaml`, `baseline-b.yaml` and
`baseline-mpam.yaml` files with one shared workload. C2/B preserve original
placement parameters. C0 is the default in both the schema and maintained
Full1280 input. MPAM selects feedback-v1, using guest-PMU trials and bounded
holds; stable throughput gain is unproven. Host SMT stays on for all four; the affinity option
only changes C2/B's group membership. Selection is not performance acceptance.
The following low-level fields also support custom experiments; changing the
selected parameters creates a different policy version. B+MPAM, spillover,
arrival gating, class-duration, pressure-duration, interference-v1 and former P1
are **deprecated**, as are all other LLC/MPAM variants outside these four choices.
The low-level fields below remain documented for historical reproduction;
they are not additional retained strategies. See the
[deprecation record](../configs/experiments/llc/DEPRECATED.md).

| Field | Default | Meaning |
| --- | --- | --- |
| `tool_call_cpu_policy` | `c0` (schema and Kunpeng Full1280) | `c0` keeps the assigned CPU pool. `c2` narrows it after elapsed time. `b` uses duration predictions. The retained `mpam` preset selects feedback-v1 and keeps the CPU pool. |
| `tool_call_cpu_locality` | null | **Deprecated**, historical B locality v1 only; requires B with SMT siblings, no spillover/MPAM masks. Bind only to the single cluster containing every observed vCPU last processor; dispersed/missing/unavailable observations use full NUMA CPUs without waiting. Not cache-residency measurement; no performance benefit established. The retained B leaves this null. |
| `tool_call_cpu_locality.idle_hold_seconds` | 1.0 | Positive seconds, maximum 5. After last predicted-long call finishes, retain affinity until this deadline; short/unknown calls can inherit but cannot renew it. Checked on admission and existing polling; expiry may occur during a short call. Creation/restore clears state. No exclusive CPU reservation or install-concurrency cap. |
| `tool_call_cpu_locality.cooldown_seconds` | 2.0 | Positive seconds using full NUMA placement after CPU-pressure/unavailable-pressure exit, preventing immediate rebind across calls. Active calls already expanded stay expanded. Candidate changes require qualification/new run ID, not host apply, image rebuild or retraining. |
| `mpam_class_policy` | null | Structured class-duration policy for `tool_call_cpu_policy: mpam`. Replaces background/protected-head rules; cannot mix with `mpam_tool_masks`, explicit priorities, deferral or arrival gating. Requires a validated prediction artifact even with fixed/off admission. |
| `mpam_class_policy.layout` | `nested` | `nested`: low-bit masks grow by duration band. Experimental `short_isolated`: every class must use identical `[S,L,L]` way counts, and S+L must equal hardware width. Short and long use disjoint ranges. Experimental `pressure_shared`: requires `pressure`; short class limits apply only under local contention with long protected tools. Medium/long widths must equal the full hardware width. Unknown/conflicting calls and Runtime retain full width. New qualification and run ID required; no image rebuild or retraining on an enabled host. |
| `mpam_class_policy.duration_source` | `tool` | Existing pre-call duration p50, in ms with `retained_workload_elapsed` target. `lattice` prefers LatticeKB with ToolKB unavailable-target fallback. No extra query. Unknown duration uses full LLC; malformed available targets fail. |
| `mpam_class_policy.short_seconds`, `.long_seconds` | 1, 5 | Positive finite seconds, short < long. Bands are `< short`, `[short,long)`, `>= long`. Each placement poll uses max(predicted duration, elapsed since placement admission). Nested/isolation policies only increase way count; pressure_shared can enter/exit protection but always restores full width for an overrunning short call. |
| `mpam_class_policy.classes[].protect_long` | true | Used only by pressure_shared: a recognized predicted/observed long call contributes to protected demand. It is a configured prior, not a measured sensitivity claim. |
| `mpam_class_policy.pressure` | null | Required only for pressure_shared. Per-domain gating: `cpu_enter: 0.70`, `cpu_exit: 0.50` are utilization fractions with exit < enter; `min_active_vms: 8`, `min_protected_vms: 2` count distinct active Tool VMs, with protected < active; `enter_samples: 2` consecutive high samples. Exit immediately on a sample with insufficient demand, missing load or utilization <= exit. No tool concurrency cap or waiting for optimization slots. |
| `mpam_class_policy.pressure.sample_max_age_seconds`, `.idle_grace_seconds` | 1.0, 0.5 | Positive load-sample validity seconds and nonnegative idle mask reuse seconds. Stale samples prevent new restrictions; the next sample releases existing restrictions. Idle masks restore at expiry plus poll delay; unknown/medium/long next calls restore before execution. Configure the placement poll interval below sample validity. |
| `mpam_class_policy.interference` | null | Required only by `layout: interference_shared`. Admission-only containment with explicit repository/class pair rules. Unknown calls are full-width; concurrent calls in one VM revoke limits before admission. No late entry or re-entry in the same call. Existing limits revoke within the placement poll when protection or prediction expires. This layout ignores duration bands and `protect_long`; `classes[].ways` supplies available hardware groups. |
| `mpam_class_policy.feedback` | null | Required only by `layout: feedback_shared`; classes must be empty. C0 CPUs, full-width default, live guest-PMU A-B-A trials; no duration/class gating. Root perf permissions and supported guest instructions/cycles/LLC-loads/LLC-load-misses are required. [feedback-v1](../configs/experiments/llc/MPAM_SELECTION.md) is the provisional research selection as of 2026-12-17; experiments are paused and stable throughput gain is unproven. |
| `feedback.enabled` / `candidate_ways` | true / [24,16,8] | Enable online trials; false stays full-width without sampling. Unique descending tested widths, each less than hardware full width. One shared donor pool per LLC; feedback-v1 explicitly selects [8,4,2]. |
| `feedback.min_active_vms` / `cohort_vms` | 4 / 8 | Minimum eligible single-call VMs and maximum sampled cohort per LLC (2–16). |
| `feedback.donor_vms` | 1 | Highest-miss-rate cohort members placed in the same limited pool (1–4), strictly fewer than minimum active/cohort size; every donor must pass the loss guard. feedback-v1 selects two donors in a four-VM cohort. Untouched VMs retain root allocation without membership writes. |
| `feedback.min_age_seconds` / `sample_seconds` | 5 / 1 s | Actual admission age for eligibility; controller polling interval. No short-call prediction gate. |
| `feedback.window_seconds` / `settle_seconds` | 4 / 1 s | Measurement and discarded settling time per full/restricted/full phase; window >= sampling interval. |
| `feedback.min_window_seconds` | 1 s | Phase/cohort instability halves the next trial's window down to this bound; must be between sampling and initial-window durations. Gain/drift thresholds stay unchanged. |
| `feedback.hold_seconds` / `cooldown_seconds` | 30 / 15 s | Provisional accepted allocation lifetime before retesting; delay after a finished/invalid trial. |
| `feedback.min_gain` / `max_donor_loss` | 0.02 / 0.05 | Required aggregate/peer normalized instruction-rate gain; maximum loss for any observed VM. Fractions; these are control priors, not throughput guarantees. |
| `feedback.max_baseline_drift` / `min_counter_running` | 0.20 / 0.95 | Reject drifting baseline rate/CPI/CPU windows and insufficient perf running/enabled ratios. |
| `feedback.confirmations` | 2 | Consecutive accepted trials before a provisional hold; minimum two. Changed settings require new run/qualification, no template rebuild or retraining. |
| `feedback.random_seed` / `min_peer_miss_reduction` | 20261216 / 0.01 | Seed for cohort tie-breaking; required fractional peer misses/instruction reduction. Baseline stability includes MPKI and accesses/instruction; the latter must also stay stable during restriction to reject phase-change artifacts. |
| `interference.rules[]` | required | Each rule has unique `name`, `restricted_classes`, `protected_classes`, optional `required_classes` (must be present on both sides), explicit `restricted_repositories`/`protected_repositories` (`owner/repo`, no globs), and `ways` (must occur in class widths and be less than hardware full width). Actual parsed classes must be a subset of the permitted classes. Repositories come from the workload case, not command substrings. |
| `interference.allow_unvalidated` | false | Candidate rules remain dormant unless explicitly enabled for research. `evidence: candidate` requires a provenance `evidence_reference` and forbids `net_gain_lower_bound`. `evidence: paired` requires that positive fractional bound and a retained evidence reference. Validation checks configuration consistency, not authenticity of reported results. Every activation records its evidence kind. |
| `interference.min_active_vms`, `.min_protected_vms`, `.max_restricted_vms` | 8, 2, 1 | Distinct active Tool VMs per LLC, matching protected VMs in another full-width VM, and maximum restricted VMs. Protected minimum must be less than active minimum. Exhausting the restriction budget keeps tools full-width and never delays execution. |
| `interference.min_overlap_seconds`, `.switch_p95_seconds`, `.switch_budget_fraction` | 20, 0.05037, 0.005 | Positive seconds for overlap and one membership transition; fraction of predicted overlap allowed for two transitions. Entry requires overlap >= max(minimum, 2 × switch cost / fraction). Paired evidence further caps that fraction at half its gain lower bound. The default cost is an older controller's measured prior, not a new-controller measurement. These parameters do not predict cache sensitivity. |
| `mpam_class_policy.classes` | required, nonempty | Rules with unique `name`, `prefixes` (arrays of literal executable/module and leading argument tokens) and `ways` (three positive nondecreasing integers, short/medium/long). Prefixes must be unique; longest match wins. No hashes, globs or argument substring matching. Python `-m` matches its module as executable. |
| Class-duration sharing | full width | Unknown/opaque operations or missing duration use full LLC. Composite commands and concurrent calls in one VM take the largest request. Runtime and idle Tool VMs remain full width. One group per distinct way count plus full-width fallback; all masks are nested low-bit permissions, not exclusive capacity. Hardware validates way counts. See preset README for supported shell forms. |
| `mpam_background_ways` | 14 | MPAM only. Number of low L3 mask bits available to background vCPUs during protection, from hardware minimum through full width. |
| `mpam_occupancy_interval_seconds` | 0 | Minimum seconds between active MPAM occupancy samples. Zero samples every placement poll. Positive values require MPAM. Allocation and B decisions keep their own timing. |
| `mpam_defer_seconds` | 0 | With explicit tool masks, defer the command rule until this many seconds after placement admission. Zero applies it immediately. While deferred, use the default mask. Age is evaluated at each placement poll. |
| `mpam_min_recent_calls` | 0 | Minimum number of exec admissions per L3 in the trailing `mpam_defer_seconds` window, including unmatched commands. A positive value requires positive deferral. Activate at the threshold and revert below half. Zero disables the arrival check. |
| `mpam_mask_priorities` | `{}` | Optional mapping of explicit integer masks in `mpam_tool_masks` to Kunpeng L3PRI values 0–3. Higher values request higher priority. Omitted groups inherit the parent. A full-width command mask has its own group separate from the unclassified pool. Requires L3PRI in resctrl. |
| `mpam_protected_heads` | `[pytest, py.test, python, python3]` | MPAM only. Match any normalized command head in an agent Tool exec. A matching call gives the entire Tool VM full L3 allocation until its last matching call ends. |
| `mpam_tool_masks` | `{}` | For `mpam`, a nonempty command-to-mask mapping replaces `mpam_background_ways` and `mpam_protected_heads`. For `b`, it adds MPAM to B's independent CPU placement. Empty leaves B unchanged. Each set bit permits allocation on one L3 way. Use positive integers, optionally hexadecimal. |
| Historical command keys in `mpam_tool_masks` | None | `sha256:<64 lowercase hex digits>` matches the SHA-256 of the exact UTF-8 command before command-name matching. Generate rules from prior profiling and freeze them before the evaluation run. Other commands retain the default rule. |
| `session_cpu_slots` | `[]` | List of `{node_id, cpus}` slots; `cpus` is a Linux logical CPU list. Each slot serves one complete Runtime/Tool pair at a time. Both VMs' vCPU threads stay in that mask; reuse occurs after session cleanup. Requires managed resident C0 `round_robin` placement, compute nodes and a managed cgroup. Masks must be within their node and must not share physical cores, including SMT siblings. Effective concurrency is also capped by slot count. CPU-cluster masks may still share outer L3 cache. Requires a new run ID and qualification; host apply only if the allowed node/CPU pools change, no image rebuild or retraining. |
| `tool_call_cpu_min_duration_seconds` | 1 | Seconds; for B, a valid pre-call ClawTune Tool duration p50 must be strictly greater than this value to request binding. B has no elapsed-time delay or duration-based retry. C2 instead waits at least this elapsed time before binding. |
| `tool_call_cpu_duration_source` | `tool` | B only. `tool`: use ToolKB only. `lattice`: prefer LatticeKB, falling back to ToolKB only if its duration target is missing/unavailable. Missing predictions skip binding. No units. Change `mechanisms.placement.tool_call_cpu_duration_source` in YAML; requires a new run ID and qualification, no host apply, image rebuild or retraining. Inactive for C0/C2. |
| `tool_call_cpu_max_utilization` | null | B only. Optional fraction in `(0,1]`; when set, a cluster must have measured busy CPU utilization strictly below this limit. YAML `null` disables this utilization veto; fresh load measurements, binding-slot limits and PSI expansion still apply. Includes all tasks running on the cluster. Existing explicit limits remain in effect. |
| `tool_call_cpu_poll_interval_seconds` | 0.25 | C2/B and MPAM age promotion. Seconds between shared CPU-load and bound-VM PSI samples, independent of memory sampling. Admission uses the latest sample only when at most twice this interval old. |
| `tool_call_cpu_group_max_active` | 2 | Maximum slots per group: B counts currently narrowed VMs; C2 retains the slot after expansion until the last active call completes. No exclusive core ownership or execution-concurrency limit |
| `tool_call_cpu_pressure_ratio` | 0.10 | CPU PSI threshold for expansion |
| `tool_call_cpu_pressure_samples` | 2 | Minimum consecutive high-pressure samples; B also requires the duration condition, C2 does not. |
| `tool_call_cpu_pressure_duration_seconds` | 2.0 | B only. Positive seconds of consecutive measured intervals at or above the PSI threshold before expansion. A low-pressure interval or counter reset clears the accumulated duration. Independent of polling frequency; not a minimum binding lifetime. |
| `tool_call_cpu_include_smt` | `true` | Include all allowed SMT siblings in the selected cluster; `false` selects one permitted logical CPU per physical core. This is an affinity mask, not exclusive core ownership. |
| `tool_call_cpu_group_order` | `preferred` | B only. After minimizing currently bound VM count, `preferred` ranks the previously used cluster before utilization; `utilization` ranks measured busy CPU fraction before previous-cluster preference. Stable CPU-mask ordering breaks ties. Only changes initial binding; no live migration. |
| `tool_call_cpu_spillover` | null | Experimental B option; `{}` enables same-socket peer-LLC binding only when no local group is available. Requires at least two disjoint compute pools, distinct L3 domains on the same socket, native VM cpusets covering the peer pools, and no MPAM masks. Uses only configured compute CPUs; memory remains on its home NUMA node. Missing/stale load or no eligible peer falls back immediately to home C0, without waiting for a slot. |
| `tool_call_cpu_spillover.home_min_utilization` | 0.90 | Home-pool busy fraction must be at least this value. |
| `tool_call_cpu_spillover.peer_max_utilization` | 0.80 | Peer-pool busy fraction must be strictly below this value. Must be below `home_min_utilization`. |
| `tool_call_cpu_spillover.group_max_utilization` | 0.65 | Peer cluster busy fraction must be strictly below this value. Must not exceed `peer_max_utilization`; the ordinary B binding-count limit also applies. |
| `tool_call_cpu_observe_wait` | `false` | B only. Record host vCPU schedstat runtime and runqueue-wait deltas only during binding, at the existing poll interval and binding boundaries. Diagnostic only; missing/reset counters have no measured delta. `wait_demand_ratio` is wait / (run + wait), not wall-time PSI; idle intervals report null. Kernel counters can settle at scheduling boundaries, so this is not instantaneous pending-wait age. No host apply, image rebuild or retraining; use a new run ID. |

MPAM requires managed placement, a VM cgroup, one L3 per compute pool and
mounted resctrl with an unrestricted root L3 mask. Feedback-v1 uses one mutable
donor group per sampled LLC and guest PMU counters. The deprecated class-duration
preset needs four free control groups. With no class policy and an empty tool
mapping, the deprecated historical two-group mode needs two free control groups. In that mode:
After VM verification, Runtime and ordinary Tool vCPUs share the background
group. The first protected Tool on an L3 restricts that group's allocation on
that domain. The last release reopens it. Existing cache lines may persist.
Host tasks outside the groups retain their own permissions. MPAM leaves
memory bandwidth and root masks unchanged. With `b`, B continues to manage
CPU affinity independently. The CPU polling interval controls occupancy
sampling in seconds (default 0.25). Requalify with a new run ID after changes. See the
[guide](guide.md) for boot and mount requirements.

With a tool mapping, reserve one shared group and one group per distinct mask.
Use masks inside the hardware `cbm_mask` with at least `min_cbm_bits` set.
For profiling, a named command can instead take a list of at least two
distinct masks. The list index is the big-endian integer from an 8-byte
BLAKE2b digest of UTF-8 `session_index:head`, modulo list length. This
keeps repeated calls in one cohort and does not ensure equal counts.
Only a single integer is valid for `'*'`. One group is needed per distinct
mask across all commands, plus the full-width group.
The first mapped command in normalized shell order wins. For `python -m NAME`
and `python3 -m NAME`, a mapped module takes precedence over the interpreter.
The mask applies to all Tool vCPUs. Overlapping calls with distinct mapped
masks on the same VM temporarily use the full mask until the conflict ends.
Unmapped calls inherit the current VM mask, normally full. An optional quoted
`'*'` key sets a persistent default mask for Runtime and for Tool VMs with
no mapped calls. The full-width group remains available for conflicts.
Masks can overlap
and provide no exclusive capacity guarantee. Choose masks offline from prior
profiles. No online training is performed.

Both `c2` and `b` require managed placement, explicit compute-node CPU pools,
a verified VM cgroup path, readable Linux topology and at least two eligible
LLC clusters. They affect only `agent-tool` `exec` calls, not filesystem or
maintenance calls. SMT defaults to true; the mask permits sibling threads but
does not reserve cores.

C2 is the fixed historical algorithm: elapsed-time binding, selection by slot
count then previous cluster then CPU utilization, historical `/proc/stat`
accounting including guest ticks, and PSI confirmation by sample count only.
Its sampler uses `mechanisms.placement.tool_call_cpu_poll_interval_seconds`
(default 0.25 seconds), independently of memory measurement. Set 1 second
explicitly to retain the historical Full C2 cadence. The B-only fields above are inactive for C2.
Slots are held through expansion until the last active call completes.

B with admission `off` or `fixed` reads native duration targets without requiring
a memory estimate or host-memory calibration. The projected memory estimate is
`null`; native model targets remain in the prediction record. Fixed admission
uses `static_tool_memory_mib`. With `predicted` admission, memory selection and
calibration remain mandatory. Artifact, repository, environment and command
identity checks still apply. This holds for command-table, runtime, cold-start
and host-live sources. Use a new run ID and qualification, and prepare a new
serving_sim bundle for its prediction-validation receipt; no host apply, image
rebuild or retraining is required.

B binds before execution, after resource admission and VM restore, using the
verified pre-call ClawTune prediction without a second query. By default it selects
the `duration_ms` p50 from `models.tool`, without falling back to LatticeKB.
With `tool_call_cpu_duration_source: lattice`, it selects `models.lattice`, falling back to `models.tool` only when
the LatticeKB duration target is absent or unavailable. A valid short or zero
prediction does not trigger fallback. Selection is independent of the memory
target and its admission fallback; TrieKB and tool-class predictions are not
duration fallbacks. A single supplied `call_prediction` is used only when the
canonical model collection is absent. Missing estimates,
missing/stale CPU samples, full slots, or the optional utilization veto skip
binding without waiting for a slot. Invalid available predictions and
prediction-service failures are errors. Without a prediction provider, B cannot
initiate binding. B excludes guest/guest_nice from the total because they are
already included in user/nice.

B releases slots on expansion and suppresses rebinding until the current batch
of calls finishes. A short call can share an existing long call's VM affinity,
but cannot retain it after the final eligible long call finishes. Expansion
returns to the full selected-NUMA pool; expanded VMs still contribute to real
CPU utilization.

Decision events record `duration_prediction_model`, `duration_prediction_backend`
and `duration_prediction_unavailable_models`. B's summary records
`duration_prediction_source` and `duration_prediction_policy: [tool]` by default,
or `[lattice, tool]` for the LatticeKB option. These identify the duration source
without reinterpreting memory-admission metadata.
Results record mode, trigger, slot accounting and effective polling interval in
`performance.tool_call_cpu_policy`. New replays of earlier prediction-based
trials must use `b`; `c2` now selects the original baseline. Changing any policy
requires a new run ID and qualification. Unchanged CPU pools and templates need
no host apply, image rebuild or retraining.

### LS/BE CPU QoS

| Field | Default | Meaning |
| --- | --- | --- |
| `mechanisms.placement.cpu_qos_policy` | `"off"` | `off` keeps ordinary scheduling; `idle` applies `SCHED_IDLE` to BE host vCPU threads; `idle_core` also applies distinct Linux core-scheduling cookies to LS and BE. Quote `"off"` in YAML. |
| `mechanisms.placement.cpu_qos_group_idle` | `false` | With `idle` or `idle_core`, also set each BE VM's cgroup `cpu.idle=1` and verify LS groups use `cpu.idle=0`. This lowers the whole VM group, including its helper threads, relative to sibling LS groups. Policy readback uses `cpu.idle`; `cpu.weight` is recorded as a kernel-dependent diagnostic. Requires explicit LS/BE labels, writable cgroup v2 `cpu.idle`, and host privileges. Use a new run ID and qualification; no image rebuild or retraining. Original group settings are restored during cleanup. Runtime memory protection remains enabled; CPU release boosts do not override idle BE groups. |
| `tasks.cases[].qos_class` | `neutral` | `ls`, `be`, or `neutral`; also accepted on each manifest task/case. `idle_core` requires every offered session to be explicitly `ls` or `be`. |

Policies cover host vCPU threads of both Runtime and Tool VMs; auxiliary VMM
threads retain their normal policy. LS/neutral vCPUs use `SCHED_OTHER`.
`idle_core` uses one shared cookie per class and verifies cookie/policy readback
after creation and restore. It requires managed placement, a verified experiment
cgroup, host scheduler privileges (`--sudo`), and native `PR_SCHED_CORE` support
from a kernel built with `CONFIG_SCHED_CORE=y`. Include SMT siblings in the CPU
pool when measuring SMT interference. Missing capability or failed application
is an error; there is no static-partition fallback.

Changing QoS or case classification requires a new run ID and qualification,
with no image rebuild or retraining. Apply host configuration only if CPU/NUMA
pools change. Installing a supporting kernel requires a reboot and host recovery
before running the experiment.

Labelled sessions also emit `cpu_qos_usage` in memory samples. This measures
verified Runtime and Tool vCPU `utime + stime`, excluding auxiliary VMM threads.
Per-class `observed_load_fraction` is observed CPU seconds divided by elapsed
seconds and the number of logical CPUs in the configured compute-pool union;
multiply by 100 for percent. The event records that CPU mask and denominator.
Use intervals with `coverage: complete` for load calibration. A thread that
disappears before its next reading sets `lost_exit_tail` and makes cumulative
coverage partial; missing CPU time is not replaced with zero. Partial intervals
retain an observed lower bound when available. Registrations that cross a sample
boundary set `unaligned_interval_threads` and leave load fractions unavailable
until aligned readings resume. Cumulative CPU seconds cover only observed ticks.

### CPU QoS analysis

`python3 scripts/analyze_cpu_qos.py RUN_ROOT` analyzes existing results and
writes JSON to stdout. It does not execute workloads.

| Option | Default | Meaning |
| --- | --- | --- |
| `--arm-id ID` | sole result or current running arm | Select an arm when several results exist. |
| `--cohorts FILE` | session result `qos_class`; frozen cases while running | JSON object mapping every offered session index to `ls` or `be`, e.g. `{"0":"ls","1":"be"}`. Include failed/missing sessions. |
| `--baseline-json FILE` | none | This script's analysis of the same unique LS case IDs/traces/commands with no BE. Session indices may differ; retained arrival offsets are compared. |
| `--slo-multiplier FACTOR` | required with baseline | Positive permitted p95 factor; `1.20` allows 20% inflation. |
| `--slo-metric` | `execution` | `execution` measures Tool execution; `critical_path` spans host admission callback entry through completion callback return; `queued_to_completion` uses host queue/completion events. Missing timings remain unavailable. |
| `--window-origin` | `arrival` | Throughput origin: earliest offered arrival, earliest `agent` execution, or `arm` start. |
| `--warmup-seconds` | 0 | Nonnegative offset from the throughput origin. |
| `--window-seconds` | observed batch | Positive fixed window duration. Default ends at final completion, or arm end for an incomplete batch. |
| `--observation-start-unix-s` | none | Explicit window start in Unix seconds, overriding origin/warmup; useful for the final session submission timestamp. |
| `--observation-end-unix-s` | none | Analysis cutoff in Unix seconds. Excludes later Tool/task completions and cleanup; does not stop a run or change LLM timing. |
| `--timeseries-bin-seconds` | 10 | Positive interval length, seconds, for LS/BE/LS+BE step rates and cumulative task counts; the final bin may be shorter. |
| `--timeseries-csv FILE` | none | Also export the JSON report's interval rows as CSV. |
| `--output FILE` | stdout | Analysis JSON destination. |

The selected window affects throughput and the `observed_window_*` latency
fields; the original `execution`, `critical_path`, and `queued_to_completion`
fields cover the whole observed arm. `classes.ls`, `classes.be`, and
`classes.all` share the throughput denominator.
`tool_steps_per_second` counts completed agent-tool calls with successful or
exactly matched expected outcomes. `observed_completed_tool_steps` also includes
unverified outcomes; `validated_session_tool_steps_per_second` additionally
requires final task validation. Task counts separately identify completed,
failed, and incomplete sessions. Useful session throughput counts qualifying
sessions completing in the window, including those started earlier.

For bounded observations, `observed_tool_steps_per_second` counts all completed
agent-tool calls, including nonzero exits, and `nonzero_exit_tool_steps_in_window`
reports those exits separately. `completed_tasks_in_window` counts validated
tasks finishing in that interval. `observed_window_execution` reports available
Tool execution timings in the interval; compare its count with completed Tool
steps because unfinished sessions may not yet have persisted their timings.
Unfinished calls are censored, not assigned zero latency. A window p95 comparison
is an observed result and does not establish a whole-trace SLO guarantee.

Without an arm result, analysis reads `run-state.json`, the frozen experiment,
events, and session progress. Its `in_progress` report is provisional and ends
at the last observed timestamp, including when a longer window was requested.
Unfinished tasks never count as completed, and missing exit codes do not count
as successful steps. An incomplete run cannot satisfy the SLO verdict. JSON and
CSV time series use the same bins for all three cohorts and mark a shorter final
bin. These are finite-batch metrics, not a maximum sustainable throughput
estimate. Analysis changes require no new run, host apply, image rebuild, or
retraining.

### Snapshot and lifecycle limits

`mechanisms.checkpoint` supports one policy: `mechanism: incremental-cow`,
`storage: tiered`, `residency: next-use`. `restore.promotion` is `off`;
placement belongs to the managed store. Native checkpoint paths are SSD staging
metadata and do not describe all ancestor placements. Object events report the
actual raw/compressed DRAM or SSD representation. Old whole-layer codecs and
`execution.snapshot_page_management` are no longer supported.

| Field | Default | Meaning |
| --- | --- | --- |
| `pool_transfer_concurrency` | 1 | Shared limit on Cube lifecycle operations |
| `snapshot_transfer_concurrency` | null | Smaller checkpoint/spill limit; demand restore uses only the shared lifecycle limit, and this value cannot exceed it |
| `pool_transfer_timeout_seconds` | 120 | Operation-slot timeout in seconds |

Under `environment.resources.managed_snapshot`:

| Field | Default | Meaning |
| --- | --- | --- |
| `library` | `/usr/local/lib/clawbox/libclawbox-snapshot.so` | Native codec and per-VM private missing-page handler |
| `private_storage` | `predictive` | Forecast-gated background encoding. `raw` keeps raw SSD increments. `tool_warm` places eligible raw Tool increments directly on shared tmpfs, falling back to SSD without spilling peers. Requires tiered snapshots, GPU forecasts and ETA prewarm with timing. Both raw modes bypass background encoding. |
| `tool_warm_seconds` | 30 seconds | Positive maximum estimated wait until restore dispatch for `tool_warm`. Uses earliest fresh response minus pair preparation lead, including queue time. Missing or expired forecasts use SSD by default. |
| `tool_return_history` | `false` | Only for `tool_warm`. When no valid forecast exists, use the last 32 observed Tool pause-to-restore gaps in this run. Require at least four observations and a strict majority within `tool_warm_seconds` to request WARM. Outstanding pauses are absent from this estimate. |
| `raw_restore_io` | `direct` | `buffered` requires `private_storage: raw` and a separate library built with `bash scripts/build-snapshot-store.sh OUTPUT_DIR buffered`. Only raw private restore reads use Linux page cache. Direct is the default build. |
| `access_max_windows` | 1 | Maximum background Tool observation tasks across the run, integer 1-64. At capacity, execute without sampling, record `snapshot_tool_access_skipped`, and retry sampling at the next window. Bounds physical tracking work and contention; coverage is partial. Requires qualification and a new run ID; no image rebuild or retraining. |
| `access_window_seconds` | 0.1 | Maximum observation duration after arming, in seconds, > 0 and <= 10. Release the slot at Tool completion or this deadline. Long calls are sampled for a bounded interval; late arming is discarded. Requires qualification and a new run ID, no host apply, image rebuild or retraining. |
| `metrics_interval_seconds` | 5 | Positive interval in seconds between backing-residency observations. Reports allocated and cached bytes and active-reader retention; larger values reduce monitoring work. Requires a new run ID; no host apply, image rebuild or retraining. |
| `placement_interval_seconds` | 1 | Positive interval in seconds between background placement checks, coalescing forecast updates and expiring stale forecasts. Promotion respects HIGH to avoid repeated promotion/eviction. Requires qualification and a new run ID; no host apply, image rebuild or retraining. |
| `access_sample_pages` | 4096 | Maximum guest addresses tracked per Tool sample, positive integer. Batched pagemap reads may cover intervening addresses. Only the stable midpoint sample enters physical tracking. |
| `prefetch_profile` | `role` | Use Tool categories and optional role/template fault history. `generic` uses VM access history only. Same MiB cap. Requalify with a new run ID. No host apply, image rebuild or retraining. |
| `restore_fault_history` | `false` | Requires `raw` or `tool_warm` and a rebuilt native snapshot library. Record up to 1023 demand fault offsets per private layer through cgroup verification. For each role and template, pages in at least two of the last eight nonempty samples compete with Tool history within `hot_prefetch_mib`. Prefetched pages themselves generate no fault samples. Counts are not hit rates. |
| `access_sample_every` | 8 | For each normalized Tool category, sample its first eligible window after creation/restore and then every N eligible windows; retain the last 3 valid per-VM samples. Restore selection uses per-VM category history, then the last 32 same-template/category samples, then the VM-wide fallback. |
| `hot_prefetch_mib` | 64 | Maximum private pages materialized per restore. A hot 4 KiB page selects authoritative private pages in its 64 KiB storage block while budget remains, avoiding another storage read/decode; private pages use VM memory. Events attribute sampled hits separately to predicted and same-block spatial pages. |
| `local_compressed_mib` | 256 | Reserved local compressed capacity per compute node, subtracted from VM admission budgets; 0 disables this tier |
| `local_root` | `/dev/shm` | tmpfs parent for per-node, experiment-owned compressed objects |
| `shared_high`, `shared_low` | 0.9, 0.75 | Shared snapshot pressure/reclamation fractions; 0 < LOW < HIGH < 1 |
| `reclaim_mib_per_second` | 1024 | Initial reclamation bandwidth estimate for deadline feasibility, not a measured value |
| `ssd_restore_mib_per_second` | 512 | Conservative restore bandwidth prior applied to sparse data-block bytes, not the full address space; not a measured value |

For managed restore, `sandbox_restored.lifecycle_timing.service_seconds` includes
`stage_seconds.prefetch_plan_s`. Add `materialization_reservation_wait_seconds`
once to include admission waiting. The private demand and prefetch counters
cover pager work up to verification. Their read bytes measure requested block
bytes, including reads served from memory. Do not add these components to
service time again.

`snapshot_compression` is `block-zstd`: independent checksummed 64 KiB Zstd-1
blocks, raw blocks when compression saves no space, and explicit zero blocks.
Changes to these storage controls require qualification and a new run ID.
No host apply, template rebuild or retraining is needed on a configured tiered
host. Original templates are never converted. Except for the explicit buffered
control, disk-backed private objects require aligned `O_DIRECT` for packing,
copying and restore. The tmpfs tiers use ordinary
memory-file I/O. After durable SSD publication the controller additionally issues
targeted `POSIX_FADV_DONTNEED`, without changing global cache limits. Qualification
checks COLD residency with `mincore` before and after restore. Native restore writes
private anonymous VM pages charged to compute-node running memory.

With `predictive`, checkpoint completes at durable native-lineage publication. Managed block encoding
uses one background worker only when a fresh next-use forecast leaves enough time
for the initial 180-second service estimate or the recent successful p90, and the
worker is idle. Unknown, stale, near-use and busy cases record
`snapshot_lineage_encode_skipped` and retain the durable raw SSD increment instead
of queueing work. Restore waits only when accepted encoding is already running.
The native codec controller still allows four independent foreground or placement
operations. The source layer is tagged and its redundant raw blocks released only
after the managed object is complete.

Shared snapshots, external occupancy, codec workspace (up to 16 MiB per operation
and 64 MiB for the fixed four-operation controller limit, together capped at one
quarter of capacity), pending allocations and borrowing use one budget. Local
compressed capacity is reserved per compute node. Running readers pin snapshot
sources; pressure reclaims only unpinned idle storage, ordered by return forecast
and transfer/restore feasibility. Unknown and distant returns favor SSD. An SSD
object becomes eligible for memory only when its promotion-plus-restore estimate
reaches the return deadline. Promotion is skipped when its uncached SSD read time
is no greater than the full-object copy time. Capacity failures propagate; this
policy never reclaims executing VM pages.

Publication tries bounded memory output directly. Same-encoding tier moves copy
compressed bytes. Admission can replace later-use objects below HIGH; forecast
changes trigger background placement, and expiry removes stale deadline protection.
Versioned forecasts survive concurrent snapshot commits. Borrow candidates include
potentially reclaimable backing, with actual leases, deadlines and capacity checked
again at reservation. Explicit placement operations use up to four codec/storage
slots, while accepted new lineages use one background encoder. Native checkpoint
writes preempt that encoder at 64 KiB block boundaries; it resumes after all active
checkpoint calls finish. The same object remains mutually exclusive, placement
decisions are serialized, and shutdown waits for in-flight publication. Short
metadata locks protect ownership and capacity accounting without covering
compression or SSD I/O.
`snapshot_operation_queue.wait_seconds` records codec-slot wait and recent contention
contributes to the feasibility estimate. `snapshot_lineage_encode_ready` separates
startup `queue_seconds`, actual encoding `service_seconds`, and total `total_seconds`.
`snapshot_lineage_encode_skipped` records why raw staging was retained;
`snapshot_lineage_encode_wait.wait_seconds` measures accepted work that was not
hidden before restore or cleanup. Native library updates require rebuilding
and installing the matching library through the host workflow and qualification;
these changes do not require guest image rebuilds or retraining.

Background sampling never delays tools. Late, stale or failed samples are skipped
and recorded; the previous valid profile remains. `candidate_pages` is the mapped
guest-page population, `sampled_address_pages` is the preselected address count,
and `sampled_present_pages` is the resident subset observed in pagemap. Native code
resolves hot ranges through lineage and fills them before resume. Encoded
increments are decoded; unencoded private increments use the same direct-I/O
userfaultfd pager without a compression step. Original template mappings remain
on the normal shared file path.
`snapshot_access_coverage` reports cumulative Tool calls, attempted windows, valid
samples, interval/capacity skips, time-bounded samples, discards and failures. Sample
coverage uses windows as its denominator, not overlapping Tool call count.
`snapshot_storage_usage` separates shared/local allocated backing, SSD allocation,
unexpected SSD page-cache residency, pinned subsets and workspace reservation. Pinned bytes
are subsets, not additional allocations. VM cgroup residency is separate. The
shared peak includes managed shared storage and workspace; it does not include
host cache outside the VM cgroup. Use physical NUMA free-memory samples when
interpreting total DRAM consumption. Sampling SSD residency does not fault in data.

Requires 4 KiB host pages, root page-idle/pagemap access, permitted userfaultfd,
libnuma/libzstd, explicit NUMA nodes, tmpfs memory roots and a disk cold root.
Install the matching native library and versioned Shim together, then qualify
with a new run ID. No guest template rebuild or retraining is required. Layout
changes need host apply; policy changes need qualification and a new run ID.
Cleanup follows VM destruction and preserves original templates and past results.

## Prediction and evidence

`conditions.prediction_source` maps `kb` to CLI mode `runtime`, `cold-start-kb`
to `cold-start`, `host-live` to `host-live`, and `command-table` to `frozen`. Its schema default is `kb`.
`evidence.prediction_artifact` points to the selected immutable seed or artifact.
Host-live observation labels are derived by the host from measured fields and
quality flags. Collector-tagged imputations are not treated as measurements;
the journal retains `collector_call_provenance` separately from the canonical
payload's `call_provenance`. Command identity and prediction receipts remain
mandatory. This host-only policy update needs qualification and a new run ID,
without host apply, a template rebuild or seed retraining.
Use `clawbox experiment train --help` for training inputs and options. Keep
training evidence separate from evaluation runs.

Evidence models that remain part of the supported workflow require a nonempty
`provenance` string:

| Evidence field | Required content |
| --- | --- |
| `snapshot_residency_costs` | WARM and COLD restore seconds/GiB |
| `template_base_sharing_artifact` | Path to reusable proof for the exact Tool templates and node |

Preflight checks configured sharing proofs, including their raw file hashes,
before VM probes. A changed task cohort may need a new proof even when each
template is unchanged; `prove-template-sharing --resume-result FILE` reuses
matching prior raw measurements. Preserve old proofs and update only the new baseline.

Use measured values from the intended deployment. The JSON Schema lists exact
field names and required ranges; `describe` reports which arms need each model.

## Execution

There is no dependency-install-specific concurrency limit. The historical
`execution.dependency_install_concurrency` field is unsupported and rejected;
omit it rather than setting it to a number or `null`. Workload session
concurrency and resource admission are separate controls. Future CPU/LLC policy
comparisons must not reintroduce an equivalent per-tool-type execution cap.

### Tool placement study

`execution.tool_placement` defaults to `null`. When enabled, it requires OpenClaw
replay, managed resident C0 placement, exclusive parent session slots, and
admission/runtime control off. Each group holds one parent Runtime/Tool pair and
up to four additional Tool VMs; configured capacity checks include these replicas.
Replica restores share `execution.sandbox_create_concurrency` with parent VM
creation; this limits preparation, while ready tool groups can run concurrently.

| Field | Default | Meaning |
| --- | --- | --- |
| `targets_file` | required | JSONL measured-tool inventory; one row per target |
| `prefix_sequences_file` | required | JSONL ordered Agent execution identities per trace |
| `groups` | required | List of `{parent_node_id, packed, spread, within_numa?}`, in parent session-slot order; each layout lists four logical CPU IDs, one physical core per replica |
| `isolation_domain` | `llc` | Reserve disjoint outer LLC domains across groups, or use `cluster` to reserve disjoint four-core hardware clusters while permitting shared upper-level LLC |
| `strata` | `[long, short]` | Inventory strata selected for measurement |
| `repetitions` | `1` | Paired repetitions per target, at least 1; every layout runs once per repetition. A single pair has no repeat uncertainty estimate |
| `submission.random_seed` | `0` | Reproducible randomized layout order within each repetition |
| `control_timeout_seconds` | `86400` | Seconds allowed for a measurement callback; original Tool execution deadlines remain separate |
| `max_targets_per_case` | `null` | Optional target limit for a small real-VM gate; omit for full selected coverage |
| `mpam_treatments` | `[]` | Optional capacity calibration, replacing the layout sweep: each item has a unique `name`, `layout` (`packed`, `spread`, or configured `within_numa`) and four integer L3 bit `masks`, in replica order. Requires boot-enabled MPAM and mounted resctrl. Masks and vCPU membership are read back before timed execution; failures invalidate the trial. All repetitions restore the same pre-tool snapshot. Use a new run ID and qualification; no image rebuild or retraining is required. |

Inventory rows require `target_id` (stable hexadecimal identity), `case_id`,
`operation`, `profile_command_sha256`, and `stratum` (`long`, `short`, or an
explicit excluded stratum such as `censored`). Preserve measured baseline fields
and raw artifact paths alongside these keys. Each prefix row is
`{"case_id":"CASE","executions":[{"target_id":"HEX","operation":"exec","profile_command_sha256":"SHA256"}]}`
with all Agent executions in observed order. Matching uses each operation/hash
occurrence within the recorded trace; random execution IDs are not portable
between replays. The observed replay prefix is retained for comparison.
For analysis, preserve `network_command_candidate` when available: the
`clean_success` subset requires a zero exit, no special-case flags and no network
candidate label. Candidate commands remain in the full results.
The analyzer also screens the saved command for common package installation and
download commands; a path containing `conda` alone is not a network command.

The primary makespan is the Runtime controller monotonic interval from common SSH launch
release to the last of four SSH process completions. It includes command dispatch
and collector finalization, excludes restore/artifact copying/cleanup, and retains
launch skew plus raw guest timing for interpretation. Very short calls require
care with this overhead. Different tool groups cannot share their configured isolation domains;
cross-NUMA layouts also change memory locality/bandwidth and are not an LLC-only
causal comparison. All parameters require a new run ID and qualification; none
requires rebuilding task images or retraining.

Fields below are under baseline `execution` except the rows explicitly prefixed
`submission.`, which belong to the workload file:

| Field | Default | Meaning |
| --- | --- | --- |
| `kb_scope_policy` | `pair` | Host-live knowledge isolation; currently only independent pairs are supported. |
| `kb_processes` | 4 | Host-live compute processes, 1–64. Each pair has one fixed owner; all three KBs and the existing admission fallback policy remain active. Uses host control CPU resources. Requires a new run ID; no host apply, image rebuild or retraining. |
| `kb_queue_capacity` | 1024 | Maximum outstanding requests per KB process, positive integer. Includes queued and executing requests; exhaustion fails explicitly. Increase for a new run if the recorded owner queue fills. |
| `kb_update_threads` | 2 | Observation workers per host-live KB process, integer 0–8. Keeps unrelated pairs' predictions responsive during overlay computation and journal writes; each pair still waits for its own durable update before its next request. `0` uses the synchronous computation lane. Uses host control CPUs; requires updated host code and a new run ID, without host apply, image rebuild or retraining. |
| `kb_http_timeout_seconds` | 30 | Positive finite seconds for prediction and the total observation delivery deadline. |
| `kb_observation_retries` | 2 | 0–5 additional observation delivery attempts within that deadline. Commands are never retried. |
| `kb_observation_mode` | `sync` | Host-live observation delivery: the default waits for durable commit, matching the selected collector baseline. The maintained [Full1280 baseline](../configs/experiments/full1280/kunpeng/baseline.yaml) explicitly selects `sync` and uses 16 engines. Optional `async` returns a `queued` acknowledgement after the bounded host queue owns the payload. Queued is not an applied generation or crash-durable receipt. Same-pair KB operations remain ordered; session finalization and shutdown drain updates and fail on errors. An interrupted owner is detected by uncommitted claims. Async requires a ToolBridge with `kb_async_ack: true`; rebuild older Tool templates when enabling it. Switching mode requires qualification and a new run ID, without host apply or retraining. |
| `clawtune_signals.endpoint` | `null` | HTTP(S) receiver URL reachable from Runtime VMs; unset disables external publication. URLs cannot contain credentials or fragments. The destination is added to Runtime outbound rules. Requires the updated Runtime plugin/sidecar. |
| `clawtune_signals.admission_eta` | `true` | Correct host-live shell Session ETA with observed admission waiting and guest execution boundaries. Runtime polling runs only when `endpoint` is configured or `runtime_session_signals` is enabled; otherwise no consumer receives the estimate, so the Runtime uses upstream execution-only Session ETA without polling the host. Host Tool accounting and command predictions remain enabled. Requires the updated Runtime adapter and a Tool bridge supporting progress events (qualification checks support; rebuild older Tool images). Online conditional median from up to 512 recent executions, at least 3 comparable completed waits; ongoing waits are censored. Active polling runs every 1 s; evidence expires after 2 s. Cold/unsupported/stale cases return null. New run ID; this polling gate needs no host apply, image rebuild or KB retraining. `false` disables host correction even with a destination. |
| `clawtune_signals.token_env` | `null` | Name of the worker environment variable containing the receiver bearer token. Missing configured tokens fail the run with a remedy. The frozen spec stores only the variable name. |
| `clawtune_signals.tool_events` | `true` | Publish tool/model signals as well as Session snapshots. `false` publishes Session snapshots only; internal measurement and learning remain active. |
| `clawtune_signals.queue_size` | 1024 | Positive maximum pending tool/model messages per sidecar. Session delivery separately retains the latest snapshot per session. |
| `clawtune_signals.timeout_seconds` | 1.0 | Positive finite timeout per delivery attempt, seconds. Session attempts use the smaller of this value and 0.2 seconds. |
| `clawtune_signals.gpu_scheduler_bridge` | `false` | Route supported Tool-VM command-native progress into the managed GPU scheduler; Runtime Session forecasts are separately controlled by `runtime_session_signals`. Requires host-live prediction, `serving_sim`, `collaboration_policy: joint-kv`, and ToolBridge capability `tool_progress_signals`; mutually exclusive with `endpoint`. Only commands with a ClawTune progress adapter are wrapped. The trusted supervisor is transparent to exact clause mapping: whole-call totals retain its cost, while the clause mapper selects the unique payload subtree and fails closed if that boundary is missing or ambiguous. Rebuild the selected Tool templates with current source, qualify them, and use a new run ID. |
| `clawtune_signals.gpu_response_forecasts` | `true` | Allow serving_sim response forecasts to drive configured CPU-side reclaim, Runtime checkpoint, snapshot next-use placement and ETA prewarm. Set `false` only with non-GPU reclaim, non-amortized checkpointing, LRU victim order and reactive restore; managed snapshots then use the unknown-next-use fallback. This is independent of the CPU-to-GPU `gpu_scheduler_bridge`. A change requires a new run ID and qualification, but no host apply, image rebuild or retraining. |
| `clawtune_signals.runtime_session_signals` | `false` | Also connect each Runtime sidecar's coalesced Session state/forecast stream to the GPU bridge. Requires `gpu_scheduler_bridge`. Leave disabled at large concurrency to retain prediction, exact Tool boundaries and supported Tool progress without one Session HTTP stream per Runtime VM. A change needs a new run ID; no host apply, image rebuild or retraining. |
| `clawtune_signals.finishing_lead_seconds` | 5.0 seconds | Positive remaining-time threshold for the one-shot pre-completion `tool.finishing` scheduler signal. It is never synthesized at process exit. |
| `clawtune_signals.progress_min_interval_seconds` | 1.0 seconds | Maximum spacing between forwarded live progress revisions while a supported Tool keeps producing fresh evidence. |
| `clawtune_signals.progress_min_delta_seconds` | 0.5 seconds | Minimum change in predicted absolute completion time that forwards a progress revision before the interval elapses. |
| `retain_clause_telemetry_artifacts` | `false` | Write full Tool clause-telemetry files for diagnostics. Compact learning and integrity records are always retained. |
| `submission.concurrency_levels` | `[1]` | Positive offered session counts |
| `submission.max_active_sessions` | `null` | Optional positive limit on simultaneously live sessions (Runtime/Tool VM pairs). All offered sessions still run; freed slots admit the next session. Host quota and storage preflight use the largest possible active set. A new run ID is required; no host apply, image rebuild, or retraining. |
| `sandbox_create_concurrency` | 8 | Independent preparation and actual-create limits, each in VM pairs; a pair can issue two concurrent creates, subject to lifecycle limits |
| `apt_cache_proxy_url` | `null` | Explicit Tool-only `http://host:port` APT proxy, with either internet policy. Requires a reachable proxy; change requires a new run ID, no image rebuild. |
| `pypi_cache_index_url` | `null` | Explicit Tool-only `http://host:port/.../+simple/` pip index, with either internet policy. Requires a reachable cache; change requires a new run ID, no image rebuild. |
| `cube_request_timeout_seconds` | 130 | Per-request Cube HTTP deadline, total resume retry budget, and additional observation window after an ambiguous pause timeout, seconds. Pause observation requires PAUSED plus complete native metadata and never reissues Pause. A new run ID is required; no image rebuild or retraining. The native timeout fix requires the updated host Cubelet (240-second work budget). |
| `policy_progress_timeout_seconds` | 30 | Total deadline in seconds for each Tool start/end acknowledgement; at most three idempotent notification attempts share it. Commands are never retried. Transport exhaustion is retained as telemetry without replacing the Tool result, while an explicit policy rejection remains fatal. Requires the matching Runtime shim and Tool bridge images; a changed value needs a new run ID. |
| `policy_forecast_workers` | 16 | Positive number of host threads for admission ETA snapshots, isolated from Tool acknowledgements. At capacity, return an unavailable ETA (`forecast_capacity_busy`) immediately without queuing stale predictions. Does not limit command admission or execution. Changing it needs a new run ID, but no host apply, image rebuild or retraining. |
| `policy_http_loop` | `auto` | `auto` uses uvloop on Linux and asyncio elsewhere; `asyncio`/`uvloop` explicitly select the host policy HTTP event loop. Linux uvloop is a host package dependency; missing dependencies fail with an installation remedy. The resolved loop is saved in host-knowledge evidence. Changes require a new run ID and updated host Python dependencies, without host apply, VM image rebuild or retraining. |
| `cube_create_capacity_retry_seconds` | 60 | Retry window for definite Cube `130597` rejection; 0 disables retries |
| `worker_thread_switch_interval_seconds` | 0.001 | Python handoff interval, `(0,0.1]` seconds |
| `worker_cyclic_gc_enabled` | false | Experiment worker and KB owners: defer automatic cyclic garbage collection until the worker finishes. Reference-counted objects are still released immediately; unreachable cycles may use extra host memory during the run. Set true to use Python's automatic cyclic collector. Changes require a new run ID, but no host apply, image rebuild, retraining, or repeated template qualification. |
| `randomized_order`, `random_seed` | `true`, 0 | Arm-order randomization and reproducible seed |
| `arm_timeout_seconds` | 3600 | Arm execution deadline, seconds. Tool admission HTTP waits use at least this duration plus 60 seconds (minimum 3600), so policy queueing cannot hit a shorter transport deadline. An explicit Tool placement study control timeout retains precedence. Changing this field requires a new run ID. |
| `arm_finalization_timeout_seconds` | 300 | Additional supervisor allowance for cleanup/results, seconds. Failed-session cleanup cancels pending model responses/replay waits and preserves their error records. |
| `command_timeout_seconds` | 300 | Tool command deadline, seconds. Each admitted invocation uses a fresh SSH connection so earlier calls cannot consume its connection lifetime. Changing the deadline requires a new run ID, not an image rebuild. |
| `replay_tool_timeout_multiplier` | 1.0 | Unitless multiplier, 1.0–100.0, applied only to recorded replay Tool deadlines after admission. Fast commands do not wait longer; only expiry is extended. Use a new run ID after changing it. |
| `submission.arrival_schedule` | `poisson` | `burst`, `fixed_stagger`, `poisson`, or `normal`; grouped assignment generates one arrival per case and repeats it for all rollouts |
| `submission.normal_arrival_std_seconds` | 60 | Positive standard deviation in seconds. Normal scheduling draws one seeded N(0, sigma) value per group/session, sorts the draws and subtracts the minimum so the first arrival is zero. No clipping or rescaling; the resulting last arrival is not a fixed window. Seed also includes repetition and ordered case IDs; policies share arrivals. New run ID required; no host apply, rebuild or retraining. |
| `submission.stagger_interval_seconds` | 0 | Positive for fixed staggering; zero for burst/Poisson/normal |
| `submission.poisson_arrival_window_fraction` | 2.0 | Expected window divided by median scaled trace duration |
| `submission.poisson_arrival_window_seconds` | `null` | Positive explicit expected window in seconds; overrides the fraction without reading recorded durations. A single arrival group starts at zero without duration inputs. |
| `submission.session_arrival_offsets_seconds` | `null` | Explicit nondecreasing finite offsets, in seconds from arm start; one per offered session, with exactly one concurrency level. Overrides generated arrival times. Grouped rollouts of the same case must have identical offsets. Preserve each LS case's offset when removing BE for a no-BE reference. Changing offsets requires a new run ID; no host apply, image rebuild, or retraining. |
| `control_timing_details` | `false` | Enable nested control spans, GC tracing, raw lifecycle dumps, duplicate payloads, and Runtime working-KB exports. Compact admission, placement and model-response timing always retain `resource_queue_wait_seconds` and `resource_queue_intervals` (host Unix seconds), excluding accounting-lock reacquisition; model responses also report `lifecycle_lock_wait_seconds`. Compact `policy_http_timing` events and ToolBridge `progress_timings` remain enabled independently: durations/offsets are in seconds, wall-clock stamps in Unix nanoseconds. ToolBridge records also expose seconds for process start, login-shell readiness, cgroup setup, resource/PMU/collector begin, the complete pre-command interval, payload window, PMU finish, outer collector drain, resource collection, collector finish, resource artifact write, KB post, and the complete synchronous post-command interval. The latter ends before log persistence, SSH `exit-status`, channel close, and Runtime reap. Host timing covers body reception, callback queue/body and response readiness; guest timing covers each connection/write/first-byte/total attempt. Guest timings require an updated Tool image and new run ID; host timings require updated worker code and a new run ID. No host apply or retraining. |
| `guest_collector_drain_ms` | 1 | Nonnegative integer milliseconds to wait after a Tool command exits before requesting collector finalization. Positive values, including `1`, work with existing ToolBridge binaries supporting `CLAWBOX_GUEST_COLLECTOR_DRAIN_MS`, without rebuilding templates. `0` requires `collector_drain_zero: true` in ToolBridge's `--self-test`; rebuild the selected Tool image if that capability is absent, or use `1`. The current ClawTune collector waits for a completed ring-poll generation, bounded by 30 ms, instead of unconditionally sleeping 30 ms; deploying that collector source change requires rebuilding and qualifying the selected Tool image. Applied at creation and restart. Use a new run ID and qualify the selected value. No host apply or retraining is required. Tool concurrency and fail-closed telemetry validation are unchanged. |
| `runtime_trace_content_retention` | `failures` | `failures` keeps structured trace identities and measurements, failed/timeout Tool output, and content needed for replay completeness, but omits raw hook payloads, LLM messages/model bodies, and successful Tool output. `all` restores those bodies with the 64 MiB full-audit limits. Use a new run ID; no host apply, image rebuild, or retraining is required unless the packaged ClawTune source itself changed. |
| `runtime_log_retention` | `failures` | On successful sessions, keep whitelisted `host_kb_client_prediction` and `sidecar_http_timing` records in `sidecar-client-timing.jsonl`; omit full Agent stderr, sidecar, policy-SSH, gateway, and model-relay logs. Agent failure, replay invalidity, or any failed Tool call retains full Runtime logs. `all` retains them for every session. |
| `runtime_trace_flush_span_start` | `false` | Boolean. The OpenClaw plugin appends the same trace records and drains its write queue at agent/session end. `true` additionally calls `fsync` on trace metadata and every span start for host-crash durability; this can build an I/O backlog that delays final response. Independent of trace content/log retention. Requires a new run ID, without host apply, image rebuild, or retraining. |
| `runtime_fast_module_resolution` | `true` | Boolean. Cache module-format resolution for regular direct `dist/*.js` chunks of the immutable installed OpenClaw module package; other imports and package layouts retain Node resolution. Requires `module.registerHooks` (supported Runtime: Node 22.23.2). `false` disables the shortcut for comparison. Requires a new run ID, without host apply, image rebuild, or retraining. |
| `runtime_node_compile_cache` | `false` | Boolean. Whether the Runtime agent uses Node's on-disk module compile cache. Disabled by default because each fresh session VM launches one agent and cannot reuse the cache it generates. Set `true` for cache comparisons or a Runtime template with a prepared compatible cache; the prepared cache requires an image/template refresh. Changing only this field requires a new run ID, without host apply, image rebuild, or retraining. |
| `runtime_workdir_validation` | `root_once` | `root_once` or `per_call`. In recorded replay, reuse the first successful remote directory check for a direct fixed workspace root such as `/testbed`, within the same SSH backend. Explicit subdirectories, nested roots and live remote-skills sessions retain per-call checking. Requires a stable root: do not replace it with a symlink during the task. Missing directories still fail when executing. `per_call` restores the original checks. Applied by the Runtime Node preload to the supported OpenClaw bundle; requires a new run ID, without host apply, Runtime/Tool image rebuild or retraining. |
| `runtime_signal_validation` | `compiled` | `compiled` or `python`. Compile the immutable ClawTune signal JSON Schema once using the Runtime's existing `jsonschema-rs==0.63.2`; retain all schema/identity checks, original rejection diagnostics and synchronous KB updates. `python` uses the original validator. Delivered by the sidecar launcher; requires a new run ID, without host apply, Runtime/Tool image rebuild or retraining. |
| `retain_standalone_pmu_artifacts` | `false` | Do not write duplicate `pmu-profile-*.json` files. PMU profiles remain embedded in required cgroup-resource evidence. Set `true` only for compatibility or a directed PMU audit. |
| `retain_tool_resource_timelines` | `false` | Omit per-poll Tool resource timelines after online observation/label construction. CPU and memory peaks, baseline/delta, PMU, sample count/quality, coverage, and execution identity remain. Set `true` only when raw points must be audited or labels must later be reconstructed from archived artifacts. |
| `prediction_record_detail` | `compact` | `compact` retains prediction point values, source/fallback, reservation, actual/error/coverage, telemetry validity, identities, and hashes of the omitted full model structures. `all` retains repeated backend models and Runtime metadata. |
| `memory_log_interval_seconds` | 10 | Interval for writing host resource/queue trend snapshots to the event stream. It does not change the 0.2-second internal sampler, peak calculation, or admission/watermark control. |
| `model_request_content_retention` | `failures` | `failures` keeps compact successful Model Gateway records and exact request/response content only for incomplete, errored, non-200, or undelivered requests. `all` retains exact content for every request for a full-audit run. The setting changes result retention only; use a new run ID. It requires no host apply, image rebuild, or retraining. |

Snapshot hot-page preparation is controlled by
`environment.resources.managed_snapshot`; see the snapshot limits above.

Creation retry uses backoff and releases lifecycle slots while waiting. Ambiguous
HTTP failures use ownership reconciliation rather than blindly creating another
VM. The API and SDK must support the corresponding lifecycle deadlines.

The KB options require the host-live Runtime/Tool image update once. Subsequent
value changes require a new run ID, with no host apply, image rebuild, or
retraining. Host-live requires OpenClaw and an explicit validated seed directory
in `evidence.prediction_artifact`. The host endpoint uses the existing configured
policy listener and pair credentials; no guest scope-selection option exists.
With `host-live`, default logging filters `host_kb_client_prediction` and `sidecar_http_timing` records
into `openclaw/SESSION/sidecar-client-timing.jsonl`; full `sidecar.log` is kept
only for failed sessions or `runtime_log_retention: all`. Durations use seconds
and include the client request/response path. Sidecar HTTP records include
request/response boundaries and nested prediction, trace, and monitor stages;
`thread_cpu_seconds` excludes off-CPU time for each stage. Do not add nested
timings to total latency. See [results](results.md) for scope.
This launcher instrumentation needs a new run to collect data, with no host
apply, image rebuild, or retraining.

The host HTTP ledger separates `callback_queue_seconds` (executor waiting)
from `callback_seconds` (callback execution, including locks and policy waits).
Both are included in `latency_seconds`. The Runtime `policy-ssh.jsonl` records
`bootstrap_seconds` from Python module initialization through shim entry,
`ssh_reaped_at` as Unix seconds, and `completion_post_seconds` for the complete
HTTP exchange including retries. Interpreter startup is outside the bootstrap
measurement. These fields require a new run, without host apply or image rebuild.

Exact pending-memory scans read current VM cgroup charges in one read-only host
child process; they do not cache counter values between scans. The policy owner
revalidates claim identities, baselines and reservation amounts before committing
admission. Counter failures still propagate. This automatic host implementation
change requires qualification and a new run ID, without host apply, image rebuild
or retraining.

The Runtime image patch batches remote filesystem `stat` into an existence and
canonical-path request, followed by a combined hardlink-count and attribute
request. The local mount-boundary check runs between them. Existing files use
two SSH calls (previously four); missing files still use one. The Read tool
reuses content between MIME detection and result construction within one
invocation only. For a mount root directly under `/` (for example `/testbed`),
an ordinary Read uses one remote call instead of six: the pinned read opens
each path component without following symlinks and checks the opened file's
type and hardlink count. Nested mount roots retain the canonical-path check
and use three calls. Failed filesystem reads retain the original access
checks; cancellation, policy rejection, timeout and transport errors propagate
without another call. Concurrent and subsequent Read invocations read independently. These automatic
optimizations have no configuration switch. They require a refreshed
Runtime image/template, qualification, and a new run ID; no Tool image rebuild,
host apply, or retraining is needed.

Compact `policy_http_timing` also covers KB preview, prediction and observation.
`knowledge_seconds` measures the awaited KB round trip (including a claim on
admission), even on failure; it is part of request latency. Host-KB operation
journals partition `owner_queue.seconds` into `parent_outbox_seconds` (enqueue
to sender), `ipc_seconds` (serialization, transfer and receiver scheduling),
`child_inbox_seconds` (receipt to first dequeue), and `session_serial_seconds`
(first dequeue to execution, including any same-session commit wait). These
durations use host monotonic seconds, exclude prediction computation and sum
to the queue total. `request_operation` and owner-local `request_sequence`
identify the queued operation. They are always recorded with updated host code
and a new run ID; no host apply, image rebuild or retraining is required.

Host knowledge updates share identical coverage and parent-search results across
resource targets for that update only. Target statistics, node membership and
ordering, and committed generations are unchanged. This automatic optimization
requires updated host source and a new run ID, not a seed rebuild or retraining.

Native plugin `completion_duration_ns` includes scope lookup, completion report,
and telemetry lookup time, including failed requests. Host bridge executions
(`executionBackend: hook-only`, `sandboxExecEnvelope: true`) omit the two local
lookups and retain the completion report and exact execution ID; their Tool
measurements come from the host. ClawTune skips its 750 ms scope grace period
only for execution IDs absent from its local registry. These fixes require
current ClawBox and ClawTune sources, a refreshed Runtime image/template, and
a new run ID; no Tool image rebuild, host apply, or retraining is needed.

## Inference and measurement

Collector refresh includes the source collector's `jsonschema-rs==0.63.2`
compiled package and metadata in its content manifest and image overlay.
The source Tool image must supply these files in its Python 3.11 environment.
Existing templates are unaffected; refreshed images/templates need a new
qualified run, without host apply or KB retraining.

The collector refresh helper's `--retire-replaced-templates` option defaults to
off. When enabled, it deletes each recorded old Cube template only after checking
its distinct replacement is READY and image identities match. It preserves
Docker images; deleted template IDs require using the new workload manifest and
a new run ID. See the [collector refresh walkthrough](workloads.md).
Its `--minimum-free-gib` option defaults to 64 GiB and applies to every checked
filesystem. This is a build stop floor, not a guarantee of Cube admission or
enough space for the full corpus. Set it above the host's snapshot storage
reserve, allowing for concurrent builds; verify reclaimed space with `df`
because reflink copies can share physical blocks.
`--remove-local-image-after-ready` defaults to off. When enabled, it removes the
exact local target tag only after its registry digest is recorded and the new
template is READY with that digest. Registry content, templates, unrelated local
images and Docker volumes are not removed.

`execution.tool_runtime_overlay` optionally installs a small collector repair
after each Tool VM is created and before its preflight or first Tool call. `path`
is an absolute host path, `sha256` authenticates the archive, `max_mib` defaults
to 64, and `install_timeout_seconds` defaults to 30. The archive produced by
`scripts/package-tool-runtime-overlay.py` contains the Tool Bridge, sidecar
sources, contracts, helper, ClawBox protocol code, and compiled jsonschema-rs
dependency. Installation emits timing evidence and does not mutate the template.

`agent.driver` defaults to `openclaw`; `inference.backend` defaults to `replay`.
Replay serves recorded model responses and executes Tools normally. `serving_sim`
uses live simulator scheduling and token timing for the adapted responses;
Tools still execute in real VMs. Qualification accepts replay, serving_sim and
API inference. API qualification runs the selected complete live tasks, including
child Sessions, with the configured credentials and arm timeout. It does not
inject the single-step replay stop. Fields below are in
`inference.configuration`. Its schema lists the accepted keys and nested launch
fields; unknown keys, invalid types and misplaced execution/agent settings fail
validation. Integers cannot be booleans or fractional numbers; numeric timing
values must be finite. Omitted optional overrides remain omitted.

`qualification_max_parallel_sessions` is not a public setting. Use workload
`submission.max_active_sessions` for formal sessions, and `qualify --concurrency`
for the smoke bound. Qualification writes its bound into its own derived
execution settings, respecting the formal active cap and fixed CPU slots;
it does not alter the original workload. The specialized Tool-placement gate
uses ordinary corpus smokes without its formal fixed slots.

| Field | Default | Meaning |
| --- | --- | --- |
| `model`, `base_url` | Explicit configuration, or `clawtune_config` | Provider model and endpoint; serving_sim requires both explicitly |
| `api_key_env` | `OPENCLAW_API_KEY` | Name of the host environment variable holding the credential |
| `time_scale` | 1.0 | Nonnegative multiplier on replayed model delays and the recorded-duration input to automatic Poisson arrival windows; does not scale simulator decode time |
| `max_model_steps` | Unset | Positive integer model-call prefix limit for replay/serving_sim; rejected for API tasks. Qualification sets 1 for its derived replay/simulator smoke only. |
| `repo_fingerprint` | Case repository, then case ID | Fallback identity in worker prediction/model paths; does not replace an explicit case repository |
| `qualification_case_limit` | 16 cases | Positive integer; maximum distinct real-VM smoke cases, evenly sampled in workload order including the endpoints. All source inputs are still validated and receipt-bound. Increase to the corpus size for full execution coverage. Does not change formal workload size. |
| `qualification_simulator_cluster_count` | 1 cluster | Positive integer; managed simulator clusters used by qualification, capped by formal `serving_sim_launch.cluster_count`. A single-cluster smoke does not prove cross-cluster routing or capacity. Formal startup checks every configured cluster before VM admission. |
| `serving_sim_catalog_manifest` | Required for `serving_sim` | Absolute path to the version-2 CPU `manifest.json` produced by `prepare-serving-sim`; set workload `tasks.input` to its `workload.json` and clear `tasks.cases`. CPU runtime does not read replay/catalog files. The simulator must serve the matching `catalog.json` and `traces/`. |
| `serving_sim_topology_digest` | Unset | Expected `topology_digest` returned by the ClawBox adapter's `/v1/clawbox/simulator/info`. Set this to reject a changed topology during matched comparisons; when unset, the actual digest is recorded without an equality requirement. |
| `serving_sim_diagnostic_interval_seconds` | 1.0 seconds | Positive finite interval for client process/FD/event-loop samples, and managed server samples. Request diagnostics retain stages and exception chains without extra prompt/response copies. |
| `serving_sim_diagnostic_detail` | `full` | `compact` omits verbose native signal payloads and repeated full pool snapshots/cost provenance. With GPU-aware reclaim, it retains phase changes, reclaim-threshold crossings, actions and at most one repeated queued summary per second across the coordinator; suppressed counts are retained in aggregate result metrics. Native and forecast phases are tracked independently, so alternating message types alone do not count as transitions. `gpu_signal_metrics.pressure_rechecks` and `progress_notifications` count pressure callbacks requested and shared-condition notifications. Every signal still updates the live estimate and policy state. Request stages, errors and lifecycle events remain recorded. Diagnostics are buffered, flushed at process samples/errors and closed normally. Use a new run ID when changing this field. |
| `serving_sim_keepalive_expiry_seconds` | 2.0 seconds | Idle HTTP connection reuse lifetime; nonnegative and finite, 0 disables idle reuse. Keep below the server's idle timeout (Uvicorn default: 5 seconds) to avoid racing server-side close. Active model/signal streams are unaffected; failed model requests are not automatically resubmitted. |
| `serving_sim_model_io_process` | `true` | Run model HTTP connection/read/response assembly in one dedicated process to avoid contention with worker threads. Policy signal callbacks remain in the owning worker; GPU configuration, inputs, response validation and cancellation are preserved. Request diagnostics move to `serving-sim/<arm>/model-io/`; the parent's diagnostics still measure its signal loop. A child failure fails pending requests without retry. Set false for an in-process comparison. Requires current host source and a new run ID; no image rebuild, host apply or retraining. |
| `serving_sim_launch` | Required for `serving_sim` | Managed local simulator configuration below. Qualification and each formal arm launch a fresh service; success, failure and timeout all finalize it. The experiment workflow does not support omitting launch settings for an externally managed service. All `serving_sim_*` keys require the simulator backend. |
| `runtime_startup_timeout_seconds` | 60 | Integer 1–3600; Runtime setup, SSH preload startup and sidecar readiness budget. Shipped per session; no template rebuild. |
| `runtime_completion_watch_seconds` | 10 | Integer 1–60 seconds. With Runtime completion notifications, the interval between exit-file checks when no usable wakeup arrives. With notifications disabled, bounds each directory-watch attempt. A delivered wakeup is checked immediately. Requires a new run ID; no host apply, image rebuild or retraining. |
| `runtime_completion_notifications` | `true` | For snapshot-enabled OpenClaw Runtime VMs, send an authenticated wakeup after the exit file is written, replacing repeated directory-watch connections with local waits and bounded file reconciliation. The exit file and task validator remain authoritative. `false` selects directory watching for comparison. Requires updated host code and a new run ID; the helper is installed during Runtime setup, so no image rebuild, host apply or retraining is needed. `runtime_completion_wait` events record notification reception, file-check count and wait seconds. |
| `openclaw_bin` | `openclaw` | Guest executable |
| `openclaw_exec_yield_ms` | Unset | Optional integer from 10 to 120000 milliseconds for background-capable OpenClaw exec calls. Synchronous replay recordings disable automatic background execution; see [workloads](workloads.md). |
| `openclaw_tool_home` | `/root` | Absolute home directory inside the Tool VM. OpenClaw shell commands use it to find the image's Git and Conda configuration. Change for a custom Tool user; takes effect with a new run ID, without host apply or retraining. |
| `clawtune_config`, `clawtune_root` | Unset | Reuse a ClawTune model configuration and optional source root (otherwise `CLAWTUNE_ROOT`, then sibling ClawTune). Paths resolve relative to baseline.yaml. `clawtune_root` requires `clawtune_config`; config owns model/endpoint/credential, so explicit `base_url`, `model`, `api_key_env` conflict. Not supported with serving_sim. |

Fields under `agent` for shared OpenClaw Sessions:

| Field | Default | Meaning |
| --- | --- | --- |
| `subagents` | `false` | Enable native Gateway execution and Session tools, including `sessions_spawn`, inside the existing Runtime. Requires `driver: openclaw`, `inference.backend: api`, `conditions.prediction_source: host-live` with a validated seed, and `mechanisms.idle_reclaim.scope: tool`. Runtime remains resident. |
| `subagent_max_concurrent` | `8` | Integer 1–128; maximum concurrent native child runs across this Runtime's Gateway. This is not a VM count or a CPU reservation. Native OpenClaw also limits each parent's active children to its default of 5. |
| `subagent_max_spawn_depth` | `1` | Integer 1–5; nesting depth of native subagent spawning. Depth 1 allows root children; deeper nesting requires increasing this field. |

These fields require a new run ID and qualification. First install matching
ClawBox host code and refresh the Runtime predictor/plugin; no Tool image rebuild,
KB retraining or host apply is required for these fields. Replay/serving_sim child
trajectories are not synthesized. Concurrent model waits are tracked by request
ID. Host prediction receipts distinguish gateway, runtime, logical Session, run
and tool call; sharing a Tool VM does not merge these invocations. Learning still
uses the pair's shared KB namespace. Equal live API prompts remain separate
requests; only an explicit shared request ID identifies a retry. Native artifact
validation checks physical Runtime ownership and includes all child recordings.

ClawTune Session publications expose `active_child_session_keys` and a nullable
`wait` relation (`subagent_completion`, `any` or `unknown`). ClawBox carries
`logical_session_id`, `session_key`, `agent_id`, `run_id` and `tool_call_id`
through the Tool execution envelope, host admission ledger and worker events.
These are scheduling inputs only; this release does not assign different CPU
priorities. serving_sim remains keyed by the physical pair and request ID because
the model HTTP path has no authoritative logical Session correlation field.

The awaited agent-start hook registers each logical Session with the host. A
pair observed to contain multiple Sessions is protected from Runtime checkpointing;
Tool reclaim retains its activity/admission fences. Child next-LLM forecasts do
not predict parent completion; absent or unknown parent waits stay unknown.
Native child cleanup and stable idle state of every observed Session gate final collection.
Five seconds of stable idle plus polling/transport are included in completion
latency. The first CLI reply is saved as `initial_root_response`, with drain
evidence under `shared_sessions`; subsequent replies are in Runtime traces.

Qualification limit changes require a matching receipt and a new run ID when
editing a frozen specification; no host apply, image rebuild or retraining.
Required native snapshot/NUMA probes and input validation remain enabled.
Use `python3 scripts/configure-simulator-ports.py --base-port PORT --cluster-count N`
on the Linux host to preview port reservations (`N` defaults to 1).
Add `sudo` and `--apply` to merge live reservations, verify readback and persist
them for reboot. This host-only setting needs no guest rebuild or retraining;
repeat it when changing the simulator listener range.

`inference.configuration.serving_sim_launch` fields:

| Field | Default / requirement | Meaning |
| --- | --- | --- |
| `venv`, `trace_catalog` | Required absolute Linux paths | Existing simulator environment and GPU-side catalog. Simulator source is bundled with ClawBox; CPU scheduling does not parse the catalog. |
| `cpu_affinity`, `cores` | Required | Distinct real logical CPU IDs and their count; this is the total real CPU budget across all clusters. IDs must be outside configured VM compute CPU sets and within supervisor affinity. With multiple clusters, each process gets one CPU and assignments wrap round-robin. |
| `topology` | Required | Native simulated GPU topology for each independent cluster, e.g. `8A`; separate from real CPU budget. |
| `scheduling_policy` | `native` | GPU scheduling arm: `native`, `continuum`, or `thunderagent`. Continuum uses the bundled qwen36-r2 prefill profile; ThunderAgent uses the bundled Dynamo policy. Keep all other inputs equal and use a new run ID for each arm. |
| `collaboration_policy` | `"off"` | Use `"off"` to disable CPU feedback or `joint-kv` with `thunderagent` or `continuum` to adjust KV retention on the owning worker. ThunderAgent also supports `retention-only` with the same overlay and the bridge disabled. Native requires `"off"`. Policy and timing changes require fresh qualification and a new run ID. No host apply, template rebuild or retraining is needed for compatible templates. |
| `collaboration_forecast_horizon_seconds` | 120 seconds | Positive finite maximum remaining gap for KV retention. A longer valid forecast releases an existing pin. |
| `collaboration_event_grace_seconds` | 5 seconds | Positive finite pin grace after Tool completion or Runtime readiness. |
| `collaboration_late_grace_seconds` | 2 seconds | Positive finite tolerance after a forecasted handoff. Forecasts still expire at `observed_at + valid_for_s`. With no valid evidence, the pin uses its original base deadline. |
| `decode_time_scale` | `null` (calibrated timing) | Positive finite multiplier for the decode part of each native step. Excludes `tpot_ms`; requires the upstream hybrid step model. Non-physical; prefill and block copy/zero work remain unchanged. Manual `serve`: `--decode-time-scale`. |
| `tpot_ms` | `null` (calibrated timing) | Positive finite target milliseconds per output token, replacing the decode part of each step. Excludes `decode_time_scale`; requires the upstream hybrid step model. Non-physical; queueing, prefill, maintenance and transport still affect observed timing. Manual `serve`: `--tpot-ms`. |
| `forecast_interval_seconds` | 0.5 seconds | Minimum interval between same-phase response forecasts; positive and smaller than validity. Manual `serve`: `--forecast-interval-seconds`. |
| `forecast_window_seconds` | 5.0 seconds | Positive rolling token-speed window and maximum age for reusing an engine rate in queue ETA. Manual `serve`: `--forecast-window-seconds`. |
| `forecast_validity_seconds` | 2.0 seconds | Positive forecast lifetime; expires independently of its predicted completion deadline. Manual `serve`: `--forecast-validity-seconds`. |
| `cluster_count` | `1` in the schema; `2` in the default Full1280 baseline | Number of independent simulator clusters. Full1280 uses `topology: 8A`, giving 16 A-role engines, with `tpot_ms: null` and `decode_time_scale: null`. Managed clusters use consecutive ports beginning at `base_url`; the entire range must fit below 65536 and be unused. Use multiple `8A` clusters to add capacity, not one enlarged topology. Changes require qualification and a new run ID; no VM image rebuild or retraining. |
| `routing` | `sticky_balanced_by_case` | The only supported pool route. Sorted cases assign each unique trace round-robin once; all sessions and Tool audits for that trace remain on the same cluster. |
| `persistence` | `final` | `native` or `final`; current sim-release uses the same native incremental-input flushing and shutdown-only final summaries for both. ClawBox verifies successful native close. |
| `nofile` | 65536 descriptors | Minimum process soft limit. A lower hard limit fails with a remedy; configure the host/service limit before retrying. |
| `startup_timeout_seconds` | 180 seconds | Positive finite readiness deadline; startup failure is recorded and owned resources are closed. |
| `shutdown_timeout_seconds` | 720 seconds | Positive finite graceful-close deadline. Forced termination is a finalization failure. |
| `tokenizer_dir` | Unset | Optional absolute path to the existing native tokenizer assets; otherwise native lookup applies. |
| `cache_dir` | Unset | Optional absolute path to the existing cache used by simulator setup. Sets `SERVING_SIM_CACHE` in the child, including processor metadata lookup; otherwise inherited `SERVING_SIM_CACHE` or the launcher's default `venv.parent/cache` applies. |
| `hf_hub_cache` | Unset | Optional absolute Hugging Face hub cache directory; sets child `HF_HUB_CACHE`. Needed to reuse pinned processor metadata from another account/cache. Independent of `tokenizer_dir`; otherwise inherited Hugging Face cache settings apply. |

Scheduler collaboration protocol 1 attaches `program_id` and `turn_id` to each
model request. The joined service rejects `final`. Continuum consumes recorded
`tool_names` at request finish. ThunderAgent classifies every turn as ordinary.
With `joint-kv`, the CPU sends handoff and restore
forecasts, Tool updates, readiness and terminal events in program order. The
GPU updates existing KV pins and releases program state at termination.
ThunderAgent retains its native classifier and worker selection. Continuum
retains its program ordering. With `"off"`, the managed worker sends only
`program.finished` or `program.cancelled`. These release the session prefix,
KV policy state and native classifier charge without adding a model call.
GPU-to-CPU response forecasts are configured independently.

Managed launch requires explicit `base_url`, `model` and optional `api_key_env`,
using local HTTP on `127.0.0.1` or `localhost`; `clawtune_config` cannot override
that endpoint. With `cluster_count > 1`, `base_url` names cluster 0 and the
remaining clusters use consecutive ports. Existing listeners/output directories
are never adopted. The
launcher also exposes `--nofile` (65536) and
`--diagnostic-interval-seconds` (1.0 seconds) for manual services. A finalized
report is distinct from timing validity: inspect native `validity.json` and
`correctness.gpu_validity` before making performance claims.
These reports retain native `non_physical` settings and per-cluster lag; no
fixed-threshold warning verdict is synthesized. `/v1/clawbox/simulator/info`
also reports `decode_time` and `non_physical`; both are empty when speed
overrides are absent. Managed startup verifies the requested decode settings. Speed
overrides do not change `k=1`, recorded output token counts or arrivals.

Changes require a new run ID and matching qualification, but no guest image
rebuild or prediction retraining. Host apply is needed only if the saved host
CPU/resource configuration or service hard limits must change. Reuse the
installed simulator environment; setup/rebuild is required only when its actual
dependencies or native assets change. A partially consumed GPU run cannot resume;
abort/clean it up and preserve its artifacts before starting a new run.

Put credential values in the environment or selected credential configuration,
not experiment YAML. A selected `clawtune_config` supplies the endpoint, model,
and credential; duplicate direct provider fields are rejected. Model-wait prediction/oracle settings are unsupported;
checkpoint decisions use actual outstanding model requests.

For `serving_sim`, `base_url` points to one fresh simulator service or the first
service in a managed pool. Every cluster uses virtual clock speed `k=1`.
`time_scale` must be absent or 1; recorded delays are not added to simulator
latency. Use a dedicated `api_key_env` such as `CLAWBOX_SIM_API_KEY`;
it may be unset when the simulator has no authentication. A provider-specific
`clawtune_config` must be removed to use the explicit simulator endpoint.
The experiment worker launches this adapter from the configured managed launch.
For standalone adapter diagnostics, use `python3 -m clawbox.integrations.serving_sim`
from the ClawBox checkout, or the installed `clawbox-serving-sim` command.
Standalone service flags do not replace the managed experiment contract. This adapter imports the bundled
GPU application. Adapter protocol 4 adds scheduler-policy identity and the protocol-1 CPU/GPU collaboration endpoint while retaining expiring current-response forecasts and process-handle mappings
to the existing chat stream without another per-request round trip. Its management
paths are `/v1/clawbox/simulator/info` and `/request-signals/clawbox/events`.
`/v1/clawbox/simulator/tool-outcomes` audits recorded versus actual Tool failures
only at session finalization when needed. The GPU service retains the recordings;
CPU sessions retain only actual requests, replies and live process identities.
Native GPU scheduling is unchanged. The shared signal feed additionally contains
`response_forecast`. Native events keep their meanings. The host assigns each
session to one of eight ordered callback queues. Sessions in different queues
can progress independently. In `observations.jsonl`, a delivered signal's
`signal_age_seconds` includes clock-adjusted `transport_age_seconds` and
`callback_queue_seconds`. Forecast validity and remaining time also account for any subsequent wait
to update policy state. Pending updates share one acquisition of the admission
lock without waiting for more observations.
Requalify and use a new run ID after updating host code. No host apply, image
rebuild or retraining is required.

`inference.configuration.policy_ssh_preload` is a boolean, default `true`.
It requires Linux Runtime VMs with Python `fork` and Unix descriptor passing.
Imports are retained in a private per-Runtime listener; each command still runs
in a fresh process with the caller's stdio, cwd, environment and cancellation.
`false` selects ordinary Python startup for comparisons. Changes require updated
host source and a new qualified run ID, not host apply, images or retraining.

`inference.configuration.policy_ssh_control_persist_seconds` is an integer from
0 through 300, default `60`. It bounds the idle lifetime of the per-Runtime
OpenSSH master used for authenticated Tool calls; `0` disables connection reuse.
The private control path includes a digest of sandbox ID, endpoint epoch, host,
port and host-key alias. A changed route therefore creates a new master. Each
Tool command still receives a separate channel, admission, timeout, cancellation
and completion record. This needs updated host source and ToolBridge, a rebuilt
and qualified Tool image, and a new run ID; no Runtime image, host apply or
retraining is required.

`inference.configuration.clawtune_console_mode` accepts `quiet` (default) or
`verbose`. It controls only plugin per-turn console summaries. It does not
disable structured traces or warning/error logs. A change requires a new run ID;
host apply, image rebuild and retraining are unnecessary.

The adapter ships simulator tree `1d67c50c346d38f632033e6f06aa081218505d5c`,
derived from sim-release `ab16142d9835052d5966f3c19679ce6d22789004`.
Launch verifies that required bundled source, profile and native assets are
installed. The launch receipt records `simulator_revision`, `simulator_source`
and `scheduling_policy`; retain prior baseline revisions and use a new run ID
and qualification after changing the ClawBox asset or scheduling arm.
Its standard topology enables shared-prefix checkpoints; retain the revision
and topology digest when comparing runs. The updated Mooncake shim requires
setup/build in the new checkout. ThunderAgent requires a rebuild of the Dynamo
shim for terminal release (see the [guide](guide.md)). Original `history_tokens` values are preserved
in prepared GPU traces. TraceLab synthetic sources missing that field must be
regenerated upstream before preparation; ClawBox never invents missing history.
This does not add TraceLab support to the OpenClaw-only trace importer.
It explicitly uses `prompt_source=actual`: prefill and KV state depend on the
Agent's actual messages. Trace-prompt replay, accelerated warm-up and
`serve-many` are not exposed by this integration. Retain `k=1` and fresh
independent cluster state per arm. Managed pools start all clusters before
waiting for readiness, consume every cluster's signals, and require every
cluster to finalize. Do not interpret upstream trace-prompt capacity measurements
as capacity measurements of this actual-prompt workflow.

`prepare-serving-sim` requires the original format-5 source, its adapted CPU trace,
and the configured prediction artifacts offline. Its new output directory contains
the GPU catalog/traces, CPU workload/manifest, and separate provenance. Existing
version-1 bundles must be prepared again. Changed task inputs or prediction
artifacts require preparation and qualification with a new run ID. These input
changes do not require host apply, image rebuilding, or retraining by themselves.

| Launcher option | Default / requirement |
| --- | --- |
| Command | `setup`, `check`, `smoke`, or `serve`; setup installs dependencies/builds native libraries, check only verifies them |
| `--venv` | `SIM_VENV`, otherwise `~/.cache/clawbox/serving-sim/venv`; use a dedicated Python environment |
| `--cores` | 4 real logical CPUs selected from allowed affinity; prefix with `taskset -c CPU_LIST` on a shared host |
| `--topology` | `8A`; simulated GPU topology, independent of real CPU count |
| `--scheduling-policy` | `native`; choose `native`, `continuum`, or `thunderagent`. Continuum profile and ThunderAgent YAML are bundled. |
| `--collaboration-policy` | `"off"` by default. For `serve`, `retention-only` requires ThunderAgent. `joint-kv` requires `--scheduling-policy thunderagent` or `continuum`. The matching horizon/event/late-grace options are positive seconds and default to 120/5/2. |
| `--trace-catalog` | Required by serve; use the prepared bundle's catalog |
| `--out` | Required new directory for serve/smoke; preserve completed outputs |
| `--persistence` | `native` (default) or `final`: both preserve the current simulator's incremental input writes, periodic flush/step release and final summaries at graceful shutdown. Stop with Ctrl-C/SIGTERM and verify `clawbox-persistence.json` has both `finalized: true` and `native_close_succeeded: true`. Abrupt termination leaves incomplete reports. |
| `--host`, `--port` | `127.0.0.1`, `8000` |
| `--k`, `--v0` | Virtual clock speed 1 and initial virtual seconds 0; real CPU runs require k=1 |
| `--api-key-env` | `CLAWBOX_SIM_API_KEY`; unset means no authentication |
| `--tokenizer-dir` | Unset; use the simulator's validated pinned metadata cache |
| `--ssl-keyfile`, `--ssl-certfile` | Unset; optional TLS file paths |

Prerequisites are Linux x86-64 or ARM64 (ARM64 glibc >= 2.38), bootstrap Python 3.12+,
uv, git, Cargo/Rust with edition-2024 support, a C/C++ compiler and working Docker.
ClawBox supplies the ARM hash lock with the upstream package versions; x86-64 uses
the upstream lock. Setup reuses complete pinned metadata (`HF_HOME` controls its cache).
`GLOO_SOCKET_IFNAME` defaults to `lo` only in this launcher. Reuse these explicit
environment/cache settings in fresh shells; existing verified environments need only check.
The adapter does not rebuild VM images or retrain ClawTune. Native dependency changes
require setup; changing service settings requires a fresh service and new run ID/qualification.

When upgrading from the older simulator, run setup in a new simulator checkout
and dedicated environment: this release requires the simulator's own Rust
extension in addition to the Dynamo/Mooncake libraries. ARM setup uses matching
package versions with ARM wheel hashes. Preserve `realized.json`,
`realized-inputs.jsonl` and `realized-tokens.bin` together: the summary now refers
to incremental message/token data. The native
`serving_sim.joined.realized.read(output_path, records, messages=True)` reader
reconstructs full inputs offline; CPU scheduling does not consume these files.

Use a separate fresh service for qualification, then restart
it before a formal arm so KV state cannot leak across arms. Qualification uses
the first model call and real Tool execution per case. It does not establish
target-concurrency capacity or validate GPU hardware.
The separate snapshot probe checks the configured VM pair's checkpoint/restore
capability using a known idle pair; it does not establish GPU-triggered reclaim
or ETA prewarm coverage. Use the explicit evaluation checkpoint gate to exercise
restore paths in a bounded smoke; it is not evidence of pressure-policy effectiveness.
The topology digest covers expanded topology settings; it does not identify
native source code, tokenizer files or cost-model assets. Freeze those inputs
separately and retain the simulator's native configuration and validity outputs.

`mechanisms.idle_reclaim.policy: gpu` requires `inference.backend: serving_sim`
with either `scope: tool` or `agent_and_tool`. Its editable options are:

| Field under `mechanisms.idle_reclaim` | Default | Meaning |
| --- | --- | --- |
| `gpu_reclaim_min_remaining_seconds` | 1.0 seconds | Minimum fresh predicted response remaining time for pressure-driven checkpoint selection; nonnegative. |
| `gpu_signal_max_age_seconds` | 5.0 seconds | Maximum age of a usable GPU estimate; strictly positive. Missing, expired or unmodelled estimates cannot authorize GPU-aware reclaim. |

`mechanisms.restore.prewarm` is independent of reclaim policy and scope:
`off` (default) or `eta`. ETA mode requires snapshot reclaim and serving_sim.
`prewarm_lead_seconds` defaults to 2.0 positive seconds, an explicit budget for
restore plus margin, not a measured cost. When fresh remaining time is at most
this lead, restore Runtime first (including its model relay), then Tool and its
bridge using ordinary memory admission. Resident VMs are skipped. Pending work
revalidates ETA before starting; already committed restore is protected from
immediate re-eviction. Blocked Tool admission retries on later fresh forecasts.
Actual response readiness remains authoritative; commands keep normal admission.

`mechanisms.idle_reclaim.cost_aware` defaults to `false`. With `true`, GPU reclaim
requires `mechanisms.restore.timing` and selects the largest usable interval:
fresh response remaining time minus estimated checkpoint, restore/readiness,
safety margin and minimum released interval. Admission queue estimates advance
restore preparation but do not increase this reclaim threshold: congestion must
not suppress the idle reclaim needed to relieve memory pressure. It excludes intervals below
zero and retains the ordinary active-Tool/shared-Runtime safety rules. Memory
pressure still triggers reclaim; this option does not checkpoint every wait.

`mechanisms.idle_reclaim.order` defaults to `lru`. With `next_use` and
`idle_reclaim.policy: wait`, choose the safe idle candidate with the longest fresh
predicted response interval, breaking ties by LRU. If no candidate has a usable
forecast, use ordinary LRU. This changes ranking only: no new hard cost gate, no
additional forecast-triggered reclamation scans, and no relaxation of active-Tool,
response-ready or in-progress protections. It requires GPU response forecasts;
use a new run ID after changing the baseline. No host apply, template rebuild or
retraining is required. Predicting a later response does not guarantee later Tool
use or equal reclaimed physical bytes; validate both throughput and memory pressure.
`sandbox_paused.victim_selection` records the chosen request IDs, claim time and
remaining-time estimate for this order; a null estimate records the LRU fallback.

`mechanisms.restore.timing` defaults to `null`, preserving fixed ETA lead behavior.
During ETA prewarm at home, the Runtime can receive its response while the Tool
is still restoring. Tool admission and final validation join the outstanding
prewarm. Peer placement retains pair-wide serialization.
Set it to the following object to learn per-arm rolling costs. It requires snapshot
pause and at least one of cost-aware GPU reclaim, amortized Runtime checkpointing,
`restore.prewarm: eta` or `demand_restore_headroom: true`. The last option
allows identical demand limits in a reactive control with GPU forecasts off.

`mechanisms.idle_reclaim.runtime_checkpoint` defaults to `always`. With
`response_pending`, after Tool checkpoint completes, retain Runtime if a model
response is already ready. With `amortized`, also retain Runtime when a fresh
remaining-time forecast is no greater than its measured checkpoint + restore/readiness
+ safety margin + minimum released seconds. Unknown or expired forecasts allow
ordinary reclamation. The latter mode requires `restore.timing` and GPU forecasts;
both modes require `scope: agent_and_tool` and `placement.resume_policy: home`.
Tool reclamation and all memory admission limits remain in force. Response delivery
waits for the existing checkpoint fence, including when Runtime is retained.
Explicit qualification/page-profile checkpoints retain their prescribed pair scope.
`runtime_checkpoint_decision` events record each second-stage decision and its reason.
Change the baseline and use a new run ID; no host apply, template rebuild or retraining
is needed. This controls whether to start Runtime checkpoint, not cancellation of
one already in progress.

| Field inside `timing` | Default | Meaning |
| --- | --- | --- |
| `initial_checkpoint_seconds` | required, positive seconds | Per-VM bootstrap checkpoint budget; not a measured value. |
| `initial_restore_seconds` | required, positive seconds | Per-VM bootstrap restore budget; include expected readiness work until samples are available. |
| `initial_queue_seconds` | 0 seconds | Per-VM bootstrap admission wait; nonnegative. |
| `prewarm_forecast` | `median` | With ETA, `p25` advances preparation using the conditional lower quartile of remaining tokens if available. Reclaim scoring still uses the median. Requalify with a new run ID. |
| `runtime_respect_prewarm` | `false` | Requires `amortized` and ETA prewarm. After Tool pause, retain Runtime unless a fresh forecast exceeds Runtime checkpoint time plus the pair's restore lead (queue, restore, readiness, margin) plus minimum released seconds. Requalify and use a new run ID. No host apply, image rebuild or retraining. |
| `demand_restore_headroom` | `false` | With restore timing, demand restores may use LOCAL node capacity (MiB) above the normal budget, including when pending reservations fill the budget before observed usage reaches it. Creation and speculative restores retain the ordinary budget. When enabled, a prewarm blocked at that budget yields to actual progress. Once a response is ready for the pair, the same restore ticket can use demand admission after a fresh budget check. The event then reports `promoted_on_response: true` and `speculative: false`. Keeps the selected restore reservation, global limits and the emergency floor. The restore event reports speculative status and byte counts for observed usage, checked request and charge (possibly including earlier requests), operation headroom, ordinary and effective budgets. When `pending_upper_bound` is true the check used nominal pending reservations, which can exceed actual growth. Requalify with a new run ID. No host apply, rebuild or retraining. |
| `interleave_restores` | `false` | For timed snapshots, insert a restore after earlier restores and the next pending Tool request when available. Applies to demand and speculative restores alike. Uses existing admission checks. This can delay Tools. Requalify with a new run ID. No host apply, rebuild or retraining. |
| `admission_mode` | `idle_only` | `idle_only` defers preparation while the compute domain has admission waiters. `queued` allows due forecasts to enter the ordinary restore queue before model demand; memory is charged only at admission, while prewarm concurrency and speculative memory budgets cover the queued preparation. Admission order follows the configured demand headroom and interleaving rules. Pressure relief and memory checks still apply. Earlier speculation can delay later demand; this is an experimental scheduling choice, not a demonstrated throughput benefit. A response reuses committed work; session/arm shutdown cancels a pending memory admission. Requires a new run ID and qualification; no host apply, image rebuild or retraining. |
| `safety_margin_seconds` | 0.5 seconds | Nonnegative pair-level prediction margin. |
| `minimum_released_seconds` | 1 second | Minimum estimated interval after subtracting checkpoint, restore/readiness and margin. Admission queue time affects the restore lead separately. |
| `sample_window`, `quantile` | 32, 0.9 | Latest 1–1024 successful observations per cost bucket; nearest-rank quantile in `(0,1]`. |
| `max_concurrent_prewarms` | 2 | Per-arm concurrent speculative pair preparations, 1–64. |
| `prewarm_memory_budget_mib` | required, positive MiB | Per-arm sum of configured capacities of speculatively restored VMs. Held until response demand or session cleanup, including after preparation completes. This is an additional bound, not a replacement for physical memory admission. |
| `poll_interval_seconds` | 0.1 seconds | Recheck pending work every 0.01–5 seconds, including between fresh forecasts. |

Buckets distinguish role, template, configured capacity, compression and snapshot
tier. Successful checkpoint paths (including pause fencing), restore service, restore admission wait and
Runtime relay/Tool bridge readiness are sampled separately. No old-run costs are
silently imported. Current restore preparation is the sum of missing roles'
restore, readiness and queue estimates plus margin. The queue dispatches due
pairs by smallest remaining-time-minus-preparation-budget, revalidates ETA before
claim, and with `admission_mode: idle_only` defers when actual admission requests
are waiting. `queued` instead starts the ordinary admission wait, allowing it to
overlap inference. Native restores are not preempted. Resource contention after dispatch may still delay completion;
sampled queue cost is a historical estimate, not a reservation of future bandwidth.
Speculative scheduling does not change native GPU timing or authorize Tool work.
With adaptive timing, forecasts for entirely resident pairs do not start empty
preparation jobs or mark the request prepared. Residency is checked again before
claiming; checkpoint-in-progress pairs wait for checkpoint completion. A later
eviction can still trigger preparation. Fixed-lead behavior is unchanged.
Forecast changes trigger reclamation checks only with `idle_reclaim.policy: gpu`;
using ETA with `wait` preserves the ordinary pressure-reclamation trigger path.

`gpu_policy_observation.decision.snapshot_budget` exposes estimates and sample
counts (zero means the explicit bootstrap budget). `snapshot_preparation_dispatch`
records remaining time, slack, memory reservation and budget. `snapshot_response_timing`
records preparation overlap, early readiness, latest forecast error and response
callback-to-Runtime-ready latency. These are wall-clock observations; overlap is
not by itself causal latency savings. Inspect `tool_restore_ready`, first Tool
execution, full memory accounting and matched controls as well. Forecast protocol 2
uses completed responses for length estimation. The cost model does not learn
future Tool content or page working sets.

`snapshot_preparation_failed` records the operation/dispatch phase, session and
request when available, and the original error chain. It does not suppress the
policy failure. The maintained Shim gives the non-idempotent guest container RPC
60 seconds on task-snapshot restore only (pause/runtime snapshot annotations);
ordinary creation remains at 10 seconds. There is no additional sleep or RPC
retry. The enclosing `execution.cube_request_timeout_seconds` (default 130 seconds)
must allow this restore deadline. Updating this native fix requires Shim rebuild
and installation on an idle host, then qualification and a new run ID; it requires
no guest-image rebuild or retraining.

Changing these fields requires a new run ID and qualification, but no host apply,
guest-image rebuild or ClawTune retraining. Storage and simulator settings remain
independent. `prewarm_lead_seconds` is ignored while `timing` is enabled; promotion
and page preparation retain their separate settings.

The GPU-side adapter emits `response_forecast` for the current request, without
changing native scheduling, simulated clock, arrivals or generation timing:

| Field | Meaning |
| --- | --- |
| `remaining_s` | Seconds until estimated native complete-response readiness; null means unknown. |
| `valid_for_s` | Validity from observation time. CPU subtracts delivery age and also applies `gpu_signal_max_age_seconds`. |
| `phase` | `queued`, `prefill`, `decoding`, `blocked`, `finished`, or `unknown`. Only queued/decoding can carry an ETA. |
| `target` | `native_response_ready`: includes modeled client return delay; excludes HTTP and VM restoration latency. |
| `forecast_protocol`, `source`, `output_length_source` | `2`, `conditional_median_online_rate`, `completed_responses`. Earlier forecasts fail the service compatibility check. |
| `estimated_tokens_left`, `history_samples`, `estimated_queue_s` | Estimated remaining tokens, number of surviving history samples, and estimated wait through first token in seconds (zero during decoding). |
| `output_tokens`, `rate_s_per_token` | Observed progress and rolling seconds per token; absent/null when unavailable. |
| `unavailable_reason` | Why no ETA is available, e.g. preemption, KV waiting or stale observations. |

Each service starts empty and keeps its latest 4096 completed responses.
At progress `n`, take the upper median of historical lengths greater than `n`
and subtract `n`. Prefer samples with the same previous-response length bucket
(powers of two), then all follow-ups. Sessions without a retained previous
response use first-turn samples. Each group needs 16 survivors. The cluster-wide
fallback needs eight. Otherwise the ETA is unknown. Only successful completion
adds a length. The replay engine retains recorded lengths to stop generation.

Decode ETA multiplies remaining tokens by observed seconds per token and adds
the modeled return delay. The rate requires two progress observations and is
capped at the median of up to 128 recent engine observations in the configured
rate window. Queue ETA uses that engine median and adds the native prefill wait,
capped by the median of the last 32 observed queue-to-first-token delays within
30 seconds on the same engine (at least four). Both waits discount elapsed time.
These history limits are fixed estimator internals. Prefill admission clears that estimate. Full prefill progress prediction
is not implemented. KV-transfer waiting, preemption/recomputation, missing rate
and observation expiry produce null estimates. `think_start`/`think_end` are
not CPU scheduling inputs. First-token Tool metadata from trace replay is not
treated as an early prediction of future Tool work. GPU reclaim selects the
longest valid response ETA; next-use uses the same estimate and its expiry.
Signal loss or epoch changes fail the arm without silently selecting another policy.

Changing the bundle, simulator settings or GPU policy requires a new run ID and
matching qualification and a fresh service running adapter protocol 4. These settings alone require no VM image rebuild, host
apply or ClawTune retraining. A changed Runtime/Tool environment follows the
existing image and qualification rules. Keep original traces and prior runs.

`measurement.memory_sample_interval_seconds` defaults to 0.2 and
`execution.memory_log_interval_seconds` defaults to 10,
`stabilization_seconds` to 1, and `observe_predictions` to `false`.
`measurement.tool_host_scheduler_observation` defaults to `false`. When enabled,
Tool VM calls record host vCPU runtime, runqueue wait (nanoseconds), timeslices,
thread identities, observation-window seconds and read overhead in
`prediction_records[].host_vcpu_scheduler`. Read overhead includes both elapsed
and observer-thread CPU seconds; elapsed read time can include host scheduling
and Python lock waits. vCPU paths are cached by VM process PID/start-time identity,
and thread start times are checked at both boundaries. This reads `/proc` twice per call;
it applies equally to C0, C2, B and MPAM and does not control scheduling.
The host must expose readable per-thread `schedstat` accounting and vCPU thread
names beginning with `vcpu`; the official Kunpeng 145 kernel supports this with
`kernel.sched_schedstats=0`. Missing threads or reset counters are explicitly
unavailable, never measured zero. Qualify with real VMs and inspect these records
before using them. Concurrent calls share the VM observation window; sums are
not independent per-command wait. Counters settle at scheduling boundaries,
so they do not measure live pending-wait age. Enable it in every comparison arm;
use a new run ID and qualification, without host apply, image rebuild or retraining.
The sampler targets this start-to-start interval and skips missed ticks instead
of issuing catch-up bursts. Core memory readings remain on the sampler thread;
rich queue, filesystem, CPU and policy reporting runs in a bounded latest-only
worker so it cannot delay the next reading. Only one trend record per log
interval is persisted; peak accounting and admission decisions continue
at the sampler interval. C2 maintenance runs in its own
serial loop at the same interval; B uses its independent
`tool_call_cpu_poll_interval_seconds` (default 0.25 seconds). Resource records include observation times,
report coalescing and cached-demand age; see [result interpretation](results.md).
Changing the interval or host sampling implementation requires a new run ID,
without host apply, image rebuild or retraining.
Workload `validation.command` optionally checks the final task result.
For `host-live`, the KB manifest records `prediction_memory_policy`.
`observed_guest_after_seed_proxy_v1` uses the seed measurement until a pair has
an eligible, uncensored guest-memory observation, then queries
`guest_memtotal_minus_memavailable` for that pair. Admission metadata retains
the queried measurement and the host-growth estimate's proxy semantics. Use a
new run ID when updating this host policy; no image rebuild or retraining is needed.
The Runtime SSH shim exposes standard OpenClaw payload clauses to the collector
by using shell builtins for launcher environment setup. Update the host checkout
and start a new run to use this correction; existing guest templates remain valid.
The CLI supplies the host output root through `--output-root` or
`CLAWBOX_OUTPUT_ROOT` (default `results`). `measurement.output` is rejected.
Diagnostic logging does not disable
the Tool collector, required measurements, or final validation.

## Image build options

`experiment images` reads the applied profile. Explicit options override saved
`image_build` settings, followed by supported environment defaults.

| Option | Default / requirement |
| --- | --- |
| `--profile` | `~/.config/clawbox/host.json` |
| `--role runtime\|sandbox` | Both when omitted; repeat to select roles |
| `--registry` | Saved setting, otherwise `127.0.0.1:5000/clawbox` |
| `--go` | Saved setting, `CLAWBOX_GO`, or `go` on PATH |
| `--pip-index` | `https://pypi.org/simple` |
| `--direct-network`, `--proxy-network` | Explicit override of saved proxy handling |
| `--kernel-source`, `--kernel-build` | Required for first Tool build; matching guest source and generated headers |
| `--tool-prewarm enabled\|disabled` | Saved setting, otherwise `enabled`; attach Tool BPF before template readiness |
| `--tool-prewarm-timeout-seconds` | Saved setting, otherwise 120 seconds |

Runtime builds also need Node.js/npm. The selected seed comes from
`CLAWTUNE_KB_SEED` or ClawTune's default. The command saves successful image and
template identities to the profile. See [update requirements](installation.md#update-an-existing-host)
before rebuilding a role or adopting new KB state.

Runtime images include the recorded-inference context guards. In `replay` and
`serving_sim`, they disable both automatic compaction and the local prompt/tool
context estimates that would inject an unrecorded summary call. Live inference
retains OpenClaw's normal context handling. Updating these guards requires
`images --role runtime`, adopting its new template, a new run ID and qualification;
it does not require Tool images or predictor retraining.

`CLAWTUNE_ROOT` and `CLAWTUNE_SIDECAR_SRC` must select the updated ClawTune
source with ToolKB, TrieKB, and LatticeKB only. `CLAWTUNE_KB_SEED` defaults to
that source's `bootstrap-v2`; a custom seed must validate against its contracts.
EdgeKappa seed/state manifests are no longer accepted. Changing a seed requires
fresh session state and a new run ID; changing the Runtime predictor or seed
requires `--role runtime`, without rebuilding Tool templates.

For `host-live`, update host code and the selected host seed with fresh session
state and a new run ID; this does not require a VM image rebuild or host apply.
Learning preserves measured zeros and skips missing long-call targets. Only
successful valid workloads with known duration in (0, 500] ms can impute missing
CPU, RSS or extra-memory targets; missing duration, total memory and PMU are
never zero-filled. The source setting is `SHORT_ZERO_MAX_MS` in ClawTune's
`tool_resource/training_labels.py`; changing it requires regenerating the seed.
Simple downstream literal grep/rg, no-argument cat/tee, basic wc and bounded
head/tail permit approximate sole-producer memory attribution. Multiple producers,
cross-call overlap and sampling gaps remain excluded. LatticeKB stays first;
ToolKB RSS is the final proxy fallback after the existing memory levels. The host
mapping remains an identity estimate, not an empirical calibration.

For recorded Conda environment creation, `scripts/cache-recorded-conda-environments.py`
requires `--manifest FILE`, `--output-dir DIR`, and `--registry REPOSITORY`.
Optional `--workload FILE` writes replacements for subsequent template registration;
`--proxy URL` defaults to empty and affects build downloads only. See
[workload preparation](workloads.md#refresh-tool-collectors) for manifest fields,
ARM64 Docker prerequisites, validation, and registration before a new run.

### Creation kernel capture

`sudo python3 scripts/capture-creation-kernel.py` records host kernel stages and
new Cube log bytes alongside the supported experiment runner. See the
[creation diagnostic walkthrough](guide.md#diagnose-vm-creation-under-load).

| Option | Default | Meaning |
| --- | --- | --- |
| `--output` | required | New evidence directory; refuses existing directories |
| `--seconds` | 3600 | Positive maximum capture duration in seconds |
| `--trace-root` | `/sys/kernel/tracing` | Mounted tracefs with kprobe events; requires root |
| `--log-root` | `/data/log` | Parent of CubeAPI, CubeMaster, Cubelet, CubeShim and CubeVmm log directories |

`ready.json` records the trace clock anchor and initial log offsets;
`kernel-trace.txt` contains entry/return events; `thread-identities.jsonl`
records observed thread metadata. `coverage.json` and `finished.json` report
loss counters and cleanup. This diagnostic does not alter workload configuration
or images and requires no host apply. Each accompanying experiment uses a new
run ID. Syntax/help validation alone does not establish successful Linux capture.

### CubeAPI open-file limit

The standard large-concurrency preparation uses a minimum of 65536 for the
CubeAPI service itself; changing the experiment shell's `ulimit` does not
configure this service. See the [creation preparation requirements](guide.md#1-check-the-host).

`bash scripts/configure-cube-api-nofile.sh` previews the limit for the installed
`cube-sandbox-cube-api.service`. See the
[host setup steps](guide.md#set-cubeapis-open-file-limit).

| Option | Default | Meaning |
| --- | --- | --- |
| `--minimum N` | 65536 | Minimum open descriptors per process; positive integer no greater than `fs.nr_open` |
| `--apply` | off | Requires root; persist the limit, reload systemd, and raise the current process limit |
| `--help` | — | Show usage without changing the host |

Apply writes `/etc/systemd/system/cube-sandbox-cube-api.service.d/90-clawbox-nofile.conf`
and preserves higher configured or live limits. It uses `prlimit` from
`util-linux`, touches only CubeAPI, and does not start or restart services.
The setting survives reboot; images, trained models, and experiment YAML need
no changes. A failed experiment must retain its run ID; reruns use a new one.
