# Command and configuration reference

`environment.resources.guest_free_page_reporting` is a boolean, default `false`.
When enabled, each Runtime and Tool VM requests a zero-target virtio balloon,
including VMs restored from task-specific templates. The VMM hotplugs a missing
device using its PCI notification path. VM creation also scans guest PCI when
the device is absent (needed by ARM Device Tree templates), then verifies the
negotiated reporting feature. This work is included in creation timing as
`guest_free_page_reporting_s`; later snapshots retain the device.
Original templates, declared RAM and tool admission remain unchanged. The guest
reports pages already free to its allocator. Install the matching Cubelet, Shim
and managed snapshot library first. The guest kernel needs PCI hotplug,
`CONFIG_VIRTIO_BALLOON=y` and `CONFIG_PAGE_REPORTING=y`. Use a new run ID and
refresh template-sharing and real-VM qualification with reporting enabled;
qualification verifies the guest driver and negotiated reporting feature.
No template/image rebuild, host-budget apply or KB retraining is needed.
Requested device configuration alone does not prove physical release.
Template-sharing evidence identifies the backing RAM file by device/inode and
file size, then requires measured `Shared_Clean + Shared_Dirty > 0` in both VMs.
The remaining mapped size may shrink after free-page reporting; it is recorded
separately from backing-file size. Raw proofs retain failed-template mappings
and errors as well as successful observations.

For newly registered templates, `--guest-free-page-reporting` on
`scripts/register-machine-templates.sh` or `scripts/register-cube-template.py`
can include the device at cold boot. This flag defaults to off and requires the
exact immutable image in local Docker with read access. Registration preserves
its environment, including `CLAWTUNE_REVISION`, PATH and Runtime settings.
Changing only the default Tool template does not change task-specific templates.

Template cold boot uses the default Shim on PATH when Cubelet has no runtime
path override. Keep `/usr/local/bin/containerd-shim-cube-rs`, the service copy,
and the selected versioned component on the same tested build. Updating only
the versioned restore binary does not enable the new device in a template.
The lifecycle installer updates all three paths.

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
Explicit recorded-trace case `source_reference` paths are relative to workload.yaml.
The resolved run records absolute paths so changing directories keeps the same input.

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
| `preflight SPEC [--json] [--qualification FILE]` | Read-only launch checks, including the presence of the managed simulator's three native libraries in the current checkout. Exit 0 if ready, 2 for failed checks, 1 for configuration/read errors. An explicit invalid receipt fails. Without one, launch decides reuse or qualification. |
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

The default uses one managed block store and resumes on the current node.
The [cross-node study](guide.md#cross-node-resume-study) retains the same
worker and native incremental restore. Raw layers and managed packs can coexist in one lineage.

| Field | Default and requirements |
| --- | --- |
| `peer_storage` | Paper12 uses shared SSD and omits this field. For cross-node restore, Supply absolute `host_receipt`, `native_control_socket` and (for cost-aware placement) `restore_calibration` paths. Compilation resolves the storage and costs into the frozen experiment. Omit inline storage and set `cold_snapshot_root: null`. The receipt must be applied, match both NUMA nodes and cover the WARM budget. |
| `peer_storage.restore_calibration` | JSON or YAML containing `measured: true`, `host_receipt_sha256` (SHA-256 of the exact applied receipt bytes), a nonempty `provenance` identifying the measurement runs, and `costs` with the four numeric fields listed below. A new receipt requires matching calibration evidence. |
| `environment.resources.snapshot_scheduling_storage` | Inline alternative. The only supported topology is `peer-local-ssd` with transport `peer-network`. Copy the applied receipt's `storage` with matching node IDs, distinct roots, `local_capacity_mib_by_node` (at least 512 MiB each) and `transfer_endpoints` for both nodes. Add absolute `host_receipt` and `native_control_socket` paths. `transfer_timeout_seconds` defaults to 300. |
| `environment.resources` | Match `warm_snapshot_root` and `warm_memory_capacity_mib` to the peer WARM root and budget. Set `cold_snapshot_root: null`. Use `raw` for SSD-only increments, `tool_warm` for timed Tool placement or `predictive` for forecast-gated background packing. Each VM writes COLD increments under the current node's `cold/` directory. Shared payloads stay in tmpfs through migration. |
| `mechanisms.placement.resume_policy` | `home` keeps the current node. `load-aware` ranks feasible nodes by resource wait. `cost-aware` also counts missing data transfer, import and native restore. A move requires both VMs paused and a Runtime resume. Tool follows the committed destination. |
| `mechanisms.placement.migration_threshold_seconds` | 0.25 seconds. Cost-aware moves only when the predicted saving strictly exceeds this value. Missing home cost keeps the current node. |
| `snapshot_scheduling_storage.restore_costs` | Required for cost-aware. Record measured `effective_transfer_mib_per_second`, `import_seconds`, `native_restore_seconds`, `resource_wait_seconds` and their `provenance`. Inline costs also require `measured: true` and `host_receipt_sha256` inside `restore_costs`. Frozen inputs are checked against the applied receipt again on the host. |
| `costs.transfer_mib_per_second_by_direction` | Optional measured rates in MiB/s. Supply both `node0->node1` and `node1->node0` with positive values. When omitted, both directions use `effective_transfer_mib_per_second`. The network shaping limit alone does not establish throughput. |

For non-home resume use managed placement without fixed session CPU slots,
`idle_reclaim.policy: wait` or `gpu`, `scope: agent_and_tool` and
a supported Runtime checkpoint policy. Paper12 uses `amortized`. A Tool with
a resident Runtime resumes locally. Hold these settings constant in the home control. Policy changes need
a fresh qualification and run ID. They require no image rebuild or retraining.
Storage layout or link changes require checking and applying the host plan.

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
With compute nodes, omit the three aggregate LOCAL capacity and watermark
values to derive them from node sums. If supplied they must match. With
shared borrowing, set the pool budget to the sum of HIGH values.
Without `compute_nodes`, use `local_numa_node` and the aggregate LOCAL fields.
For NUMA-bound admission and LOW/HIGH decisions, effective usage is the larger
of charged LOCAL VM memory and `capacity - MemFree - estimated cache` on
the selected node. The estimate in bytes is
`max(0, min(Inactive(file), FilePages - Shmem) - Dirty - Writeback)`.
Missing cache counters give zero credit. Missing MemTotal or MemFree fails
the run. Cache reclamation can take time. The emergency floor still uses
raw free pages. VM charges, pending growth and global limits stay in effect.
Watermark events report `admission_used_bytes` and raw `local_free_bytes`.
At HIGH, reclamation continues until LOW. A waiting request includes its
operation allowance in the pressure check. With no runnable request the
model-wait callback checks observed HIGH and free-memory floors directly.
Admission and pressure feedback count the full global request even when
shared placement reduces its LOCAL increment to zero. The feedback deficit
reports only the LOCAL shortfall. Check `sandbox_paused.reason` for
`memory_admission`, `model_wait`, `predicted_local_high_guard` or the
watermark controller's trigger. One decision may pause two VMs.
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
recorded workload attribute in `[0,1]`. Placement uses online response forecasts and ignores this attribute.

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
| `runtime` | `memory_protection: false`; `proactive_memory_reclaim: false`; `runtime_poll_interval_seconds: 0.5`; nested `pressure_control` below |
| `placement` | `policy: round_robin` (`os_default`, `round_robin`, `explicit`, `load_aware`); `placement_cpu_overcommit: 1024.0`; `session_compute_nodes: []`; Tool-call CPU fields below |
| `idle_reclaim` | `policy: off` (`off`, `wait`, `gpu`); `scope: tool` (`tool`, `agent_and_tool`); `checkpoint_restore_headroom_mib: 1024`; `gpu_reclaim_min_remaining_seconds: 1.0`; `gpu_signal_max_age_seconds: 5.0`. GPU policy requires `serving_sim`; scope is independent; see the inference options below. |
| `shared_memory` | `borrow: off` (`off`, `hard`, `pressure`); `borrow_cooldown_seconds: 5`; `return_cooldown_seconds: 5`; `shared_memory_resident_headroom_mib: null` |
| `checkpoint` | `mechanism: incremental-cow`; `storage: tiered`; `residency: next-use`; transfer limits below |
| `restore` | `prewarm: off` (`off`, `eta`), `prewarm_lead_seconds: 2.0` (positive seconds, restore budget including margin). Requires snapshot reclaim and serving_sim; independent of victim selection and scope. The managed store controls per-version residency. |
| `deployment` | `mode: managed` (`managed`, `os-default`); `resident_capacity_accounting: false`; `lifecycle_reservation_scale: 1.0` |
| `coordination` | `action_selection: context-first` |

With a fixed measurement window and `mechanisms.runtime.proactive_memory_reclaim`
enabled, the worker requires an idle `/sys/fs/cgroup/cube_sandbox/sandbox`
when using that VM pool. Before starting the workload clock it requests one
local `memory.reclaim` bounded by estimated inactive, unmapped clean file bytes
and pool capacity. Inspect `pre_window_cache_reclaim` for requested, before
and after bytes, status and elapsed seconds. Partial reclaim is possible.
Admission uses actual charges. Wait for any active pool to drain before retrying.
During the run, NUMA coordinators sharing the pool issue at most one
`memory.reclaim` at a time. A `local_cache_reclaim_coalesced` event records
an overlapping request without crediting any bytes. If pressure persists,
the coordinator retries after its usual two-second interval.
Use a new run ID and qualification. No host apply, image rebuild or retraining
is needed on a configured host with writable cgroup v2 reclaim.
Validated sessions with successful cleanup across the cutoff retain their
original completion time. Inspect `measurement_cleanup_settled` for those IDs.

Predicted reservations are `ceil(predicted_MiB * prediction_reservation_scale)`,
with minimum zero. `static_tool_memory_mib` sets fixed admission;
`non_command_tool_memory_mib` sets filesystem/maintenance admission and falls
back to the static budget. These explicit fixed budgets are not scaled by the
prediction multiplier. A positive bypass threshold skips ledger accounting for
reservations at or below it. Zero disables bypass. Fixed command admission
requires a static budget greater than this threshold. A separate non-command
budget at or below the threshold intentionally uses the fast path. Restoring
the VM and measuring its resident memory still apply.

With ordinary Tool admission, crossing HIGH alone never raises the limit.
When no incremental reservation remains, one Tool may use LOCAL capacity to
make progress. A demand restore behind a Tool blocked on its LOCAL budget
can be checked independently against capacity if demand headroom is enabled.
Only committed reservations count in that check. Earlier demand restores
retain precedence. The waiting Tool keeps its ticket.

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

Paper12 uses `python -m scripts.prepare_full1280_ablation` with required
`--baseline`, `--workload`, `--variant` (A/B/C resident or D/E/F predictive
swap, ordered by native, ThunderAgent, then ThunderAgent with CPU feedback)
and a fresh `--output` directory. `--seconds` accepts 900 (default) or 3600.
Each arm needs its own run ID and qualification. Switching arms needs no
host apply, image rebuild or retraining. The optional audit flag
`python -m clawbox.experiments.full1280_audit EVENTS --out NEW.json --require-swap-p50`
writes the report and exits nonzero if `swap.latency_gate.passed` is false.
Use it on D/E/F. Both all complete and same-generation paired checkpoint
and restore service p50s must each be below 1 second. Queueing is reported
separately. A/B/C use the default report-only mode.

`python -m scripts.report_full1280_trace_slo REPORT [REPORT ...] --bundle DIR --out NEW.json`
reads completed `full1280_audit` reports and their event paths. All arguments
are required. Use the trusted workload directory with `gpu-provenance.json`
and access to the original traces. Each planned arrival has three times
its original `summary.elapsed_s` in seconds to receive a final answer.
`goodput_per_min` counts all answers in time, including those with later
deadlines. `due_fraction` covers only deadlines within the window and is
null if none are due. This offline report requires no new experiment,
host apply, image build, training or change to the workload.

`mechanisms.admission.restore_growth_margin_mib` defaults to `null`, which
reserves configured VM memory for restore. A positive integer in MiB requires
managed lazy snapshot restore, idle reclaim and verified VM leaves under
`environment.resources.local_memory_cgroup`. Each VM samples its own
`memory.current` before checkpoint, including file charges and shared NUMA
residency. For both demand and ETA restores, reserve the smaller of configured
memory and that charge rounded up to MiB plus this margin. A zero sample
retains the configured reservation. Read failures propagate. This estimate
covers the restore operation only. It does not cap later working-set growth.
With ETA prewarm, `prewarm_forecast: pressure`, a positive restore growth
margin and startup headroom, new-session ranking and final admission both
allow for unfunded returns. A resident VM waiting for the model contributes
nothing unless it has just restored. For a swapped VM, use its saved charge
bounded by its capacity and the ready-charge quantile for the same role and
capacity plus the margin. Without ready samples use the saved charge. With
neither source use the margin. Count each VM once. Sum the measured checkpoint,
restore, readiness and admission queue quantiles across missing VMs, using
initial estimates until samples arrive. Reserve the full amount for returns
within this cycle or without a fresh forecast. For later returns the weight
drops linearly to zero at two cycles. Restore reservations
already cover their role. After restore, subtract the measured charge, decay
the residual over initial restore time plus the safety margin, and deduct
outstanding Tool commitments. The per-domain ceiling is
`prewarm_memory_budget_mib`. Creation reuses the estimate for at most
`poll_interval_seconds` between relevant state changes. The
actual preparation budget remains shared across domains. Tool requests,
restores and emergency floors keep their normal checks.

In `sandbox_restored`,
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
For idle/model-wait pressure it tries one safe checkpoint before borrowing.
An exception applies to a new session at the head of the queue under joint
scheduling with GPU cost-aware eviction, measured timing and at least six
snapshot transfer slots. The controller prices its actual LOCAL shortfall
(including the emergency floor and the distance to LOW while HIGH is latched)
or, once LOCAL fits, the global shortfall. It prefers the largest product of
useful bytes and expected release seconds per second of Tool checkpoint,
restore and readiness. The forecast must cover both configured roles,
including restore queues, readiness, the safety margin and minimum release.
Only overlapping release intervals contribute to the same batch.

If no single sampled Tool covers the remaining LOCAL shortfall, the controller
can rank by useful LOCAL bytes per checkpoint worker second weighted by the
expected duration of relief (`local_bytes_per_worker_second`). Divide the
remaining gap by the fastest estimated local release rate among candidates
to obtain `gap_worker_seconds`. Weight each rate by its predicted release
duration divided by that duration plus the larger of the worker time and
the Tool round trip plus expected Runtime save time. This ranks candidates
without changing eligibility, reservations or memory limits.
It learns the incremental Runtime release and service time by capacity and
first versus subsequent saves over `sample_window` local creation decisions.
Keeping an eligible Runtime contributes zero. Missing measurements are omitted.
For home restore with `amortized` and `runtime_respect_prewarm`, the worker
can save Runtime alone on its first save. If the historical estimate exceeds
the selected Tool's local bytes, the worker samples the idle, unshared
Runtime's current home-node anonymous bytes. Capped at the remaining gap,
these must exceed Tool bytes both in total and per second of estimated
checkpoint and round trip (checkpoint, restore and readiness). Otherwise
Tool goes first. The full pair timing check still applies. Only the measured
primary role counts against outstanding work. Actual admission always
remeasures usage. Under joint scheduling, if
all primary saves in a new batch are active and still insufficient,
the controller may migrate one other idle VM into unused shared capacity.
This requires the same creation ticket, LOCAL budget pressure only, no waiting
progress requests and a successful pool reservation. Look for the reason
`creation_gap_during_checkpoint`. No additional worker or budget is required.

Under joint scheduling, a low-watermark return from shared memory also
checks the space needed for the first local creation or, between placement
attempts, one compatible waiting request. Its VM size, startup and return
allowances, operation headroom and existing claims must fit after migration.
Only the optional return is deferred. The ordinary creation checks and
the order of new requests are unchanged. This applies to resident and
snapshot groups. A residual page can retain a shared reservation after
migration. See `shared_memory_returned.reservation_released`.

For native VM placement the worker uses one read-only helper process to
read each current member's thread name and CPU mask during verification.
The worker checks the cgroup, enforces and verifies vCPU affinity and
records placement for every creation and restore. Reads are never cached
across VMs or generations. These changes require requalification and a new
run ID with no host apply or template rebuild.

In the two-domain Paper12 profile, at most two such jobs per domain share the
existing eight snapshot transfer slots. Unless the large-gap rule selects
Runtime alone, each job saves Tool before deciding whether to save Runtime.
A domain issues at most one job at a time if its last
`sample_window` observations for either service have a median of at least
0.95 s or the median restore admission wait reaches 1 s. Each series uses
the available samples until full. In-flight operations finish normally.
Workers recheck the creation ticket, pressure and forecast before claiming
a VM. An intervening progress request takes priority. Actual usage is checked
again on release without waiting for the entire batch.

For confirmed LOCAL-only demand restore pressure, the controller can select a
batch up to `snapshot_transfer_concurrency` (defaults to the pool transfer limit).
GPU-aware selection keeps forecast eligibility and ranks measured Tools by
estimated bytes released per Tool checkpoint second. LOCAL uses home-node
anonymous bytes. Global pressure uses the Tool cgroup's `memory.current`
and disables borrowing for that decision. If local reclaim fails and a live
loan lacks capacity, an eligible borrower can be selected by its WARM loan
reservation, with shared anonymous bytes breaking ties. Forecast slack
breaks remaining ties. Sub-MiB estimates are skipped. Each planning pass
rotates through at most `max(8, batch limit)` eligible Tool samples.

For a LOCAL restore batch the numerator is capped at the remaining shortfall.
In-flight estimates prevent duplicate selection within a LOCAL node or
across nodes for shared limits. They never fund admission. Extra checkpoints
run on dedicated workers under the existing transfer gates. The controller
rechecks the waiting ticket and each victim before use. The requester and
active Tools remain ineligible. Requalify with a new run ID.
No host apply, image rebuild or retraining is needed.

Resident-capacity accounting requires managed deployment, Tool admission off,
and no shared-memory borrowing or proactive reclaim. Its scale must be greater
than zero and at most one. Resident-capacity accounting holds fixed VM charges
until cleanup; ordinary managed admission tracks measured consumption and
outstanding growth claims.

### Pressure control

With `mechanisms.runtime.memory_protection: true`, the controller checks
memory PSI and reclaim activity on active Tool VMs. It applies a bounded
`memory.low` protection budget. `runtime_poll_interval_seconds` sets the delay
between polls. With protection off there is no poller or per-command release
history. Proactive cache reclaim and LS/BE scheduling remain independent.
Requalify and use a new run ID after changing these settings. No rebuild or
retraining is required on a host with verified cgroup routing and memory PSI.

The following fields belong to `mechanisms.runtime.pressure_control`.

| Field | Default | Unit / meaning |
| --- | --- | --- |
| `psi_ratio` | 0.10 | Pressure threshold, fraction in `(0,1]` |
| `exit_hysteresis_seconds` | 1 | Seconds before leaving pressure mode |
| `cooldown_seconds` | 10 | Seconds between eligible actions |
| `action_window_seconds` | 2 | Seconds per action window |
| `protection_budget_mib` | 256 | MiB of memory-protection budget |

### Retired template RAM cache

`experiment base-cache status [--verify-bytes]` checks the old registry.
`experiment base-cache cleanup [--config PLAN] [--apply]` previews removal
by default. Provide the original plan for interrupted preparations. Apply
requires an idle host and root privileges. New caches cannot be created.

### Initial session placement

With `policy: load_aware`, the scheduler prefers feasible nodes, then the
lowest combined CPU and memory pressure score, then the node ID. Admission
checks actual available memory. Inspect `session_placement` events for the
selected compute domain, score and candidates. Providing a template sharing
proof requires physical verification and does not alter the ranking.

### Tool-call CPU placement

Fields are under `mechanisms.placement` in the baseline. Select C0, C2, B or MPAM
using the same baseline and workload.

The [four selected Kunpeng presets](../configs/experiments/full1280/paper12/README.md)
share `baseline.yaml` and `workload.yaml`. With this pair, pass
`--llc-policy c0|c2|b|mpam` to select a single policy before freezing.
Omitting the option uses the baseline unchanged (C0 here). The option
requires a C0 baseline with `llc_presets` and cannot modify a frozen run.
Each entry under `llc_presets` supplies its arm `name` and
`tool_call_cpu_include_smt`. Only `mpam` requires and accepts
`mpam_class_policy`. All other placement settings come from
`mechanisms.placement`. C2/B preserve original
Tool-call CPU parameters. C0 is the default in the schema and maintained
Full1280 input. MPAM selects clawtune-predictive-v1. Its throughput benefit
is unproven. Host SMT stays on for all four. `tool_call_cpu_include_smt` only
changes C2/B's CPU masks. All four presets use load-aware placement.
Changing parameters creates a custom policy. Removed variants and their
configuration fields require the original experiment revision for reproduction.
See the [deprecation record](../archive/experiments/llc/DEPRECATED.md).

| Field | Default | Meaning |
| --- | --- | --- |
| `tool_call_cpu_policy` | `c0` (schema and Kunpeng Full1280) | `c0` keeps the assigned CPU pool. `c2` narrows it after elapsed time. `b` uses duration predictions. The retained `mpam` preset selects clawtune-predictive-v1 and keeps the CPU pool. |
| `mpam_class_policy` | null | Required for `mpam` and invalid with other policies. Requires `conditions.prediction_source: host-live` and a prediction artifact. |
| `mpam_class_policy.layout` | required | Only `predictive_shared` is supported. |
| `mpam_class_policy.duration_source` | `tool` | Existing pre-call duration p50, in ms with `retained_workload_elapsed` target. `lattice` prefers LatticeKB with ToolKB unavailable-target fallback. No extra query. Unknown duration uses full LLC; malformed available targets fail. |
| `mpam_class_policy.predictive` | required | Use `{}` for the defaults below. The preset selects `duration_source: lattice` with ToolKB fallback. Changes require qualification and a new run ID. An MPAM-enabled host needs no reapply, retraining or template rebuild. |
| `predictive.ways` | 16 | Low L3 ways shared by restricted VMs, strictly below hardware width. Full-width masks overlap this range. |
| `predictive.min_samples` | 2 | Minimum ToolKB observations per PMU target. Require the same repository-local exact or depth 3/4 prefix context for all three targets. Missing, inconsistent or broad estimates keep full width. |
| `predictive.min_active_vms` / `max_restricted_vms` | 4 / 1 | Minimum active Tool VMs and maximum restricted Tool VMs per LLC. Candidates and peers each need a single active call. No queue for a slot. |
| `predictive.confirm_seconds` / `min_overlap_seconds` | 1 / 5 | Seconds. At the first placement poll after confirmation age, the peer must also have reached that age. Both remaining P50 durations must cover the overlap. One attempt per candidate. Restore on completion or before another call in that VM. Revoke on polling if the original peer, concurrency or duration support expires. No re-entry. |
| `predictive.min_misses_per_cpu_second` | 4000000 | Minimum predicted P50 LLC read misses per CPU second for the restricted VM. The peer must have more predicted hits per CPU second, estimated as P50 read accesses minus P50 read misses per CPU second. |
| `predictive.min_miss_ratio_gap` | 0.10 | Minimum difference between candidate P50 and peer P90 LLC read miss fractions, in (0,1). Pick the eligible peer with longest predicted remaining duration. This is a reuse heuristic. |
| `mpam_occupancy_interval_seconds` | 0 | Minimum seconds between active MPAM occupancy samples. Zero samples every placement poll. Positive values require MPAM. Allocation and B decisions keep their own timing. |
| `session_cpu_slots` | `[]` | List of `{node_id, cpus}` slots; `cpus` is a Linux logical CPU list. Each slot serves one complete Runtime/Tool pair at a time. Both VMs' vCPU threads stay in that mask; reuse occurs after session cleanup. Requires managed resident C0 `round_robin` placement, compute nodes and a managed cgroup. Masks must be within their node and must not share physical cores, including SMT siblings. Effective concurrency is also capped by slot count. CPU-cluster masks may still share outer L3 cache. Requires a new run ID and qualification; host apply only if the allowed node/CPU pools change, no image rebuild or retraining. |
| `tool_call_cpu_min_duration_seconds` | 1 | Seconds; for B, a valid pre-call ClawTune Tool duration p50 must be strictly greater than this value to request binding. B has no elapsed-time delay or duration-based retry. C2 instead waits at least this elapsed time before binding. |
| `tool_call_cpu_duration_source` | `tool` | B only. `tool`: use ToolKB only. `lattice`: prefer LatticeKB, falling back to ToolKB only if its duration target is missing/unavailable. Missing predictions skip binding. No units. Change `mechanisms.placement.tool_call_cpu_duration_source` in YAML; requires a new run ID and qualification, no host apply, image rebuild or retraining. Inactive for C0/C2. |
| `tool_call_cpu_max_utilization` | null | B only. Optional fraction in `(0,1]`; when set, a cluster must have measured busy CPU utilization strictly below this limit. YAML `null` disables this utilization veto; fresh load measurements, binding-slot limits and PSI expansion still apply. Includes all tasks running on the cluster. Existing explicit limits remain in effect. |
| `tool_call_cpu_poll_interval_seconds` | 0.25 | C2/B sampling and predictive MPAM confirmation and revocation. Seconds between shared CPU-load and bound-VM PSI samples, independent of memory sampling. Admission uses the latest sample only when at most twice this interval old. |
| `tool_call_cpu_group_max_active` | 2 | Maximum slots per group: B counts currently narrowed VMs; C2 retains the slot after expansion until the last active call completes. No exclusive core ownership or execution-concurrency limit |
| `tool_call_cpu_pressure_ratio` | 0.10 | CPU PSI threshold for expansion |
| `tool_call_cpu_pressure_samples` | 2 | Minimum consecutive high-pressure samples; B also requires the duration condition, C2 does not. |
| `tool_call_cpu_pressure_duration_seconds` | 2.0 | B only. Positive seconds of consecutive measured intervals at or above the PSI threshold before expansion. A low-pressure interval or counter reset clears the accumulated duration. Independent of polling frequency; not a minimum binding lifetime. |
| `tool_call_cpu_include_smt` | `true` | Include all allowed SMT siblings in the selected cluster; `false` selects one permitted logical CPU per physical core. This is an affinity mask, not exclusive core ownership. |
| `tool_call_cpu_group_order` | `preferred` | B only. After minimizing currently bound VM count, `preferred` ranks the previously used cluster before utilization; `utilization` ranks measured busy CPU fraction before previous-cluster preference. Stable CPU-mask ordering breaks ties. Only changes initial binding; no live migration. |
| `tool_call_cpu_observe_wait` | `false` | B only. Record host vCPU schedstat runtime and runqueue-wait deltas only during binding, at the existing poll interval and binding boundaries. Diagnostic only; missing/reset counters have no measured delta. `wait_demand_ratio` is wait / (run + wait), not wall-time PSI; idle intervals report null. Kernel counters can settle at scheduling boundaries, so this is not instantaneous pending-wait age. No host apply, image rebuild or retraining; use a new run ID. |

MPAM requires managed placement, a VM cgroup, one L3 per compute pool and
mounted resctrl with an unrestricted root L3 mask. The predictive preset uses two
control groups, full and limited, with per-LLC decisions. Runtime and ordinary
Tool vCPUs retain full access. Restricted VMs share the selected low ways with
full-width VMs. Existing cache lines may persist. Memory bandwidth and root
masks remain unchanged. Requalify with a new run ID after changes. See the
[guide](guide.md) for boot and mount requirements.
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
| `mechanisms.placement.cpu_qos_group_idle` | `false` | With `idle` or `idle_core`, also set each BE VM's cgroup `cpu.idle=1` and verify LS groups use `cpu.idle=0`. This lowers the whole VM group, including its helper threads, relative to sibling LS groups. Policy readback uses `cpu.idle`; `cpu.weight` is recorded as a kernel-dependent diagnostic. Requires explicit LS/BE labels, writable cgroup v2 `cpu.idle`, and host privileges. Use a new run ID and qualification; no image rebuild or retraining. Original group settings are restored during cleanup. |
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

The [storage probe](installation.md) uses incremental CoW and verifies the
native RAM lineage on every pause. Omit the retired `--snapshot-mechanism`
option. `--rounds` defaults to 2 and must be at least 2. The last round
spills to SSD. Use a new JSON path for `--output`. The probe fails if the
file already exists or the owned sandbox cannot be removed. Run the normal
experiment qualification separately to verify
the managed snapshot store and VM placement.

`mechanisms.checkpoint` supports one policy: `mechanism: incremental-cow`,
`storage: tiered`, `residency: next-use`.
placement belongs to the managed store. Native checkpoint paths are SSD staging
metadata and do not describe all ancestor placements. Object events report the
actual raw/compressed DRAM or SSD representation. Remove old whole-layer codecs
and omit `execution.snapshot_page_management` even if its value is `null`.
Use `environment.resources.managed_snapshot` for access sampling and
`hot_prefetch_mib` for the per-restore budget.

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
| `encoded_placement` | `next-use` | With `predictive`, use the estimated restore dispatch time to place and move encoded objects. Set `ssd` only with `predictive` to keep all automatically encoded objects on disk. Explicit tier checks during qualification still exercise each tier. Requalify with a new run ID. No new image, host apply or retraining. |
| `tool_warm_seconds` | 30 seconds | Positive maximum estimated wait until restore dispatch for `tool_warm`. Uses earliest fresh response minus pair preparation lead, including queue time. Missing or expired forecasts use SSD by default. |
| `raw_restore_io` | `direct` | `buffered` requires `private_storage: raw` and a separate library built with `bash scripts/build-snapshot-store.sh OUTPUT_DIR buffered`. Only raw private restore reads use Linux page cache. Direct is the default build. |
| `access_max_windows` | 1 | Maximum background Tool observation tasks across the run, integer 1-64. At capacity, execute without sampling, record `snapshot_tool_access_skipped`, and retry sampling at the next window. Bounds physical tracking work and contention; coverage is partial. Requires qualification and a new run ID; no image rebuild or retraining. |
| `access_window_seconds` | 0.1 | Maximum observation duration after arming, in seconds, > 0 and <= 10. Release the slot at Tool completion or this deadline. Long calls are sampled for a bounded interval; late arming is discarded. Requires qualification and a new run ID, no host apply, image rebuild or retraining. |
| `metrics_interval_seconds` | 5 | Positive interval in seconds between backing-residency observations. Reports allocated and cached bytes and active-reader retention; larger values reduce monitoring work. Requires a new run ID; no host apply, image rebuild or retraining. |
| `placement_interval_seconds` | 1 | Positive interval in seconds between background placement checks, coalescing forecast updates and expiring stale forecasts. Promotion respects HIGH to avoid repeated promotion/eviction. Requires qualification and a new run ID; no host apply, image rebuild or retraining. |
| `access_sample_pages` | 4096 | Maximum guest addresses tracked per Tool sample, positive integer. Batched pagemap reads may cover intervening addresses. Only the stable midpoint sample enters physical tracking. |
| `restore_fault_history` | `false` | Requires a rebuilt direct library with packed trace support and a new run ID with qualification. Record up to 1023 demand fault offsets per private layer through cgroup verification. With role-based prefetch, a block observed in at least two of the last eight nonempty restores for that role and template competes with Tool history. Inspect up to four recurring candidates per budgeted block and verify the latest demand address against the current mapping. Packed reads count aligned payloads. Decode times are included in service time. |
| `access_sample_every` | 8 | With `restore_fault_history: true`, only the first valid Tool window after each restore is sampled, regardless of N. Otherwise sample the first eligible window of each Tool category after creation or restore and then every N eligible windows. Restore selection uses per-VM category history, then the last 32 same-template/category samples, then the last 3 valid per-VM samples. |
| `hot_prefetch_mib` | 64 | Per-restore MiB cap on both private data block reads and materialized pages. Each selected block costs 64 KiB or its shorter tail length, even for one hot page. Excludes metadata and demand reads. Rank by total history weight per block and populate only current private mappings. Zero skips Tool page sampling and hints while preserving requested fault observations. Resident VMs skip sampling. Requalify with a new run ID, no image rebuild or retraining. |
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
uses one background worker. The next-use forecast must cover estimated service
plus any remaining work on the encoder. At most one other owner can wait.
The worker rechecks the waiting owner's forecast before reading any layers.
A stale, missing or shortened window cancels that job with reason
`forecast_at_dispatch`. Work is the allocated bytes
of owned layers with a 16 MiB minimum for setup. The estimate uses p90 seconds
per byte from the last 32 completed jobs, capped in speed at 64 MiB/s until
four samples and at the SSD restore rate throughout. New encoded objects start
on SSD. With next-use placement, the store also checks the recent p75 copy cost
and caps potential read savings at the median sampled private restore bytes
when each history has at least four samples. Unknown, stale, near-use and busy cases record
`snapshot_lineage_encode_skipped` and retain the durable raw SSD increment.
Restore or release cancels queued or active background work.
The request wakes the encoder even during a foreground checkpoint and discards
unpublished output at a 64 KiB boundary. An outstanding I/O or final publication
can still delay restore. Completed layers and referenced parents stay valid.
Only completed jobs update the service estimate. A peer export still waits for
active packing to finish. The native library must support interruptible packing.
During foreground checkpoints the encoder waits up to 64 ms before its first
read batch, then up to 8 ms per active checkpoint per batch (32 ms maximum).
Copies of packed data wait up to 125 µs per checkpoint (500 µs maximum). Each
batch covers up to 1 MiB of input reads. Sparse holes cost no read allowance.
The last checkpoint to finish wakes waiting workers early. These internal
delays require a rebuilt native library with glibc 2.30 or newer for the
monotonic condition wait. They do not change tool admission or concurrency.
The native codec controller still allows four independent foreground or placement
operations. The source layer is tagged and its redundant raw blocks released only
after the managed object is complete.

Shared snapshots, external occupancy, codec workspace (up to 16 MiB per operation
and 64 MiB for the fixed four-operation controller limit, together capped at one
quarter of capacity), pending allocations and borrowing use one budget. Local
compressed capacity is reserved per compute node. Running readers pin snapshot
sources; pressure reclaims only unpinned idle storage, ordered by return forecast
and transfer/restore feasibility. Unknown and distant returns favor SSD. An SSD
object becomes eligible for promotion when its remaining time falls within the
larger of the copy-plus-restore estimate and one placement tick plus copy time.
The deadline must still allow the copy. Estimated SSD read time must exceed
copy time. These estimates use configured rates. A reader arriving during
copy can pin the original. A conflicting lease or an expired forecast discards
the unpublished copy. The watermarks include competing shared-pool use.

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
| `template_base_sharing_artifact` | Optional proof path relative to the baseline or absolute on the host. Default `null`. A supplied path requires verification. |

`validate --inputs` and preflight check the exact Tool template set, target
node and raw proof hashes. A null path skips this check. Use
`prove-template-sharing` to generate a proof. A changed task cohort may need a new proof even when each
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
| `kb_observation_mode` | `sync` | Host-live observation delivery: the default waits for durable commit, matching the selected collector baseline. The maintained [Full1280 baseline](../configs/experiments/full1280/paper12/baseline.yaml) explicitly selects `sync` and uses 12 engines. Optional `async` returns a `queued` acknowledgement after the bounded host queue owns the payload. Queued is not an applied generation or crash-durable receipt. Same-pair KB operations remain ordered; session finalization and shutdown drain updates and fail on errors. An interrupted owner is detected by uncommitted claims. Async requires a ToolBridge with `kb_async_ack: true`; rebuild older Tool templates when enabling it. Switching mode requires qualification and a new run ID, without host apply or retraining. |
| `clawtune_signals.endpoint` | `null` | HTTP(S) receiver URL reachable from Runtime VMs; unset disables external publication. URLs cannot contain credentials or fragments. The destination is added to Runtime outbound rules. Requires the updated Runtime plugin/sidecar. |
| `clawtune_signals.admission_eta` | `true` | Correct host-live shell Session ETA with observed admission waiting and guest execution boundaries. Runtime polling runs only when `endpoint` is configured or `runtime_session_signals` is enabled; otherwise no consumer receives the estimate, so the Runtime uses upstream execution-only Session ETA without polling the host. Host Tool accounting and command predictions remain enabled. Requires the updated Runtime adapter and a Tool bridge supporting progress events (qualification checks support; rebuild older Tool images). Online conditional median from up to 512 recent executions, at least 3 comparable completed waits; ongoing waits are censored. Active polling runs every 1 s; evidence expires after 2 s. Cold/unsupported/stale cases return null. New run ID; this polling gate needs no host apply, image rebuild or KB retraining. `false` disables host correction even with a destination. |
| `clawtune_signals.token_env` | `null` | Name of the worker environment variable containing the receiver bearer token. Missing configured tokens fail the run with a remedy. The frozen spec stores only the variable name. |
| `clawtune_signals.tool_events` | `true` | Publish tool/model signals as well as Session snapshots. `false` publishes Session snapshots only; internal measurement and learning remain active. |
| `clawtune_signals.queue_size` | 1024 | Positive maximum pending tool/model messages per sidecar. Session delivery separately retains the latest snapshot per session. |
| `clawtune_signals.timeout_seconds` | 1.0 | Positive finite timeout per delivery attempt, seconds. Session attempts use the smaller of this value and 0.2 seconds. |
| `clawtune_signals.gpu_scheduler_bridge` | `false` | Route supported Tool-VM command-native progress into the managed GPU scheduler; Runtime Session forecasts are separately controlled by `runtime_session_signals`. Requires host-live prediction, `serving_sim`, `joint-kv` or `cpu-kv` collaboration, and ToolBridge capability `tool_progress_signals`; mutually exclusive with `endpoint`. Only commands with a ClawTune progress adapter are wrapped. The trusted supervisor is transparent to exact clause mapping: whole-call totals retain its cost, while the clause mapper selects the unique payload subtree and fails closed if that boundary is missing or ambiguous. Rebuild the selected Tool templates with current source, qualify them, and use a new run ID. |
| `clawtune_signals.gpu_response_forecasts` | `true` | Allow serving_sim response forecasts to drive configured CPU-side reclaim, Runtime checkpoint, snapshot next-use placement and ETA prewarm. Set `false` only with non-GPU reclaim, non-amortized checkpointing, LRU victim order and reactive restore; managed snapshots then use the unknown-next-use fallback. This is independent of the CPU-to-GPU `gpu_scheduler_bridge`. A change requires a new run ID and qualification, but no host apply, image rebuild or retraining. |
| `clawtune_signals.gpu_scheduler_information` | `all` | `completion` sends actual Tool completion and Runtime readiness, with terminal notices. `duration` additionally sends initial Tool duration and Runtime restore ETA. `all` also sends live Tool progress and finishing estimates. The two restricted choices require `gpu_scheduler_bridge: true`. Collection, CPU prediction, Return Cache configuration and budgets remain separately configured. Filtered events are counted as `gpu_scheduler_information_filtered`. Tool-start and turn identities retain the existing protocol, without a new GPU scheduling action. A change requires qualification and a new run ID, with no image rebuild, host apply or retraining. |
| `clawtune_signals.runtime_session_signals` | `false` | Also connect each Runtime sidecar's coalesced Session state/forecast stream to the GPU bridge. Requires `gpu_scheduler_bridge`. Leave disabled at large concurrency to retain prediction, exact Tool boundaries and supported Tool progress without one Session HTTP stream per Runtime VM. A change needs a new run ID; no host apply, image rebuild or retraining. |
| `clawtune_signals.finishing_lead_seconds` | 5.0 seconds | Positive remaining-time threshold for the one-shot pre-completion `tool.finishing` scheduler signal. It is never synthesized at process exit. |
| `clawtune_signals.progress_min_interval_seconds` | 1.0 seconds | Maximum spacing between forwarded live progress revisions while a supported Tool keeps producing fresh evidence. |
| `clawtune_signals.progress_min_delta_seconds` | 0.5 seconds | Minimum change in predicted absolute completion time that forwards a progress revision before the interval elapses. |
| `clawtune_signals.conditional_exec_eta` | `true` | Active with the GPU bridge, all scheduler information, CPU-KV and native reservation lending. At 10 seconds, revise an unresolved agent exec with no adapter and public-only ToolKB P50 at most 10 seconds. Requires at least three longer public samples. Use their mean residual time. |
| `clawtune_signals.p90_exec_eta` | `true` | Active with the GPU bridge, all scheduler information, CPU-KV and native pause ranking. For an unresolved agent exec with no adapter and P50 over 10 seconds, use the same model's P90 minus elapsed time at P50. Both exec options require a remaining estimate above the pause horizon. See `extend_exec_eta` for validity. Changing either needs qualification and a new run ID. No host apply, image rebuild or retraining is needed. |
| `clawtune_signals.pytest_eta_smoothing` | Same as `gpu_scheduler_bridge` | Enabled by default with the GPU bridge. Set `false` to disable. For pytest percentage and completed-test estimates in seconds, use the geometric mean of the latest estimate and the previous forwarded estimate for this execution. The first sample, exact values, other tools, historical predictions, and raw forwarding thresholds stay unchanged. The smoothed ETA determines the finishing signal. Changing this option requires qualification and a new run ID. No host apply, image rebuild or retraining is needed. |
| `clawtune_signals.silent_exec_eta` | `true` | Requires the GPU bridge, all scheduler information, CPU-KV, native pause ranking and a pause horizon below 10 seconds. For agent exec with an adapter and an initial duration, check once at max(10 seconds, P50) from start. If still running without progress in this turn, signal 10 provisional seconds remaining for up to 5 seconds. Live progress supersedes it. |
| `clawtune_signals.extend_exec_eta` | `true` | Extend only public and P90 revisions. For remaining estimate R and pause horizon H in seconds, use max(5, min(10, R - H)) seconds from the scheduled check. Skip callbacks delayed by 5 seconds or more. No additional updates. |
| `clawtune_signals.extend_pytest_eta` | `true` | Requires pytest smoothing and all GPU scheduler information. For non-finishing pytest progress, require both raw and smoothed ETA to reach max(15 seconds, 10 seconds + pause horizon, elapsed since first forwarded progress). Add up to 8 seconds of validity, capped at 10 seconds from observation. The original delivery deadline still applies. Use the matching bundled simulator. Changes to these three options require qualification and a new run ID, with no host apply, image rebuild or retraining. |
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
| `arm_timeout_seconds` | 3600 | Arm execution deadline, seconds. Tool admission HTTP waits use at least this duration plus 60 seconds (minimum 3600), so policy queueing cannot hit a shorter transport deadline. Changing this field requires a new run ID. |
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
| `replay_system_python_cases` | `[]` | List of exact case IDs for `replay` or `serving_sim` with Tool workspace `/testbed`. Requires executable `/usr/bin/python3`. The standard SSH launcher and login profile select `/usr/bin:/usr/local/bin:/bin:/usr/sbin:/usr/local/sbin:/sbin` for these cases, including after restore. This affects all bare executable names. Explicit paths and commands stay unchanged. Other cases retain normal interpreter selection. Use a fresh run ID and qualification. No host apply, image rebuild or retraining is needed with a matching image. |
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
The [overlay builder](workloads.md#apply-a-small-collector-repair-at-tool-startup)
accepts one source per invocation. Use `--clawtune-root DIR` for a Linux ARM64
source build (optional `--validator-wheel FILE`), or `--collector-image IMAGE@sha256:DIGEST`
for Docker extraction (optional `--guest-collector-helper FILE`). Both write
`--output ARCHIVE` and an adjacent `ARCHIVE.json` receipt. On the destination
host, `--bind-archive ARCHIVE --baseline INPUT --output NEW_BASELINE` verifies
the pair and writes the path and SHA256 to a separate YAML file.
Paper12 uses the default null overlay because the collector is in the
qualified Tool images. For a separate overlay study the generated manifest
records the path and digest. Requalify each new input pair.

With host-live prediction, the guest helper must return compact observations.
The current receipt requires a nonzero prediction count in each host-live arm,
all claims committed per scope, and valid online learning. Changing the archive
digest, GPU bridge, host-live selection or observation mode requires new
qualification. A successful smoke only covers the sampled calls.
For command-native progress, the guest sidecar must also support
`mapping_command` and `transparent_supervisor` in `begin_tool_call`.
The [VM pair probe](installation.md#verify-tool-progress-in-a-vm-pair)
accepts `--tool-runtime-overlay PATH` together with
`--tool-runtime-overlay-sha256 HEX`. Add `--tool-progress-probe` to check
selected pytest counts, curl progress through the SSH wrapper and failed
execution evidence. The probe needs Python 3, curl and the testbed pytest
environment in the guest. It does not issue an experiment qualification receipt.
Use a new digest, qualification and run ID for a replacement overlay. Apply
the same overlay to all comparison arms. No host apply or retraining is needed.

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
| `topology` | Required | Native simulated GPU topology for each independent cluster, e.g. `8A`, or an absolute path to a topology JSON/YAML file; separate from real CPU budget. Explicit card `hbm_bytes` sets the KV byte budget, not total device memory. `max_num_seqs` bounds active sequences; MTP k=2 permits 1..512, default 512. Overrides retain calibrated step timing and are recorded as assumed capacity/settings. Requalify and use a new run ID; no template rebuild or host apply. |
| `scheduling_policy` | `native` | GPU scheduling arm: `native`, `continuum`, or `thunderagent`. Continuum uses the bundled qwen36-r2 prefill profile; ThunderAgent uses the bundled Dynamo policy. Keep all other inputs equal and use a new run ID for each arm. |
| `collaboration_policy` | `"off"` | Use `"off"` to disable CPU feedback or `joint-kv` with `thunderagent` or `continuum` to adjust KV retention on the owning worker. ThunderAgent also supports `retention-only` with the bridge disabled and `cpu-kv` for CPU-informed cache replacement and pause decisions. Native requires `"off"`. Policy and timing changes require fresh qualification and a new run ID. No host apply, template rebuild or retraining is needed for compatible templates. |
| `collaboration_forecast_horizon_seconds` | 120 seconds | Positive finite maximum remaining gap for KV retention. A longer valid forecast releases an existing pin. |
| `return_cache` | `null` | Optional per-owner DRAM protection for one `exec` per turn. Requires `joint-kv` and write-through Mooncake on hybrid A cards. Generated C+ and T+ enable it. Changes require a new run ID and qualification. Reuse compatible images, host configuration and training. |
| `return_cache.trigger` | `tool-finished` | Load after the matching completion and the age gate. `timer` uses the gate alone. `demand` waits for a matching next prompt on the same worker and charges the load before admission. |
| `return_cache.budget_mib` | 4096 MiB | Positive integer per worker, deducted from its existing shared store contribution. Must be smaller than the CPU tier. |
| `return_cache.min_tokens` | 16384 tokens | Minimum previous prompt length and minimum reusable hybrid prefix, positive integer. |
| `return_cache.protect_after_seconds` | 5 seconds | Positive age since the last inference finished for the protection decision. Skip when at least one eighth of GPU pages are unused at the front of the free list. |
| `return_cache.prefetch_after_seconds` | 30 seconds | Earliest loading age since inference finished, at or after protection and strictly before expiry. |
| `return_cache.ttl_seconds` | 120 seconds | Positive lifetime from the protection decision. Return or termination cancels pending loads. In-flight copies retain their capacity charge until completion. |
| `collaboration_event_grace_seconds` | 5 seconds | Positive finite pin grace after Tool completion or Runtime readiness. |
| `collaboration_late_grace_seconds` | 2 seconds | Positive finite tolerance after a forecasted handoff. Forecasts still expire at `observed_at + valid_for_s`. With no valid evidence, the pin uses its original base deadline. |
| `decode_time_scale` | `null` (calibrated timing) | Positive finite multiplier for the decode part of each native step. Excludes `tpot_ms`; requires the upstream hybrid step model. Non-physical; prefill and block copy/zero work remain unchanged. Manual `serve`: `--decode-time-scale`. |
| `tpot_ms` | `null` (calibrated timing) | Positive finite target milliseconds per output token, replacing the decode part of each step. Excludes `decode_time_scale`; requires the upstream hybrid step model. Non-physical; queueing, prefill, maintenance and transport still affect observed timing. Manual `serve`: `--tpot-ms`. |
| `forecast_interval_seconds` | 0.5 seconds | Minimum interval between same-phase response forecasts; positive and smaller than validity. Manual `serve`: `--forecast-interval-seconds`. |
| `forecast_window_seconds` | 5.0 seconds | Positive rolling token-speed window and maximum age for reusing an engine rate in queue ETA. Manual `serve`: `--forecast-window-seconds`. |
| `forecast_validity_seconds` | 2.0 seconds | Positive forecast lifetime; expires independently of its predicted completion deadline. Manual `serve`: `--forecast-validity-seconds`. |
| `cluster_count` | `1` in the schema; `2` in the default Full1280 baseline | Number of independent simulator clusters. Paper12 uses `topology: 6A`, giving 12 A-role engines, with `tpot_ms: null` and `decode_time_scale: null`. Managed clusters use consecutive ports beginning at `base_url`; the entire range must fit below 65536 and be unused. Add independent clusters to scale capacity. Changes require qualification and a new run ID; no VM image rebuild or retraining. |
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

With the managed model gateway and SSH warmup, detached local Agents launch
before the worker joins the warmup. Model submission and Tool admission wait
for a verified identity. Synchronous and subagent launches still wait before
starting. This ordering is independent of SSH preload and connection reuse.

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
port and host-key alias. A restored endpoint's identity check opens a fresh
master when reuse is enabled. `native_ssh_identity_ready` records the configured
idle lifetime in seconds for these probes. At a fixed measurement cutoff,
`snapshot_preparation_drain` records active and remaining probes during up to
eight seconds of post-window cleanup before bulk VM destruction. Each
Tool command still receives a separate channel, admission, timeout, cancellation
and completion record. This needs updated host source and ToolBridge, a rebuilt
and qualified Tool image, and a new run ID; no Runtime image, host apply or
retraining is required.

`inference.configuration.clawtune_console_mode` accepts `quiet` (default) or
`verbose`. It controls only plugin per-turn console summaries. It does not
disable structured traces or warning/error logs. A change requires a new run ID;
host apply, image rebuild and retraining are unnecessary.

The adapter ships simulator tree `e38039ea618727b65e180aaf2fc05aa357b6f420`,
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
| `--collaboration-policy` | `"off"` by default. For `serve`, `retention-only` and `cpu-kv` require ThunderAgent. `joint-kv` requires `--scheduling-policy thunderagent` or `continuum`. The matching horizon/event/late-grace options are positive seconds and default to 120/5/2. |
| `--cpu-kv` | Optional JSON object with the CPU-informed pause and KV replacement settings. Requires `serve` with `cpu-kv`. |
| `--return-cache` | Optional JSON object with the `return_cache` settings above, e.g. `'{"trigger":"tool-finished","budget_mib":4096}'`. Requires `serve` with `joint-kv`. |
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
| `gpu_reclaim_min_remaining_seconds` | 1.0 seconds | Nonnegative minimum remaining time. Cost-aware selection takes the larger of this floor and checkpoint + restore + readiness + safety margin + minimum released time. |
| `gpu_signal_max_age_seconds` | 5.0 seconds | Positive upper bound on forecast age. The earlier of this limit and the forecast's own expiry applies (2 seconds with the default simulator). Missing or expired forecasts cannot authorize initial GPU-aware selection. |

Native queue-rank refreshes preserve the last forecast's timestamp and expiry.
Changing the native engine, phase or queue layer invalidates that forecast.
Forecast phase names remain in diagnostics; only a transition into usable reclaim
eligibility requests another forecast-driven pressure sweep. Ordinary memory
admission and the pressure controller still recheck actual usage independently.

`mechanisms.restore.prewarm` is independent of reclaim policy and scope:
`off` (default) or `eta`. ETA mode requires snapshot reclaim and serving_sim.
Without `restore.timing`, `prewarm_lead_seconds` sets the fixed lead including
margin (default 2.0 seconds, positive). Timing replaces this lead with the
rolling estimate below. When fresh remaining time is at most
this lead, restore Runtime first (including its model relay), then Tool and its
bridge using ordinary memory admission. Resident VMs are skipped. Pending work
revalidates ETA before starting; already committed restore is protected from
immediate re-eviction. Blocked Tool admission retries on later fresh forecasts.
Actual response readiness remains authoritative; commands keep normal admission.

`mechanisms.idle_reclaim.cost_aware` defaults to `false`. With `true`, GPU reclaim
requires `mechanisms.restore.timing` and computes the usable interval as
fresh response remaining time minus estimated checkpoint, restore/readiness,
safety margin and minimum released interval. Admission queue estimates advance
restore preparation but do not increase this reclaim threshold: congestion must
not suppress the idle reclaim needed to relieve memory pressure. It excludes intervals below
zero and retains the ordinary active-Tool/shared-Runtime safety rules. Memory
pressure still triggers reclaim. Without NUMA measurements, the largest
usable interval wins, with LRU breaking ties.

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
The default applies within a timing block. Without that block, restores use
the ordinary budget. The extra capacity is shared with eligible Tool growth.
It is separate from `checkpoint_restore_headroom_mib`, which adds a workspace
charge to admission checks.

`mechanisms.idle_reclaim.runtime_checkpoint` defaults to `always`. With
`response_pending`, after Tool checkpoint completes, retain Runtime if a model
response is already ready. With `amortized`, also retain Runtime when a fresh
remaining-time forecast is no greater than its measured checkpoint + restore/readiness
+ safety margin + minimum released seconds. With the default timing options,
unknown or expired forecasts allow ordinary reclamation. Paper12 enables
`runtime_respect_prewarm` and retains Runtime when no fresh forecast exists.
The latter mode requires `restore.timing` and GPU forecasts.
Both modes require `scope: agent_and_tool`. With peer storage, retaining
Runtime also retains the pair's CPU lease and placement. A later Runtime
resume can choose a new destination only when both roles are paused.
Tool reclamation and all memory admission limits remain in force. Response delivery
waits for the existing checkpoint fence, including when Runtime is retained.
Explicit qualification/page-profile checkpoints retain their prescribed pair scope.

For repeated Runtime saves with pressure and `runtime_respect_prewarm`,
use the fresh median return and require a released
interval at least as long as one estimated Runtime round trip. For queued
home-node preparation with independent VMs, when only P25 makes the pair
due and Tool alone can still wait, prepare Runtime first and recheck Tool
on the next probe. Its configured capacity stays available until requested.
`tool_restore_ready` records the bridge phase. `tool_route_ready` measures
the full interval through endpoint resolution, bridge and verified SSH identity.
Only a successful route updates the Tool readiness estimate. These changes
require fresh qualification and a new ID without rebuilding host or images.
`runtime_checkpoint_decision` events record each second-stage decision and its reason.
Change the baseline and use a new run ID; no host apply, template rebuild or retraining
is needed. This controls whether to start Runtime checkpoint, not cancellation of
one already in progress.

| Field inside `timing` | Default | Meaning |
| --- | --- | --- |
| `initial_checkpoint_seconds` | required, positive seconds | Per-VM bootstrap checkpoint budget; not a measured value. |
| `initial_restore_seconds` | required, positive seconds | Per-VM bootstrap restore budget; include expected readiness work until samples are available. |
| `initial_queue_seconds` | 0 seconds in the schema, 4 in Paper12 | Estimated restore admission wait per VM until the first observation for its NUMA domain, role and size. |
| Demand ordering under `demand_restore_headroom` | enabled with the allowance | With HARD above HIGH, the oldest runnable demand restore may pass a creation or speculative queue head up to twice per head. A demand restore blocked by the local budget can be overtaken twice by smaller demand restores within the existing wake batch. Each checks local and global memory again. Speculative work cannot use this path until promoted. In joint mode a confirmed LOCAL-only deficit wakes the controller to reclaim idle VMs before borrowing. See `restore_admission.bypassed_class` and the `demand_restore` decision context. |
| `prewarm_forecast` | `pressure` | With ETA prewarm, select P25 when measured restore admission waiting dominates service and readiness; otherwise use P50. Explicit `median` and `p25` select fixed forecasts for comparisons. Requalify with a new run ID. |
| `runtime_respect_prewarm` | `false` in the schema, `true` in Paper12 | Requires `amortized` and ETA prewarm. Before Runtime pause, require a fresh return estimate exceeding Runtime checkpoint time plus the pair's restore lead (queue, restore, readiness, margin) and minimum release. This also applies when saving only Runtime for a large LOCAL creation gap. Requalify and use a new run ID. No host apply, image rebuild or retraining. |
| `demand_restore_headroom` | `true` | With restore timing, demand restores may use LOCAL node capacity (MiB) above the normal budget, including when pending reservations fill the budget before observed usage reaches it. Creation and speculative restores retain the ordinary budget. A prewarm blocked at that budget yields to actual progress. Once a response is ready for the pair, the same restore ticket can use demand admission after a fresh budget check. The event then reports `promoted_on_response: true` and `speculative: false`. Set `false` to keep demand restores at the ordinary limit. Both modes keep the selected restore reservation, global limits and the emergency floor. The restore event reports speculative status and byte counts for observed usage, checked request and charge (possibly including earlier requests), operation headroom, ordinary and effective budgets. When `pending_upper_bound` is true the check used nominal pending reservations, which can exceed actual growth. Requalify with a new run ID. No host apply, rebuild or retraining. |
| `interleave_restores` | `false` | For timed snapshots, insert a restore after earlier restores and the next pending Tool request when available. Applies to demand and speculative restores alike. Uses existing admission checks. This can delay Tools. Requalify with a new run ID. No host apply, rebuild or retraining. |
| `admission_mode` | `queued` | `idle_only` defers preparation while the compute domain has admission waiters. `queued` allows due forecasts to enter the ordinary restore queue before model demand; memory is charged only at admission, while prewarm concurrency and speculative memory budgets cover the queued preparation. Admission order follows the configured demand headroom and interleaving rules. Pressure relief and memory checks still apply. Earlier speculation can delay later demand; this is an experimental scheduling choice, not a demonstrated throughput benefit. A response reuses committed work; session/arm shutdown cancels a pending memory admission. Requires a new run ID and qualification; no host apply, image rebuild or retraining. |
| `safety_margin_seconds` | 0.5 seconds | Nonnegative pair-level prediction margin. |
| `minimum_released_seconds` | 1 second | Minimum estimated interval after subtracting checkpoint, restore/readiness and margin. Admission queue time affects the restore lead separately. |
| `sample_window`, `quantile` | 32, 0.9 | Latest 1–1024 successful observations per cost bucket; nearest-rank quantile in `(0,1]`. |
| `max_concurrent_prewarms` | 2 | Per-arm concurrent speculative pair preparations, 1–64. |
| `prewarm_memory_budget_mib` | required, positive MiB | Per-arm sum of configured capacities of speculatively restored VMs. Held until response demand or session cleanup, including after preparation completes. This is an additional bound, not a replacement for physical memory admission. |
| `poll_interval_seconds` | 0.1 seconds | Recheck pending work every 0.01–5 seconds, including between fresh forecasts. |

Paper12 and its optional LLC policies use the timed ETA defaults
`pressure` and `queued`. Setting `prewarm: off` disables prediction-based
restore and pressure tracking even when timing is present for demand headroom.
With `idle_only`, dispatch waits for an empty queue and checks that each
missing VM would fit individually in the ordinary memory budget. Requests
on the same node with the same memory requirement share that check for one
poll. Actual admission rechecks capacity. The default
forecast selects P25 for pending restores only when, for the missing VMs,
the sum of observed queue medians exceeds the estimated restore service and
readiness time. An empty window contributes zero to this pressure test; its
bootstrap delay still applies to the lead. HIGH or a memory-blocked admission
ticket alone keeps the median forecast: restoring earlier in those conditions
can occupy RAM that another session needs. The ordinary lead still includes
measured queue, service, readiness and margin. Pressure reasons remain in the
dispatch record even when the selected quantile is the median.

The queue medians come from the same
`sample_window` as the lead estimate. The lead still uses `quantile`.
The dispatcher and the final claim each recheck pressure and forecast age.
Missing or invalid P25 falls back to a fresh median. Expired forecasts
cannot trigger preparation. All three modes use the median for checkpoint
scoring, eviction protection and storage placement. A preparation that
fails its final eligibility check releases the new reservation. If only
Runtime has been restored, it stays charged until response or cleanup.
The next attempt reserves only the missing Tool.
`gpu_policy_observation.decision` and `snapshot_preparation_dispatch` report
`prewarm_quantile` and `prewarm_reason`. The budget reports
`queue_median_sum_seconds` and `restore_seconds` in seconds. No host apply,
image rebuild or retraining is needed.

Each compute domain estimates restore admission wait by VM role and configured
capacity. Checkpoint (including pause fencing), restore service and Runtime
relay/Tool bridge readiness each additionally distinguish compression and
snapshot tier. Predictive incremental storage pools templates by first versus
subsequent generation. Restore uses the generation being read. Reclaim of
a resident VM prices the upcoming save. Other modes distinguish templates.
No old-run costs are
silently imported. Current restore preparation is the sum of missing roles'
restore, readiness and queue estimates plus margin. The full queue estimate
advances eligibility. The queue dispatches due pairs by smallest priority
value (normally the slack in seconds) and revalidates ETA before
claim, and with `admission_mode: idle_only` defers when actual admission requests
are waiting. `queued` instead starts the ordinary admission wait, allowing it to
overlap inference. Native restores are not preempted. Resource contention after dispatch may still delay completion;
sampled queue cost is a historical estimate, not a reservation of future bandwidth.
Speculative scheduling does not change native GPU timing or authorize Tool work.
For `pressure` with `queued` and Runtime snapshots without peer handoff,
priority discounts queue estimates above the observed median sum. A large
historical tail can advance a request without giving it first place.
When full pairs would crowd out other due Runtimes or exceed the available
prewarm budget, a dispatch can restore Runtime alone. It retains Runtime's
configured MiB until response or cleanup. The remaining Tool can be submitted
separately. Each dispatch reports `priority_seconds`, `runtime_only` and
the additional `reservation_mib`. A partial restore does not mark the pair ready.

With measured ETA timing, `admission_mode: queued` and no peer handoff, the
gateway can also prepare a paused Tool after a generated response requests
`exec`, `read`, `write`, `edit` or `apply_patch`. This takes one free preparation
slot and charges the configured Tool MiB during the operation. Both limits
are shared with forecast work. If either limit binds or an earlier preparation
owns the endpoint, no job is added. Ordinary demand restore checks still apply.
The Agent can receive its response after Runtime reconnects. Tool admission
joins the restored route after bridge readiness and strict SSH verification.
No tool executes before normal admission. The audit reports elapsed seconds
under `timings.response_tool_restore_ready` and the included SSH check under
`timings.ssh_identity_response`. Both are distinct from pre-response readiness.
Changing this Python implementation requires a new run ID and qualification,
with no host apply, template rebuild or retraining.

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

In the OpenClaw worker without peer handoff, a restored Tool invalidates its
SSH route even when the sandbox ID is unchanged. The startup warmup pool can
run strict host-key and session checks concurrently with bridge readiness.
`tool_restore_ready` measures the bridge alone. `native_ssh_identity_ready`
records the endpoint epoch, attempts and seconds, with `request_id` for
prewarm or `execution_id` for command admission. These times can overlap.
Preparation retries a failed SSH connection once after 0.5 seconds. A successful
command reporting the wrong identity fails immediately during preparation.
A failed speculative probe leaves the route invalid for ordinary admission
to resolve and verify again. Peer handoff retains verification at admission.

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
independent. `prewarm_lead_seconds` is ignored while `timing` is enabled. Page preparation has a separate budget.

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
rate window. Queue ETA starts with that engine median. For both phases, average
this live estimate with the median seconds per token from the last 32 successful
unpreempted responses on the same engine within 30 seconds. This requires four
such responses with at least eight tokens each. The sample runs from first token
to completion and excludes the first token from the divisor. Without a live rate
the ETA remains unknown. Queue ETA adds the native prefill wait,
capped by the median of the last 32 observed queue-to-first-token delays within
30 seconds on the same engine (at least four). Both waits discount elapsed time.
These history limits are fixed estimator internals. Prefill admission clears that estimate. Full prefill progress prediction
is not implemented. KV-transfer waiting, preemption/recomputation, missing rate
and observation expiry produce null estimates. `think_start`/`think_end` are
not CPU scheduling inputs. First-token Tool metadata from trace replay is not
treated as an early prediction of future Tool work. GPU reclaim checks
eligibility using the same response estimate and expiry as next-use.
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

## Managed snapshot mapping limit

Linux `vm.max_map_count` is a host setting measured in mappings per process.
Read the effective value with `sysctl vm.max_map_count`. The VMM needs its
existing mappings plus the effective range count across all snapshot layers
plus `CUBE_RESTORE_MAP_RESERVE` (default 4096) to stay strictly below this
limit. The managed path rejects the whole-memory copy fallback. Check that
lineage copy is not forced if the budget is already sufficient.

For snapshot policies with a demand of 2,560 VM slots or more, preflight
requires at least 1,048,576 mappings per process. This floor covers the tested
3 GiB profile. Larger or more fragmented restores still check their own budget.
Use the [host check and temporary adjustment](guide.md#managed-snapshot-mapping-limit)
before running the 3 GiB Full1280 profile. A live sysctl adjustment requires
host privileges and takes effect immediately without host apply, image rebuild
or retraining. Preserve higher existing limits. Requalify under the selected
setting and record it with a new run ID.


### CPU-informed GPU KV replacement (research)

`inference.configuration.serving_sim_launch.collaboration_policy: cpu-kv` requires
`scheduling_policy: thunderagent`, the CPU scheduler bridge and existing live Tool signals.
The live bridge anchors initial duration at actual Tool start and forwards
available execution-progress updates. `runtime_session_signals` independently
controls aggregate Runtime forecasts; it need not be enabled for Tool progress.
Paper12 enables `reorder_kv`, `rank_native_pauses` and
`lend_native_reservations` with a 5-second pause horizon. Reordering
prefers near returns among free blocks. On a hybrid engine with aligned Mamba
groups it also changes the order of waiting prefills and the native free-block
watermark. The pool size and block reference counts stay unchanged.
Each ordinary waiting head is checked after KV holders, even within one
scheduler step. With an active hybrid prompt boundary and at most twice
the reserve in free blocks, the scheduler raises the prefill watermark to
the larger of the native value and the reserve. The reserve is the smaller
of `scan_blocks` and one third of the pool, rounded down. Preempted heads
use the native value. Native allocation ignores the watermark when no
other request is running. The prior value is restored on step exit.

On a hybrid engine the same bounded scan prefers recently used prefixes
over ordinary victims when CPU feedback is incomplete. This preference
lasts for twice `pause_horizon_s` after decode. A distant restore signal
clears it. Runtime readiness sets a fresh one-horizon deadline, and a
completed tool batch keeps at least one horizon from its last result.
An active handoff forecast, unfinished tool batch or queued request uses
its own rules. The scheduler reuses recent blocks before taking a decoding
boundary or an imminent return when the scan finds too few ordinary victims.
This preference never publishes a readiness forecast or pins a block.
The table lists generic defaults.

| Field | Default | Meaning |
|---|---:|---|
| `horizon_s` | 2 | Prefer prefixes due within this many seconds. On hybrid engines, keep a short preference after decoding until the first tool or restore information arrives or this interval elapses. A returning job gets the same interval from engine arrival for matching evictable blocks. When the native index confirms a local hit of at least half the prompt, that preference lasts until first successful allocation or cancellation. |
| `ready_grace_s` | 1 | Seconds of preference after predicted/observed readiness. Fresh forecasts still obey their validity. |
| `scan_blocks` | 256 | Maximum additional free blocks inspected per allocation. On hybrid engines this also bounds the optional prefill watermark in blocks. |
| `reorder_kv` | true | Prefer matching free blocks during decode and CPU handoff, prioritize cached continuations and adjust prefill headroom on hybrid engines. Set false to test native classifier changes alone. |
| `rank_native_pauses` | false | Use fresh CPU return forecasts to pause far-returning Acting programs before unknown and near-returning programs. Do not resume idle far-returning programs solely to reserve capacity. Actual GPU requests override forecasts; expired information restores native behavior. Requires rebuilding the bundled Dynamo shim with `bash serving_sim/routers/dynamo_shim_d66/build.sh`. |
| `pause_horizon_s` | 5 | Seconds separating near and far CPU forecasts. Also bounds hybrid handoff recency. A new return cannot pass a request aged twice this interval. |
| `lend_native_reservations` | false | With `rank_native_pauses`, let an actual waiting GPU request reclaim native logical retention capacity from freshly predicted far-returning Acting programs. Pause only enough such programs for that request to fit the native resume threshold. Without waiting GPU demand, preserve their charges. Actual GPU requests override earlier CPU forecasts; physical KV allocation remains native. |

Unknown/expired forecasts follow native order. Parallel tools must all be accounted
for; runtime readiness alone is not tool completion. Changes require a new run ID
and qualification, but no host apply, predictor retraining or Tool Template rebuild.
This mode is under evaluation; enabling it is not a claim of performance benefit.
