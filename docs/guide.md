# Run experiments

ClawBox's supported interface is `clawbox experiment`. Each session has a
**Runtime VM**, which runs OpenClaw, and a **Tool VM**, which executes commands
in the task workspace. Complete the [host installation](installation.md) before
following this walkthrough.

Use [Paper12](../configs/experiments/full1280/paper12/README.md) for new kunpeng
experiments. Its [manifest](../configs/experiments/full1280/paper12/manifest.json)
records the input hashes, source pins and network targets. The CLI uses the
explicit `--baseline` and `--workload` paths. The [archive](../archive/experiments/README.md)
preserves older inputs and receipts.

Keep ClawTune `fae15ef` on the host and in the qualified templates. The
collector is already in the Tool images. Check the
[kunpeng inputs](#kunpeng-input-checks) after preparing storage.

### Full1280 paper comparison on kunpeng

For the **12-engine, 900-second** comparison use the paired
[baseline](../configs/experiments/full1280/paper12/baseline.yaml) and
[workload](../configs/experiments/full1280/paper12/workload.yaml).
The profile uses two 6A clusters with native timing, C0, recorded arrivals
and incremental checkpoints on shared SSD. Both NUMA domains use
420/428/500 GiB LOW/HIGH/capacity. The shared 100 GiB pool covers borrowing
and hot snapshots. A VM resumes on its home node. Cross-node resume has a
[separate setup](#cross-node-resume-study).

After the experiment, score the final reply against three times the
original elapsed time of each task using the
[trace SLO command](full1280-controls.zh-CN.md#按任务原始耗时计算服务达标).
Keep all planned arrivals. Compare `goodput_per_min` within equal windows
and `due_fraction` for the same positions whose deadlines have elapsed.
Trace durations are offline references. Never send them to the scheduler.

Paper12 enables [CPU-KV](#use-tool-forecasts-in-thunderagent), native pause
ranking, reservation lending and soft KV replacement. The pause horizon
is 5 seconds. If the installed router lacks native pause ranking, rebuild
with `bash serving_sim/routers/dynamo_shim_d66/build.sh` before qualification.
GPU response forecasts guide reclamation and ETA preparation. Under
pressure the controller can prepare earlier using the lower quartile.
New-session placement uses the same CPU and memory ranking in all six groups.
Compare `return_headroom_bytes` with the measured local deficit. Swapped VMs
with fresh return estimates beyond two replacement cycles add no reserve.
For large local deficits inspect `sandbox_paused.victim_selection.order`
and `creation_gap_during_checkpoint` for the actual choice of victims and
concurrent borrowing. Check actual admissions after memory is released.
When a session is waiting, both resident and snapshot groups check whether a
return from shared memory would still leave room for one new VM pair.
Compare `shared_memory_returned` with `shared_memory_borrowed` and inspect
`reservation_released` separately. For VM verification, the native worker
batches thread status reads in a child process. Check the thread list in
`runtime_memory_placement` and `verify_cgroup_s` in lifecycle timings.
Check `tool_route_ready` for readiness through both the bridge
and SSH identity verification. Preparation may retry one failed SSH connection.
For C and F, compare `cpu_kv.counts.queued_returns` and
`cpu_kv.counts.queued_blocks_bypassed` with measured prefix reuse.
These counters record eligible turns and skipped eviction candidates.
For hybrid models, inspect `hybrid_prefixes_extended` and `hybrid_blocks_added`
in the engine lifetime counts in each cluster's `thunderagent.json`.
They count extra state found in the cache when a turn finished. Use the
native token hit statistics to measure subsequent reuse.
Requalify with a new run ID. These changes require no new image or host apply.

The controller packs eligible private increments in the background and moves
compressed objects according to predicted next use. Restore uses direct
reads. The zero MiB setting keeps native fault observation and skips Tool
page sampling. For the resident control use the [Paper12 comparison
instructions](full1280-controls.zh-CN.md). Use a fresh qualification and
run ID for each generated pair.

To enable guest free-page reporting on all actual task templates, set
`environment.resources.guest_free_page_reporting: true` in the baseline after
installing its [backend and kernel prerequisites](reference.md). This requests
the device on each restored Runtime and Tool VM; keep the original templates.
Refresh template-sharing evidence with this setting and use a new run ID and
independent qualification. For a checkpoint comparison, enable the same setting
in every arm. Preserve arrivals, tool concurrency and declared RAM. Measure
physical release and post-restore tool performance; reported byte counts alone
are not freed memory. Updating only the default Tool template does not cover
task-specific templates in a replay workload.
The sharing proof checks the template RAM file's device/inode and size, plus
actual shared pages in both VMs. Reclaimed pages can leave a smaller file mapping;
the proof records that mapping size without requiring the guest to retain free pages.

For a different host, provision the host and templates as described
below, build a direct library with
`bash scripts/build-snapshot-store.sh "$PWD/build/direct" direct`, and set
`environment.resources.managed_snapshot.library` in a copy of the baseline.
Verify the other host-specific paths, digests and available resources before
qualification. This profile needs no new model training.

Check the paths and hashes in the profile's manifest. The supplied host
uses the creation standard with at least 65,536 CubeAPI file descriptors.
Check free SSD space above 15% of total size plus 360 GiB for VM writes.
Use a fresh ID for each run from the repository root on the configured host.
Wait for an idle VM domain, 2,560 Ready unowned TAPs and free service ports.

```bash
export CLAWBOX_NOFILE_LIMIT=65536 CLAWBOX_POLICY_PORT=18110 CLAWBOX_MODEL_GATEWAY_PORT=18111
profile=configs/experiments/full1280/paper12
std="$HOME/.config/clawbox/standards/creation-145-20261108"
out=/data/clawbox-results
id="paper12-$(date -u +%Y%m%d-%H%M%S)"
mkdir -p "$out"
inputs=(--baseline "$profile/baseline.yaml" --workload "$profile/workload.yaml")
host=(--host-config "$profile/host.yaml" --creation-standard "$std/manifest.json")
cli=(bash scripts/clawbox --sudo --output-root "$out" experiment)
"${cli[@]}" validate "${inputs[@]}" &&
"${cli[@]}" qualify "${inputs[@]}" "${host[@]}" --concurrency 128 --receipt "$out/$id.qual.json" &&
"${cli[@]}" preflight "${inputs[@]}" "${host[@]}" --qualification "$out/$id.qual.json" &&
"${cli[@]}" run --cleanup-timeout-seconds 1200 "${inputs[@]}" "${host[@]}" --qualification "$out/$id.qual.json" --run-id "$id"
```

The fixed window ends while sessions are still active. The supervisor can
return a nonzero exit for unfinished futures. Verify the reason, a 900-second
`measurement_window_closed` with `cutoff_reached`, all 1,280 dispatches,
no policy failure in the window and successful cleanup. Report session failures
and harmful replay divergences separately. A complete window does not establish
successful completion of all sessions. For agent throughput count only
`tool_completed` with `execution_scope=agent-tool` inside that window.

Start new experiments with `clawbox experiment launch --baseline B.yaml
--workload W.yaml`; use `resume` to continue a saved run. The supervisor starts
the internal experiment worker.

Run commands from the ClawBox checkout on the ARM64 Linux experiment host.
`bash scripts/clawbox` loads `~/.config/clawbox/machine.env` and selects the
project's Python environment in a fresh shell. Wrapper options precede CLI
arguments:

```bash
bash scripts/clawbox --machine-env /absolute/path/machine.env --sudo \
  --output-root /data/clawbox-results experiment status RUN_ID
```

The output root defaults to `CLAWBOX_OUTPUT_ROOT`, or `results` when unset. Use
the same root for launch, status, resume, reporting, and cleanup. Runs launched
with `--sudo` also need `--sudo` for commands that rewrite their artifacts,
including `collect` and `report`; `status` is read-only. See the
[command and configuration reference](reference.md) for options and defaults.

## Daily use: prepare once, check, launch

On an installed host, create a directory from a compatible baseline/workload
pair and the **explicit** machine environment used by that deployment:

```bash
bash scripts/clawbox --machine-env /absolute/machine.env \
  --output-root /data/clawbox-results experiment prepare /data/my-experiment \
  --baseline /absolute/baseline.yaml --workload /absolute/workload.yaml \
  --machine-env /absolute/machine.env --host-config /absolute/host.yaml
cd /data/my-experiment
# Review baseline.yaml and workload.yaml, then launch (includes readiness checks):
bash experiment.sh --sudo launch --run-id my-new-run --detach
bash experiment.sh status my-new-run
```

For kunpeng, also pass `--creation-standard` with the saved
`.artifacts/experiment-standards/kunpeng-creation-20261108/manifest.json` when
preparing. Copy that manifest to the host if it is absent there. The generated
wrapper binds its path, the checkout, machine environment, host plan, and result
root; it calls the existing CLI. It does not install services or copy credentials.
An existing preparation directory is never overwritten. Relative input paths
become absolute; per-case Tool templates, arrivals, replay times and policies
are retained. Host profiles do not silently replace experiment resources.

Use standalone `preflight` when you want a diagnostic report before launch;
routine repeats do not need `doctor`, explicit `qualify`, and `preflight` before
`launch`. Launch reuses a matching qualification receipt automatically.

`preflight` checks actual Ready/unowned TAPs, CubeAPI and experiment-process
NOFILE, idle cgroup **and its lease**, disk reserve, service/template/resource
checks, input readiness, and managed GPU simulator paths/CPU affinity/ports.
It loads the three simulator libraries in a separate process using the configured
simulator Python. When copying a build, preserve the full Mooncake `lib/`
directory alongside the shim. If a dependency is missing, restore the verified
directory or repeat simulator setup in the target checkout before qualification.
It also validates a configured template-sharing proof against the exact current
Tool template set. After changing cases/templates, use `prove-template-sharing`
with matching raw `--resume-result` files to reuse prior measurements, then set
`evidence.template_base_sharing_artifact` to the new proof.
It prints all failed checks with remedies and exits nonzero. It does not create
VMs or repair the host. `--json` saves the same report for audit. `launch`
rechecks transient readiness and reuses a matching qualification receipt;
otherwise it runs the existing real-VM qualification. Qualification finishes
before `--detach` returns. Readiness does not prove Full1280 performance.

On NUMA-bound hosts, LOW/HIGH decisions include the selected node's free pages
and an estimate of clean inactive file cache. With 500 GiB capacity, 18 GiB
free and 64 GiB estimated reclaimable, the host contribution is 418 GiB.
The VM cgroup charge sets a lower bound on usage. The emergency floor still
checks raw free pages. Compare `local_free_bytes`, `local_used_bytes` and
`admission_used_bytes` in watermark events. This change needs a new qualification
and run ID, with no host apply, image rebuild or retraining. Use the unchanged
baseline/workload in the launch command above.

After interruption, use the same directory and run ID:

```bash
bash experiment.sh --sudo abort my-new-run  # stop/clean only this run if needed
bash experiment.sh --sudo preflight
bash experiment.sh --sudo resume my-new-run --detach
```

Resume preserves completed work according to the saved run's resume rules.
Changed experiment inputs require a new run ID. If another run owns the VM
domain, wait for it or have its owner abort it; do not remove its lock file.
After reboot use [host recover](installation.md#recover-after-reboot), then
preflight again. For a new host, complete installation first; `host init --detect`
proposes an editable plan and `host init --from-profile` reuses an explicit
saved profile. Review template identities and resources before host apply.

Before launching an edited configuration, inspect its effective settings:

```bash
bash experiment.sh validate
bash experiment.sh describe --json
bash experiment.sh resolve --output /data/my-experiment/resolved.yaml
```

Use a new destination for each `resolve`; it never overwrites a frozen snapshot.
`describe --json` includes the simulator's actual per-process CPU and port layout:
one cluster uses the configured CPU pool; multiple clusters each use one CPU,
cycling through that pool. `native` and `final` persistence currently share the
same native write/finalization behavior and are not different I/O ablations.

Inference settings now reject unknown keys and require a complete managed launch
for `serving_sim`. Remove unused `evidence.idle_reclaim_costs` and
`mechanisms.runtime.pressure_control.amortization_factor`; the context-first
policy never used them. Select the result root with `--output-root` when preparing,
instead of `measurement.output`. Put Tool network access only in baseline
`environment.sandbox.allow_internet_access`, not each case's template.
Remove a conflicting `CLAWBOX_WORKER_NODE` from machine.env; baseline
`environment.resources.target_node` is the node actually checked and used.
Replace hidden `qualification_max_parallel_sessions` with workload
`submission.max_active_sessions`, or `qualify --concurrency` for a smoke.
These edits need a new run ID, but do not by themselves need host apply, image
rebuild or retraining. Preserve archived configurations and results.
For serving_sim, removing case network fields changes the task identity in the
CPU binding manifest. Edit a copy of the original replay workload (including its
case manifest), then run `experiment prepare-serving-sim` into a new bundle as
shown in the [GPU preparation walkthrough](#connect-the-gpu-serving-simulator).
Use that bundle's new workload/manifest/catalog paths. Do not edit old binding
hashes or overwrite frozen bundles; the recorded responses and times stay intact.

## 1. Check the host

On a host that previously used a separate template RAM cache, check
`bash scripts/clawbox --sudo experiment base-cache status`. If it is active,
stop all VM workloads and preview `bash scripts/clawbox --sudo experiment base-cache cleanup`.
Review the listed files before adding `--apply`. Template sources stay on SSD.
Use a fresh qualification and run ID after cleanup.

Use Paper12 with a fresh qualification and run ID. Its defaults keep
proactive cache reclaim enabled and leave dynamic Tool working-set protection
off. For a separate pressure experiment, set `mechanisms.runtime.memory_protection`
to `true` and verify memory PSI support. This requires no template rebuild or
retraining. Check `runtime_memory_control` in the arm result and
`pressure_control_action` events for actual changes to `memory.low`.
Use the same setting in matched arms. OOM counts come from the experiment
cgroup's hierarchical counters even when protection is disabled.

To diagnose Tool VM CPU scheduling, set
`measurement.tool_host_scheduler_observation: true` in the baseline before the
qualification and run steps below. Use the same setting in all comparison arms.
Inspect `result.prediction_records[].host_vcpu_scheduler` in session-progress
files: require `status: measured`, the expected vCPU thread count and nonnegative
runtime/wait deltas. Missing data is an observation failure, not zero waiting.
This option needs no host apply, template rebuild or retraining; it requires a
new run ID and real-VM qualification. See the [measurement reference](reference.md).

```bash
cd "$HOME/src/ClawBox"
bash scripts/clawbox experiment host check "$HOME/.config/clawbox/host.yaml"
```

After a reboot, follow [host recovery](installation.md#recover-after-reboot).
After changing the host plan, apply it on an idle VM pool and copy the verified identities and resources into the baseline. The editable
plan is `host.yaml`; `host.json` records applied settings. Neither file silently
overrides a baseline during experiment loading.

New `host init` plans propose `cube_api_nofile: 65536` and
`cubelet_tap_init_num: 2560`, enough for the
Runtime and Tool VMs of 1280 simultaneously live sessions. Set this target to
at least twice your planned live session count for larger runs. Creating TAP
devices ahead of arrivals moves network preparation out of VM creation; it
increases service startup time. Existing YAML files and imported profiles keep
their settings; `null` leaves Cube's target unchanged. Apply a changed target
on an idle host before launching a new run ID. No image rebuild or retraining
is required.

New host plans also propose `cubelet_numa_policy: local`. This sets systemd
`NUMAPolicy=local` for Cubelet and its future VM processes. Allocations still
follow each VM's cpuset; explicit borrow/return migrations and the WARM tmpfs
policy remain effective. The explicit task policy prevents Linux automatic
NUMA fault balancing from repeatedly migrating pages shared by many VMs.
It leaves the host-wide NUMA balancing switch and unrelated services unchanged.
The Cubelet placement patch must use ClawBox's requested NUMA node for both
the native cgroup pool and VM CPU affinity. A host built with the older patch
can fail VM creation with `set NUMA-node CPU affinity: Invalid argument` when
Cube selects a node outside the experiment CPU pool. Update Cubelet on an idle
host, then qualify a new run; Tool/Runtime templates do not need rebuilding.
For an existing host, add `cubelet_numa_policy: local` to a copy of its reviewed
host plan, then:

```bash
bash scripts/clawbox experiment host check "$HOME/.config/clawbox/host.yaml"
# Run only after the current experiment finishes and the VM pool is idle.
bash scripts/clawbox experiment host apply "$HOME/.config/clawbox/host.yaml" --profile "$HOME/.config/clawbox/host.json"
```

Apply restarts Cubelet/egress when necessary and verifies the running Cubelet's
policy. Launch with this host plan and a new run ID; record this setting as a
host-policy change when comparing against the creation baseline. No template
rebuild or retraining is needed. `default` restores the kernel default task
policy; `null` leaves the service unchanged. Imported profiles retain their
saved value. This requires systemd with `NUMAPolicy` support and Linux NUMA.

For high-concurrency lifecycle runs, set
`cube_master_db_timeout_seconds: 30` in the reviewed host plan when the
CubeMaster journal shows MySQL read/write operations crossing its default
5-second timeout. Run `host check`, then `host apply` while the Cube VM pool is
idle. Apply backs up `conf.yaml`, changes only the read/write timeouts, restarts
CubeMaster when needed, and records the value in `host.json`. This prevents an
already completed pause or restore metadata update from being reported as an
invalid connection; it does not make slow SQL faster or change experiment CPU,
memory, workload, templates, or replay timing. Use a new run ID; no image
rebuild or predictor retraining is required.

For subsequent kunpeng runs, retain the verified creation environment: official
host kernel `6.6.0-145.1.28.165.oe2403sp1.aarch64`, the patched CubeSandbox IRQ
route batching and requested legacy IRQFD activation, compatible registered
templates, and [CubeAPI's open-file limit](#set-cubeapis-open-file-limit) of at
least 65536. Keep its display-off boot settings host-specific. CPU/memory
budgets, workload, and policies remain experiment choices.

Before timing arrivals, require the intended TAP count to be **Ready and
unowned**, as reported by Cubelet's local `/v1/network/taps` endpoint on port
9998. Setting `cubelet_tap_init_num` or completing `host apply` alone does not
prove this prewarming has finished. Keep preparation outside the timed run.
After a host-kernel change, verify snapshot compatibility; register replacement
templates from the same immutable images if required, retain old templates,
and refresh the workload's template mapping and sharing evidence. Do not replace
task-specific templates with the host profile's default Tool template.

When upgrading from ClawTune with EdgeKappaKB, first follow
[Runtime predictor and KB refresh](installation.md#refresh-the-runtime-predictor-and-kb).
Use the updated seed, refreshed Runtime template, and a new run ID; old KB
manifests containing EdgeKappa are not supported by the new ClawTune.

### Update the managed snapshot backend

Snapshots now use one block-store policy. On an idle host, prepare the native
source recorded in the selected host configuration, then build and install:

```bash
export CUBE_SOURCE_DIR=/path/to/prepared/CubeSandbox
bash deploy/cubesandbox/prepare-semantic-source.sh --unified-snapshot-only
sudo make -C "$CUBE_SOURCE_DIR" builder-run \
  'BUILDER_CMD=cd /workspace/CubeShim && CARGO_BUILD_JOBS=8 cargo build --release --locked --bin containerd-shim-cube-rs'
sudo bash scripts/build-snapshot-store.sh /usr/local/lib/clawbox
sudo bash scripts/install-incremental-cubesandbox.sh --shim-only \
  "$CUBE_SOURCE_DIR/CubeShim/target/release/containerd-shim-cube-rs" \
  /data/cubelet/root/component_versions/cube-shim/v0.7.0-clawbox-standalone/bin/containerd-shim-cube-rs
```

The last argument must be Cubelet's installed versioned executable. Replacing
only a similarly named binary in `/usr/local/bin` does not update running VMs.
The installer checks for live VMs and reports a backup and rollback command.
When building a template with a new device, also update the default Shim on
PATH and the service copy. The lifecycle installer updates all three paths;
using only the versioned restore binary leaves template cold boot unchanged.
No kernel or guest-template rebuild, predictor retraining, or Cubelet restart
is needed for this Shim/library update. Mount/NUMA changes still need host apply.
Keep the shared tmpfs and SSD roots configured; normal file page cache elsewhere
on the host is unchanged. Update the host YAML field to `snapshot_store_library`.

After changing the host storage setup, run the [incremental storage probe](installation.md)
and qualify the managed store with a new run ID. Delete `execution.snapshot_page_management`
even when its value is `null`. Configure access sampling and the hot-page
budget in `environment.resources.managed_snapshot`. Remove
`snapshot_compression_binary`, whole-snapshot promotion and separate base-cache
settings. Set `snapshot_compression: block-zstd`, checkpoint `storage: tiered`
and `residency: next-use`. Run the ordinary validate, qualify and launch commands
below; the qualifier checks actual managed mappings and two RAM generations.

## 2. Run a smoke experiment

An experiment has two editable inputs. The **baseline** owns VM identities,
resources, mechanisms, prediction/evidence, inference and execution controls.
The **workload** owns tasks, assignment, repetitions, arrivals, offered session
counts, active-session limits and validation. Compare methods by changing only
the baseline and keeping the same workload file.

Copy these files without overwriting existing configurations:

```bash
mkdir -p "$HOME/clawbox-specs"
cp -n examples/baselines/neutral.yaml "$HOME/clawbox-specs/baseline.yaml"
cp -n examples/workloads/smoke.yaml "$HOME/clawbox-specs/workload.yaml"
```

Edit the baseline's `environment` using actual registered templates and the
applied `host.json`. The example identities are placeholders. Set the workload's
`tasks.input`, `tasks.cases[].source_reference` and `replay_trace_reference` to
`$HOME/src/ClawBox/examples/traces/smoke.jsonl` expanded to an absolute path.
YAML does not expand shell variables. Alternatively preserve the example's
relative directory layout. Input file paths are relative to their owning YAML;
host storage paths remain explicit absolute Linux paths.

```bash
cd "$HOME/clawbox-specs"
bash "$HOME/src/ClawBox/scripts/clawbox" experiment describe --baseline baseline.yaml --workload workload.yaml
bash "$HOME/src/ClawBox/scripts/clawbox" experiment validate --baseline baseline.yaml --workload workload.yaml --inputs
bash "$HOME/src/ClawBox/scripts/clawbox" --sudo experiment launch --baseline baseline.yaml --workload workload.yaml --run-id smoke-01
bash "$HOME/src/ClawBox/scripts/clawbox" --sudo experiment report smoke-01
```

The smoke creates `/workspace/result.txt` and checks its content. Template shapes
must match registered images; editing YAML does not resize or rebuild them.
The worker installs its current SSH policy shim in each Runtime and compiles it
once with the guest Python interpreter. Updating this shim requires updated
worker code and a new run ID, but no template rebuild, host apply or retraining.
The image build also installs the compiled shim for standalone Runtime use.
The session observer subscribes when an execution hook activates the plugin;
discovery-only registrations do not send previews or heartbeat snapshots.
Deploy plugin changes with `experiment images --role runtime --profile HOST.json`,
then use the registered Runtime template in a new run. No KB retraining is needed.
Host-KB wire validation uses the compiled Draft 2020-12 validator installed by
the project's dependencies (`jsonschema-rs==0.63.2`). When upgrading this path,
update the host Python environment with `scripts/bootstrap-python.sh` using
the matching saved ClawTune/SDK sources (see [installation](installation.md)), and
rebuild the Runtime image; the contracts and KB data do not change.
To check guest prerequisites before the Agent starts, set
`environment.runtime.preflight_command` and/or `environment.sandbox.preflight_command`
in the baseline (a case Tool template may supply its own command). Runtime's
check runs first, then Tool's, each in that VM's configured workspace with
`execution.command_timeout_seconds`. A failed check fails the session and cleans
up both VMs. For example, `preflight_command: 'command -v openclaw'` checks the
Runtime executable. Use a new run ID after editing these checks; no host apply,
image rebuild or retraining is needed. Launch renews older qualification receipts
that did not execute a configured Runtime check.
`launch` uses the existing qualification and worker path. It freezes the complete
resolved settings under the run ID. Repeated launch of the same unchanged run
returns its status or resumes it; changed settings require a new run ID.
For long replay runs, set `execution.arm_timeout_seconds` to the intended overall
deadline. Tool admission HTTP waits inherit that deadline with 60 seconds of
transport allowance (minimum 3600 seconds); ordinary callbacks keep their existing
timeout. `execution.command_timeout_seconds` still starts after admission and is
not consumed by policy queueing. This requires a new run ID, without an image
rebuild, host apply or retraining.

To inspect every default or save a resolved snapshot without launching VMs:

```bash
bash scripts/clawbox experiment schema baseline
bash scripts/clawbox experiment schema workload
bash scripts/clawbox experiment resolve --baseline baseline.yaml --workload workload.yaml --output resolved.yaml
```

Run those checkout-relative commands from the checkout. `resolve` refuses to
overwrite an existing output. The resolved file is execution evidence, not a
third editable input. Compare policies using separate baseline files with the
same workload.

## 3. Select tasks and compare baselines

Use [workload preparation](workloads.md) to import traces or a task manifest.
Set `tasks.source`, `tasks.input`, and optional `tasks.cases` in workload.yaml.
Explicit cases take precedence over loading the manifest. Keep per-task template
identities in `tasks.cases[].sandbox` when tasks need different images. The
baseline's `environment.sandbox` supplies defaults for cases without overrides.

Paper12 places new sessions by load for all four CPU policies. Run
`experiment describe` and check for `load_aware llc=c0 sharing_check=required`.
The saved proof still has to match the Tool templates. Run `validate --inputs`
to check it without creating VMs.

For LLC comparisons, use the same `--llc-policy` value for validation,
qualification, preflight and run. Omitting the flag selects C0. The optional
MPAM policy requires platform support. Its throughput benefit is unproven.

From the repository root on the prepared host:

```bash
policy=c0  # c0, c2, b, or mpam
preset=configs/experiments/full1280/paper12
bash scripts/clawbox experiment validate \
  --baseline "$preset/baseline.yaml" --llc-policy "$policy" --workload "$preset/workload.yaml" --inputs
bash scripts/clawbox experiment describe \
  --baseline "$preset/baseline.yaml" --llc-policy "$policy" --workload "$preset/workload.yaml" --json
```

Use the [Paper12 commands](#full1280-paper-comparison-on-kunpeng) with
`--llc-policy "$policy"` in the inputs array. Keep the 12 engines, 900-second
window, storage, scheduler observations and other settings identical across arms.
Use a new qualification and run ID for each selection.

Host SMT is enabled for all methods. C2's binding selects one thread per core,
B selects both SMT siblings; C0 and MPAM keep the full assigned CPU pool. B
requires `evidence.prediction_artifact` even with fixed/off memory admission.
Missing duration estimates skip binding; invalid command identity or prediction
artifacts remain errors. C2/B's group capacity limits are not admission queues:
when optimization is unavailable, the Tool runs using ordinary CPU placement.

MPAM requires firmware/kernel support, boot parameter `arm64.mpam`, and a
mounted resctrl filesystem exposing at least 28-way L3 for this preset. Follow
[host recovery](installation.md#recover-after-reboot); enable boot support only
in a coordinated maintenance window. Existing MPAM hosts need no image rebuild,
host apply or retraining for rule changes. Such changes still require a new
baseline identity, run ID and qualification. Keep `conditions.prediction_source: host-live`.
The MPAM settings live under `llc_presets.mpam.mpam_class_policy`. The [option reference](reference.md#tool-call-cpu-placement)
lists thresholds and units. ClawTune supplies duration and quality-gated PMU
predictions. Cold or weak evidence keeps full width. No extra predictor is trained.

Check `mpam_placement` events in sequence. An `assign` with
`reason: pending_confirmation` runs at full width. A `predictive_decision` with
`reason: predicted_reuse` identifies the peer, remaining overlap and limit.
Use `switch` events to confirm membership changes and measure switching time.
A call ending before confirmation has no decision. A run with zero restrictions
cannot demonstrate a cache allocation benefit.

For custom research settings see the
[CPU/LLC option reference](reference.md#tool-call-cpu-placement). Editing those
settings defines a new custom version, not the retained C2/B/MPAM policy.

For predicted memory admission set `mechanisms.admission.tool: predicted` and
provide an independently validated prediction artifact. For fixed admission set
`static_tool_memory_mib` in the same admission group to an explicitly calibrated
MiB value above `small_tool_admission_bypass_mib`. To compare a fixed 4 MiB
budget with predicted growth, set the bypass to 0 in both arms. Keep the
same non-command budget in both. The reference
contains [prediction options](reference.md#prediction-and-evidence); training
uses `experiment train --help` and requires separate training evidence.

Use `mechanisms.checkpoint.residency: next-use` and `storage: tiered`.
For GPU forecasts use `inference.backend: serving_sim` and idle reclaim
`wait` or `gpu`. The separate `idle_reclaim.order` selects victims.
Both Tool-only and pair scope are supported. Set `mechanisms.restore.prewarm: eta`
to enable predictive restore. The default `off` leaves restore reactive.
Without `restore.timing`, set a fixed lead in `prewarm_lead_seconds` (default
2 seconds). With timing enabled, the dispatcher uses the estimated queue,
restore and readiness times plus the safety margin. Native snapshot, WARM
budget and measured snapshot prerequisites still apply.
See [option relationships](option-relations.md).

Keep `mechanisms.coordination.action_selection: context-first`. Tool admission
and active Tool progress first try to borrow shared memory for that Tool, then
may checkpoint one safe idle model-wait Session. Periodic/model-wait pressure
uses the reverse order. Global memory pressure requires reclaim. Moving pages
between nodes cannot reduce the global charge. A blocked live loan can trigger
checkpoint of an eligible borrower if local reclaim cannot help. Active
requesters are excluded from checkpoint fallback. Changing either residency or
coordination policy requires a new run ID, but no image rebuild or retraining.

Retain the verified kunpeng creation environment unless studying a component of
it. The historical creation reference is provenance, not a loadable new input.
Transcribe its verified environment and selected mechanism values into a baseline;
do not overwrite that reference or regenerate its templates merely for this change.

## 4. Set arrival and execution limits

Dependency installation has no separate concurrency cap. Do not copy
`execution.dependency_install_concurrency` from historical experiments: the
current schema rejects it. Future LLC comparisons keep this unrestricted and
retain the workload's declared session concurrency, arrivals and resource
budgets. A CPU/cache optimization without an eligible placement uses the ordinary
policy; it must not queue tools solely to obtain an optimization slot.

To publish ClawTune prediction and Session signals to an existing receiver,
first [refresh the pinned Runtime predictor](installation.md#refresh-the-runtime-predictor-and-kb).
Then add this group to baseline `execution`, replacing the example address with
an HTTP(S) receiver reachable from the Runtime VMs:

```yaml
execution:
  clawtune_signals:
    admission_eta: true
    endpoint: http://192.0.2.10:9000/v1/signals
    token_env: CLAWBOX_SIGNAL_RECEIVER_TOKEN
    tool_events: true
    queue_size: 1024
    timeout_seconds: 1.0
    gpu_scheduler_bridge: false
    runtime_session_signals: false
    finishing_lead_seconds: 5.0
    progress_min_interval_seconds: 1.0
    progress_min_delta_seconds: 0.5
```

Set the named token environment variable in the shell running the experiment;
omit `token_env` if the receiver requires no credential. The secret is passed
to Runtime VMs and is not written into the frozen experiment configuration.
ClawBox permits the configured receiver destination in Runtime network rules.
Run the normal `experiment validate --baseline baseline.yaml --workload workload.yaml --inputs`,
qualification and launch sequence with a new run ID. Changing only signal
settings needs no host apply, image rebuild or retraining after the updated
Runtime is installed. An unset endpoint disables external publication.

For a CPU-to-GPU collaboration experiment, leave `endpoint: null` and set
`gpu_scheduler_bridge: true`. This enables command-native Tool progress only for supported
`curl`, `wget`, `pytest`, `ninja`/`cmake --build`, `rsync --info=progress2`, and
restricted `ffmpeg` commands. The bridge requires host-live prediction,
`serving_sim`, and either `joint-kv` with ThunderAgent or Continuum or `cpu-kv` with ThunderAgent. It is mutually exclusive
with an external signal receiver. `finishing_lead_seconds` controls the positive
remaining-time crossing that emits `tool.finishing`; progress is forwarded when
its due time changes by `progress_min_delta_seconds` or the minimum interval has
elapsed. Use a new run ID and deploy the current ToolBridge with the
[startup overlay](workloads.md#apply-a-small-collector-repair-at-tool-startup)
or a rebuilt Tool image. Qualification rejects older bridges that can report start/end
events but cannot supervise command-native progress. Keep
`runtime_session_signals: false` for large-concurrency runs: historical Tool
prediction plus exact start/end and supported Tool progress remain enabled,
without one high-rate Session stream per Runtime VM. Set it to `true` only when
the experiment explicitly studies Runtime Session forecasts; that change needs
a new run ID but no image rebuild.

The GPU bridge enables pytest ETA smoothing by default. For a control run
with the same workload, set `execution.clawtune_signals.pytest_eta_smoothing`
to `false` in a copy of the bridge baseline. Validate and
qualify the changed baseline and use a new run ID. This host-side change needs
no host apply, image rebuild or retraining. The bridge forwards the first
pytest estimate unchanged, then takes the geometric mean of the current
estimate and the last forwarded estimate for that execution. Both
`tool.progress` and the one-time `tool.finishing` use the result. Compare
their remaining seconds with the matching `tool.finished` time. The raw
deadline still controls forwarding frequency.

With smoothing enabled, `extend_pytest_eta` allows up to 10 seconds of
validity for early, long-running pytest estimates. The raw and smoothed
remaining times must both reach 15 seconds, cover 10 seconds plus the pause
horizon, and equal or exceed the time since the first forwarded progress.
The original delivery deadline still applies. A new progress report or
completion supersedes the forecast. Compare `max_delivery_s` and
`valid_for_s` in the GPU signal log to check which estimates were extended.

For `cpu-kv` runs with the GPU bridge, all scheduler information and
historical duration predictions, an agent `exec` can get one extra
`handoff.forecast`. With native pause ranking, commands with a progress
adapter get a single check at the later of 10 seconds and the predicted
median, measured from execution start. If no progress has arrived, the
bridge signals a provisional 10 seconds remaining for up to 5 seconds.
The first actual progress report replaces it.

Without an adapter, native pause ranking allows long forecasts to be
revised at the median using P90. Reservation lending allows a public
ToolKB fallback to be revised after 10 seconds using the mean remaining
duration of longer public samples. These revisions normally last 5 seconds.
With `extend_exec_eta`, they can last up to 10 seconds when the expected
return is sufficiently far away. No second message is sent.

All three checks require the tool to be running in the same turn, no
previous progress and a remaining estimate above the pause horizon.
Check the `silent_exec_eta`, `conditional_exec_eta` and `p90_exec_eta`
events. Late callbacks consume the elapsed part of the validity window.

To compare against the previous bridge, set `silent_exec_eta`,
`extend_exec_eta` and `extend_pytest_eta` to `false` under
`execution.clawtune_signals`. To also disable the older revisions and
smoothing, set `conditional_exec_eta`, `p90_exec_eta` and
`pytest_eta_smoothing` to `false`. Use the matching bundled simulator.
Validate, qualify and use a fresh run ID. No host apply, image rebuild
or retraining is needed.

The trusted supervisor is transparent to clause learning. Whole-call cgroup and
PMU totals still include the supervisor, while exact clause mapping selects the
single `/bin/sh -c <payload>` subtree and excludes only the observer process.
Missing or ambiguous process boundaries fail closed instead of updating the
online clause KB. This mapping is performed once during post-exit collector
analysis rather than on the Tool execution hot path.

For supervised commands the Tool guest needs a ClawTune collector that accepts
`mapping_command` and `transparent_supervisor`. The pinned host predictor alone
does not provide this guest capability. Package the matching sidecar with
`scripts/clawbox-guest-collector.py` and the current ToolBridge in the Tool image
or a [startup overlay](workloads.md#apply-a-small-collector-repair-at-tool-startup).
Qualify the changed guest and check `online_learning_valid` in the run summary.
A first-call smoke may never invoke a supported command. Run the
[paired VM progress probe](installation.md#verify-tool-progress-in-a-vm-pair)
to check supervised commands before using the bridge for comparisons.

`admission_eta` (default `true`) includes host admission waiting in Session ETA
for host-live shell tools. Install the updated Runtime adapter and a Tool image
whose bridge supports execution progress events; qualification checks this and
reports when an image rebuild is needed. It records policy HTTP arrival through
the Tool bridge's execution-start notification, including worker queueing,
memory/CPU admission, VM restoration and SSH startup.
Only after that boundary does it subtract elapsed execution time from the KB
duration. The start notification follows guest payload release, so its delivery
latency remains a timing error; it is not a synchronized guest timestamp.

Waiting estimates learn online within the current host policy domain, comparing
queue depth/age, active workload, measured memory pressure, requested memory,
and restoration. Ongoing waits count as censored observations;
they are not zero-duration successes. At least three comparable completed waits
are required. Cold starts, unseen requests, changed conditions and expired
evidence produce `remaining_ms: null`, not a zero wait. The adapter refreshes
once per second and expires host evidence after two seconds. It does not assume
that finishing a command frees the VM's memory. Tools allowed to return a
background handle also have unknown Session ETA: process duration is not their
logical return time. No KB retraining or host apply
is required; use a new run ID. Setting `admission_eta: false` disables this host
correction and uses upstream ClawTune's execution-only estimate.

The receiver must accept `clawtune.signal.v1`; see
[ClawTune's signal contract and receiver rules](https://github.com/w20chen/ClawTune/blob/main/docs/signals.md).
Session previews query LatticeKB then ToolKB without reserving an execution
or learning a sample. Formal tool decisions retain all three independent model
branches. Cube's SSH execution path supplies logical tool/model lifecycle and
Session observations; it does not supply ClawTune managed-launcher process
progress or fabricate `execution.finishing_soon`. Host-live non-shell calls
have explicit unavailable predictions. Signals are best effort, and Session
forecasts may be null; they do not automatically enable a GPU or KV scheduling
policy. Existing serving_sim lifecycle signals keep their separate meaning.

Host-live learning applies the host's current label policy to the collector's
measurements and quality flags. Tagged imputed zeros are reconsidered; measured
zeros are retained. Collector provenance is kept in the observation journal,
while the committed payload records the host-derived provenance. Updating this
host label policy requires updated host code, qualification and a new run ID;
it does not require rebuilding templates or retraining the seed.

Session snapshots also carry direct active children and the parent wait set after
`sessions_yield`. One-shot completion delivery is `any`; uncertain thread-bound
delivery remains `unknown`. ClawBox preserves the logical Session, Session key,
Agent, run and tool-call identities through Tool admission and result artifacts,
so a CPU policy can use these facts without changing ClawTune. The current
serving_sim request still belongs to the physical ClawBox pair: OpenClaw does not
put a trustworthy logical Session identifier on the model HTTP request, so
ClawBox does not infer a Subagent GPU identity from arrival order.

For native OpenClaw subagents, merge the following into the baseline, retaining
your reviewed host/template configuration, API endpoint/model and validated KB seed:

```yaml
agent:
  driver: openclaw
  subagents: true
  subagent_max_concurrent: 8
  subagent_max_spawn_depth: 1
inference:
  backend: api
  configuration:
    qualification_case_limit: 1
conditions:
  prediction_source: host-live
mechanisms:
  idle_reclaim:
    scope: tool
```

Use the existing `experiment qualify` and `experiment run` commands below with
a new run ID. API qualification executes the selected complete live tasks and
uses provider credentials; choose a small representative case that actually
spawns children. Replay and serving_sim inputs describe one recorded trajectory
and cannot enable this option. Refresh the Runtime predictor/plugin and host
ClawBox together before qualification; no KB retraining or host apply is needed.

This starts OpenClaw's native Gateway inside the same Runtime VM; the ordinary
default remains embedded `--local`. Parent and child Sessions share the VM pair
and Tool workspace, but retain independent call identities and forecasts. The
Runtime stays resident; Tool admission and idle reclamation still apply. A child
Session's next-LLM ETA is not its completion time or the parent's resume time.
The driver waits for child cleanup and all observed Sessions to finish before
destroying the pair. `final-answer.json` contains `initial_root_response` and
`shared_sessions`; later parent replies remain in the collected Runtime traces.
Completion timing includes a five-second stable-idle check and polling/transport.
The result does not by itself prove that the model chose to spawn children.

`submission.concurrency_levels` specifies the number of **offered sessions**, not guaranteed
simultaneous residency. Each offered root session needs two VMs; its subagents
share that pair and do not add offered sessions. Memory budgets, placement,
and creation limits determine how many can run at once.

Poisson arrivals are the default. The expected arrival window is twice the
median selected trace duration after replay time scaling. Set
`submission.poisson_arrival_window_seconds` for a fixed expected window, or choose
`submission.arrival_schedule: burst` or `fixed_stagger` with
`submission.stagger_interval_seconds`.
Identical cases, concurrency, repetition, and seed produce the same arrival
sequence across policy arms. The realized Poisson window differs from its
expectation.
An explicit window does not require a replay trace or recorded-duration metadata;
use it for live API tasks without recordings. Only automatic window sizing reads
recorded durations. A single session (or one grouped arrival) starts at zero and
needs no duration input. Changing arrival settings requires a new run ID, not
host apply, image rebuilding or retraining.

For a target rate of `lambda` sessions/second and `N > 1` sessions, use an
expected window of `(N - 1) / lambda` seconds. Set the arm timeout beyond arrival
and execution time. The default arm timeout is 3600 seconds.

For a corpus scan, set `tasks.session_assignment: unique`, set
`submission.concurrency_levels` to the number of cases, and set
`submission.max_active_sessions: 32` to run at most 32 live VM pairs at once.
Every case still executes; completion releases a slot for the next case.
Set `inference.configuration.time_scale: 0` to skip recorded model waits while
preserving Tool commands. This is an accelerated workload profile, not an
end-to-end Agent latency comparison. These settings require a new run ID,
but no host apply, image rebuild, or retraining.

For simultaneous independent rollouts of each base case, use
`tasks.session_assignment: grouped` and `tasks.rollouts_per_case: 16`.
An ordered manifest of 80 cases requires `submission.concurrency_levels: [1280]`.
Session indices 0–15 use the first case, 16–31 the second, and so on; each
session creates its own Runtime/Tool pair and replays that case's original trace.
Set `submission.arrival_schedule: normal`, `submission.normal_arrival_std_seconds: 60`
and a fixed `submission.random_seed` to draw 80 normally distributed group arrivals,
sort them, and shift the earliest to zero. All 16 sessions in a group are offered
at exactly the same instant. Freeze the resulting 1280 offsets in
`submission.session_arrival_offsets_seconds` for comparisons across policies.
Preserve `inference.configuration.time_scale: 1.0` for original model delays.
For uncapped offered sessions, keep `submission.max_active_sessions: null` and
`mechanisms.placement.session_cpu_slots: []`; ordinary CPU/memory admission still
controls when a VM can become runnable. Grouping adds no active-group limit.
Qualification uses one rollout per case and does not establish 1280-session
performance. Use a new run ID and qualification after changing the grouping or
arrival inputs; these changes do not require host apply, image rebuild or retraining.

To keep concurrent traces on disjoint cores, set
`mechanisms.placement.session_cpu_slots` to a list such as
`[{node_id: node0, cpus: "0,2,4,6"}, {node_id: node1, cpus: "80,82,84,86"}]`.
Use CPU IDs verified from your host's `thread_siblings_list` and
`cluster_cpus_list`; these example IDs are not portable. A slot is leased for
the entire trace, and both Runtime and Tool vCPU threads use its mask. With
two slots, at most two traces run; the next trace takes whichever slot finishes.
Use managed resident C0 `round_robin` placement. Configure enough slots for the
desired concurrency and keep `submission.max_active_sessions` at or below that
count. Separate CPU clusters can still share the outer L3 cache. Use a new run
ID and qualification; apply the host configuration first if adding allowed
CPU/NUMA pools. Images and trained models do not need rebuilding.

For an LS/BE CPU QoS comparison, label each workload case with
`qos_class: ls` or `qos_class: be`, including cases supplied through a manifest.
Keep unique case IDs, trace inputs, VM resources, CPU pools, and memory policies
fixed. Compare `mechanisms.placement.cpu_qos_policy: "off"`, `idle`, and
`idle_core` in separate baseline files. Keep `tool_call_cpu_policy: c0` while isolating this
effect. The allowed CPU pool must include SMT siblings for an SMT-interference
experiment.

`idle` lowers BE Runtime and Tool host vCPU threads to `SCHED_IDLE`.
`idle_core` additionally gives LS and BE different Linux core-scheduling
cookies; all host vCPU threads in one class share its cookie. The worker
verifies these settings after VM creation and restore. Run with `--sudo`,
managed placement, and the configured experiment cgroup. `idle_core` requires
a host kernel built with `CONFIG_SCHED_CORE=y` and working `PR_SCHED_CORE`;
unsupported hosts fail rather than substituting static CPU partitions. If a
kernel change is needed, reboot and complete [host recovery](installation.md#recover-after-reboot)
before qualification.

VMs in separate CPU cgroups are also scheduled according to their group weights.
Lowering only BE vCPU thread priority does not lower the whole VM group's weight.
To compare group-level background scheduling, set
`mechanisms.placement.cpu_qos_group_idle: true` together with `idle` or
`idle_core`. This also marks
BE Runtime and Tool VM cgroups as idle, including their helper threads, and
verifies the setting after creation and restore. It requires writable
`cpu.idle` files under the configured cgroup v2 CPU controller. The default
is `false`; keep this setting fixed across the arms of a comparison, or label
its change as a separate ablation. Use a new run ID and qualification; no
host apply, image rebuild, or retraining is needed if the CPU controller is
already enabled. Cleanup restores the original group settings.
Policy verification reads `cpu.idle`; the reported `cpu.weight` is diagnostic
and can differ between kernels (for example, 0 or 1 for an idle group).
Optional memory protection operates independently of LS/BE CPU scheduling.

Prepare a separate no-BE reference containing the same LS cases. Set
`submission.session_arrival_offsets_seconds` to the frozen offered-arrival
offsets, in seconds from arm start. The list must be nondecreasing and contain
one entry per offered session, with one configured concurrency level. For the
no-BE reference, retain each LS case's original offset when removing BE cases;
do not regenerate Poisson arrivals for the smaller session count. Launch each
configuration through the validation and launch commands below with a new run
ID and qualification. These changes need no image rebuild or retraining;
host apply is needed only if the allowed CPU/NUMA pools change.

Calibrate background-load levels from `cpu_qos_usage.classes.be` in the memory
events, using complete intervals with no new or departing threads. Its load
fraction uses the configured logical CPU pool as the denominator and covers
Runtime and Tool vCPUs only. Keep the offered BE workload fixed across compared
policies and report the resulting measured load separately; an offered level
does not establish the actual CPU utilization under `SCHED_IDLE` or core scheduling.

After collecting the runs, analyze the no-BE arm first, then each mixed arm
(`RUN_ROOT` is the collected run directory; select `--arm-id` if it contains
multiple arms):

```bash
python3 scripts/analyze_cpu_qos.py BASE_RUN_ROOT --output baseline-analysis.json
python3 scripts/analyze_cpu_qos.py MIXED_RUN_ROOT \
  --baseline-json baseline-analysis.json --slo-multiplier 1.20 \
  --timeseries-bin-seconds 10 --timeseries-csv qos-timeseries.csv \
  --output qos-analysis.json
```

This checks LS Tool execution p95 against 1.20 times its no-BE reference and
reports Tool steps/s plus completed, failed, and incomplete task counts for LS,
BE, and LS+BE using the same window. Completed steps require a successful or
exactly matched expected Tool outcome; a completed step does not make its task
complete. Final validated-session step rates and useful session throughput are
also retained. Host admission-to-completion latency is reported separately.

The same analysis command works while an arm is running: it reads the frozen
specification, existing events, and session progress, marks the report incomplete,
and stops at the last observed timestamp. It does not declare the SLO satisfied
before completion. CSV rows contain 10-second intervals and cumulative task
counts; a shorter final interval is marked explicitly. Inspect failures and
arrival matching alongside p95; a finite batch does not establish steady-state
capacity. See the [analysis options](reference.md#cpu-qos-analysis) to select
an explicit measurement window or supply a frozen cohort mapping.

For a time-bounded study, record the last `session_dispatched` event's
`wall_time_ns / 1e9` as `SUBMITTED_AT`, choose `CUTOFF_AT = SUBMITTED_AT + 1200`,
and run `clawbox experiment abort RUN_ID` at that deadline. After cleanup,
analyze the retained evidence with `--observation-start-unix-s SUBMITTED_AT
--observation-end-unix-s CUTOFF_AT`. These are analysis timestamps; neither
option changes replay timing. Compare `observed_tool_steps_per_second`,
`completed_tasks_in_window`, and `observed_window_execution` across classes,
alongside nonzero exits, incomplete tasks, and timing coverage. Use the same
window rule for the no-BE reference and every policy, and label partial-run SLO
comparisons as observations rather than completed-trace guarantees.

The [current MPAM selection](../archive/experiments/llc/MPAM_SELECTION.md)
keeps C0 CPU placement. It restricts allocation for a single Tool VM per LLC
only while a predicted beneficiary remains active. Archived capacity measurements
do not update ClawTune or change the MPAM preset.

`execution.sandbox_create_concurrency` defaults to 8 VM pairs. Preparation and
actual creation have separate limits of this size, so waiting for memory does
not occupy an actual-create slot. Tool calls have no corresponding global
single-worker limit. See [execution options](reference.md#execution) for Cube
request, lifecycle-transfer and Runtime readiness limits.

For a pressure run that has a large preparation queue while CPU is already
saturated, reduce offered `submission.concurrency_levels` first and keep arrival policy
unchanged so only one workload dimension changes. If WARM is underused because
borrowed VMs are charged at their configured maxima, enable bounded resident
accounting in the generated YAML:

```yaml
mechanisms:
  shared_memory:
    shared_memory_resident_headroom_mib: 8192
  checkpoint:
    storage: tiered
```

The 8192 MiB value is a starting safety reserve, not measured usage. The
controller uses one aggregate shared-NUMA sample, keeps a full-VM reservation
during each rebind, and spills eligible WARM generations to COLD when observed
growth consumes the reserve. Use a new run ID. No host apply, image rebuild, or
retraining is required. Confirm the chosen reserve against the run's peak WARM
growth between samples before reducing it further.

After checkpoint destroys a borrowed VM, its configured borrow reservation is
retired; residual shared cache stays in the aggregate memory charge. Restore
verifies the new VM's LOCAL placement. Deploy the updated worker with a new run
ID for this behavior; no host apply or guest image rebuild is required.

Keep `execution.control_timing_details: false` for normal throughput runs.
Required traces, errors, resource measurements, and compact timings remain
enabled; expensive diagnostic detail is opt-in.
Compact `tool_admission_timing`, `session_placement_timing`, and
`model_response_timing` events retain `resource_queue_wait_seconds` and
`resource_queue_intervals` (host Unix seconds), including Runtime restore
admission after model generation. These intervals exclude accounting-lock
reacquisition. Attribute their union to Queue; do not classify the whole
admission callback as waiting. Model response timing separately reports
`lifecycle_lock_wait_seconds`, which remains control overhead. This host-only
measurement update needs a new run ID but no image or template rebuild.
For progress acknowledgement delays, join `policy_http_timing` events with the
ToolBridge log's `progress_timings` by session/execution ID and phase. Host
events cover admission, progress and completion boundaries, separating
request-body reception, callback queueing, the full callback,
and response readiness. Guest attempts record connection acquisition, request
write, first response byte and total duration, including retries. These compact
timings remain enabled without detailed tracing. Updated Tool images and a new
run ID are needed for guest timings; host timings only need updated worker code
and a new run ID. Neither requires retraining or host apply.

Each ToolBridge execution record also reports `pmu_finish_seconds`,
`collector_drain_seconds`, `resource_collect_seconds`,
`collector_finish_seconds`, `resource_artifact_seconds`, `kb_post_seconds`, and
`post_command_seconds` when the corresponding stage runs. Values are seconds.
The command prefix is split into `process_start_seconds`,
`shell_ready_seconds`, `cgroup_setup_seconds`, `resource_start_seconds`,
`pmu_begin_seconds`, `collector_begin_seconds`, and `pre_command_seconds`;
`payload_window_seconds` covers gate release through authoritative process exit.
`post_command_seconds` spans payload exit through synchronous telemetry and KB
finalization; the individual fields split that interval. ToolBridge log
persistence, SSH `exit-status`, channel close, and Runtime reap occur afterward
and are therefore not included. These fields require an updated Tool image and
a new run ID, but no host apply or retraining.

To compare Tool collector finalization delays, set the baseline field
`execution.guest_collector_drain_ms` to `1` (the default) or `50` (the former
fixed delay). The unit is
milliseconds. Existing Tool templates that support this environment setting
accept positive values, so testing `1` does not require rebuilding the templates.
`0` removes the outer wait completely, but requires a ToolBridge whose
`--self-test` reports `collector_drain_zero: true`; older binaries reject zero.
The installed collector's own finalization and integrity checks remain active.
The current ClawTune collector uses a completed ring-poll generation as its
drain barrier, with the former 30 ms wait retained only as an upper bound. This
removes an unconditional post-command sleep without relaxing event-loss or
eligibility checks. Deploying that collector change requires rebuilding and
qualifying the selected Tool image; Runtime images, host apply, and retraining
are unchanged.
Use the same workload and templates with a different run ID for each value,
then run the usual `experiment validate --inputs` and `experiment launch`
commands with `--baseline` and `--workload`. Launch qualifies the selected delay.
Compare post-command return time and telemetry completeness, including short
commands and several active sessions. No host apply or retraining is required.
If you need zero with an older Tool image, rebuild the selected Tool image with
`clawbox experiment images --profile HOST_PROFILE --role sandbox`; Runtime
images are unchanged. To avoid rebuilding a collection of workload templates,
use a validated positive delay such as `1` instead.

Normal Full experiments should also keep the content and Runtime-log defaults:

```yaml
execution:
  runtime_trace_content_retention: failures
  runtime_log_retention: failures
  retain_standalone_pmu_artifacts: false
  retain_tool_resource_timelines: false
  prediction_record_detail: compact
  memory_log_interval_seconds: 10
```

This retains structured span identities, scheduling/admission evidence,
cgroup-resource evidence with embedded PMU data, replay-completeness fields,
failed/timeout Tool output, 10-second host resource/queue trends, prediction
values/errors/coverage/provenance, and compact host-KB client timing. It omits raw hook
payloads, complete successful LLM and Tool bodies, duplicate standalone PMU
JSON, per-poll Tool timelines, repeated full prediction models/commands, and
full logs from successful Runtime sessions. The internal 0.2-second sampler
still drives peaks, scheduling, watermarks, and simulator feedback. Agent failure, replay
invalidity, or a failed Tool call retains the full Runtime logs automatically.
For a directed full audit, set both retention fields to `all`,
`retain_tool_resource_timelines: true`, and `prediction_record_detail: all`.
Changing these
settings requires a new run ID, but no host apply, image rebuild, or retraining;
rebuild the Runtime package/template only when its packaged ClawTune source was
changed.

Keep `execution.model_request_content_retention: failures` for normal runs.
The Model Gateway still uses complete requests and responses in memory, while
successful result records retain only fingerprints, replay indices, timing,
status, retry, admission, and delivery evidence. Set it to `all` only when an
exact successful conversation audit is required. Replay rejections and failed
requests retain their exact diagnostic content in either mode. Changing this
field requires a new run ID, but no host apply, image rebuild, or retraining.

### Managed snapshot placement and hot pages

Original templates retain their existing mappings and Linux page-cache sharing.
Only new private checkpoint increments enter the store, using checksummed 64 KiB
blocks and existing incremental lineage. Idle snapshots use shared raw/compressed
memory, bounded local compressed memory, or SSD. Pressure moves eligible idle
snapshots down the tiers; running VM pages are never reclaimed and live readers
pin their backing.

Cube's durable native increment is the checkpoint completion boundary. The store
may compress and publish its private layers on one bounded background worker.
When native checkpoints overlap, the worker yields before each batch of up
to 1 MiB of reads. It resumes immediately when the last checkpoint finishes,
or makes limited progress if checkpoints keep arriving. A fresh return forecast
must cover the estimated service time for the allocated private layers. One
additional owner can wait if the forecast also covers the estimated backlog.
The worker checks the latest forecast again before starting that job. The first estimate
uses 64 MiB/s, then the worker learns the 90th percentile of time per byte
from up to 32 completed jobs including foreground stalls. Other increments
remain as durable raw SSD snapshots. Restore and teardown interrupt unpublished
packing at the next block boundary, including when the worker is waiting for a
checkpoint. A commit already publishing its source tag finishes first. Rebuild
the native library with `bash scripts/build-snapshot-store.sh "$PWD/build/direct" direct`,
point `managed_snapshot.library` to the new `libclawbox-snapshot.so` and qualify
before starting a new run. Inspect `snapshot_lineage_encode_cancelled`,
`snapshot_lineage_encode_submitted`, `snapshot_lineage_encode_skipped`,
`snapshot_lineage_encode_ready` and `snapshot_lineage_encode_wait` to distinguish
accepted compaction, raw fallback and residual restore waiting.

Use `python -m scripts.prepare_full1280_ablation` to generate the Paper12
[A–F comparisons](full1280-controls.zh-CN.md) from one source baseline.
A/B/C retain resident sandboxes. D/E/F enable predictive swapping. Each row uses
native scheduling, ThunderAgent and ThunderAgent with CPU feedback in that order.
Use `--variant F --seconds 900` for the full screen. For D/E/F add
`--require-swap-p50` to the audit and inspect `swap.latency_gate` before promotion.
Attributing an effect to compression requires a separate controlled
comparison with identical placement, history and prefetch settings.

Compression writes directly into a reserved memory tier when it fits. A bounded
attempt that runs out of space is discarded before trying the next tier. SSD
fallback remains available when memory cannot hold the object; moving compressed
objects between tiers copies their encoding without recompression. When a new
snapshot needs space, earlier return forecasts can displace later idle snapshots
even below the high watermark. Forecast updates are versioned, expire, and trigger
background placement checks; they never wait for compression. Live VM borrowing
can also reclaim eligible snapshot storage before committing its reservation.

The VM restores selected hot ranges before execution and handles other misses in
native code. Restored pages use local running-memory budgets. There is no Python
page service or shared decoded-page cache. By default, private COLD objects use aligned
`O_DIRECT` I/O. Original templates and ordinary files retain Linux page-cache
sharing. The store adds idle compression, explicit placement and capacity lending;
performance benefits still require measurement.

Bounded background tasks observe Tool accesses. Busy, late and stale samples are
skipped without delaying commands. The last three valid windows select restore
hints; coverage is partial and shared-page attribution conservative. Histories
are separated by a stable Tool category: shell commands use ClawTune's normalized
first non-`cd` command head (for example `exec:pytest` or `exec:git`), while other
operations use their operation name. Exact command hashes are not used because
they make histories too sparse. Selection first uses the VM's category history,
then the last 32 valid observations for the same template and category, and
finally the VM-wide history. A restore whose next Tool is not yet known uses the
VM-wide history.
Each observation ends at Tool completion or after the configured observation
duration following arming. Long Tools therefore release sampling capacity while
still executing. This observes a bounded part of execution; short calls that
finish before arming remain unobserved. Prefetch ranks sampled 4 KiB pages by
access frequency. Since native storage already reads or decodes 64 KiB blocks,
the standard policy copies other authoritative private pages from a selected
block while the same materialization budget permits. Events report predicted
4 KiB pages and these same-block additions separately, so their hit rates can be
judged independently. The sampler batches pagemap reads and keeps only
`access_sample_pages` evenly spaced addresses for physical access tracking.

`snapshot_tool_access` records the normalized category and both same-category
and adjacent-window page overlap. `snapshot_hot_prefetch_planned` records private
coverage and spatial expansion; `snapshot_hot_prefetch_observed` reports hits
only for planned pages present in the bounded address sample, with unobserved
pages reported separately. These fields support comparison between Tool
categories without treating partial sampling as whole-VM accuracy.

For a storage ablation, keep the workload, memory budgets and hot-page hints
fixed. Build two private libraries under distinct absolute directories on the
experiment host. Leave the installed library unchanged.

```bash
bash scripts/build-snapshot-store.sh "$PWD/build/direct" direct
bash scripts/build-snapshot-store.sh "$PWD/build/buffered" buffered
```

In `environment.resources.managed_snapshot`, select `private_storage: raw`,
`raw_restore_io: direct` and the absolute path to the direct build's
`libclawbox-snapshot.so` as `library`. For the cache control, switch
`raw_restore_io` and the library directory to `buffered`. This changes only raw
private reads. Checkpoint publication still discards the written file's cache.
Qualification verifies the observed behavior using real restores.

To also learn the initial private working set of Runtime and Tool VMs, use
the direct build above with `private_storage: raw`, `tool_warm` or `predictive` and set
`restore_fault_history: true` in the same section. The default is false.
Requalify and use a new run ID. No host apply, image build or retraining is
required. Check `restore_fault_sample` for attached layers and observed pages,
then `snapshot_hot_prefetch_planned.restore_fault_pages` for pages selected
on later restores. The planner counts reuse once per restore and storage block,
even when the first fault moves between pages. It verifies the most recent
fault address against the current layer before using that evidence.
With `hot_prefetch_mib: 0`, native fault observation stays enabled when
requested. Tool page sampling, profile learning and prefetch planning are skipped.
This control measures the whole prefetch strategy including sampling. A resident
run also skips Tool page sampling. Check `managed_snapshot_started.tool_access_sampling`
and `snapshot_tool_access` events. For a cold start there is no history.
Prefetch combines available Tool keys with per-role and template fault
history when `restore_fault_history: true`. In that mode Tool page-idle
tracking waits for a restore.
It samples the first valid Tool window per restore, including a cold start
with no hints. Skips due to capacity and discarded windows allow a retry.
Use `snapshot_access_coverage.outside_restore_window` to count windows left
out by this rule. Check `snapshot_hot_prefetch_planned.planning_cpu_s` for
planner thread CPU time and `planning_s` for elapsed time. Requalify with a
new run ID after changing the controller. The sampling change alone needs
no host apply, image rebuild or retraining. To enable native fault traces
on an older library, rebuild the native library
with `bash scripts/build-snapshot-store.sh OUTPUT` in a new directory and point
`managed_snapshot.library` to its `libclawbox-snapshot.so`. The library must
support both raw and packed traces, including the compressed qualification steps.
For a compressed restore check `restore_fault_sample.packed_layers` before
interpreting read savings. Read counters include aligned block payloads, excluding
the index. Zero blocks require no payload read. The two decode counters are
already included in their corresponding service seconds. Report planning,
prefetch and demand service separately from end-to-end restore latency.

For a separate raw Tool placement experiment, use direct reads,
`private_storage: tool_warm` and timed ETA prewarming. A Tool with a fresh
forecast of restore dispatch within `tool_warm_seconds` (default 30)
can write its increment directly to the shared tmpfs. Missing, expired or
distant forecasts and insufficient capacity select SSD. Check `placement_basis`
in the checkpoint's snapshot metrics for the decision source. Runtime
increments stay on SSD. Check `sandbox_paused.lifecycle_timing.tier_to` and
the pool's committed bytes for native WARM placement. The encoder's
`snapshot_storage_usage` excludes raw files. Restored private pages still
consume VM memory. Paper12 enables
`mechanisms.restore.timing.runtime_respect_prewarm` with amortized Runtime.
Qualify each configuration and use a fresh run ID. With an existing tiered
host, these changes need no host apply, template rebuild or retraining.

If `sandbox_restored.materialization_reservation_wait_seconds` dominates
`service_seconds`, test `mechanisms.restore.timing.interleave_restores: true`
in a separate arm. It places new restores between queued Tool requests while
preserving the order of earlier restores. Check Tool wait times and throughput
alongside the restore queue. All memory and transfer limits continue to apply.

To test whether predicted Tool growth causes unnecessary pauses, set
`mechanisms.admission.defer_tool_reclaim: true` in a copy of a baseline with
predicted Tool admission and pressure borrowing. Resident runs may retain
the same Tool progress allowance. Keep the same
restore and storage settings. Requalify and run with a new ID. Count
`tool_admission_recheck` decisions and compare total pauses, throughput and
restore waits. This option needs no host apply, rebuild or retraining.

If new sessions stall during memory pressure while GPU capacity is available,
set `mechanisms.admission.reuse_paused_capacity: true` with idle reclaim enabled.
The default is false. Check `session_placement.after_pause_session` for new
placements, along with GPU queue time and completed Agent tools. More active
sessions can increase GPU contention. With GPU reclaim and Tool-only scope,
compare `sandbox_paused.victim_selection.gap_bytes` with `local_bytes`
and `eligible_bytes` for decisions marked `creation_gap`. These report the
waiting pair's LOCAL deficit, the selected Tool's home-node charge and the sum
over eligible Tools. Confirm a new pair actually starts during the pause.
Requalify and use a new run ID.
No host apply, rebuild or retraining is needed.

Paper12 uses 420/428/500 GiB per node for LOW, HIGH and capacity. The
256 MiB local snapshot allowance leaves 419.75/427.75/499.75 GiB.
HIGH triggers reclamation and pauses new creation until LOW. A blocked
request can trigger earlier reclamation. The 8 GiB gap controls when to
reopen creation. Existing work can use the 72 GiB above HIGH within
physical memory limits. Keep the same watermarks across comparisons.

With `mechanisms.restore.timing` configured, `demand_restore_headroom` defaults
to `true`. Creation and speculative restores use the ordinary limit. An actual
restore can use capacity above HIGH even behind a Tool blocked by its LOCAL
budget. Outstanding claims, operation space, global checks and emergency
floors still apply. The default Tool policy allows one progress claim above
HIGH when no other incremental reservation exists. Omitting the timing block
disables the restore allowance.

When HARD exceeds HIGH, inspect `restore_admission.bypassed_class` for
demand restores passing creation or speculative work. The joint watermark
controller rechecks LOCAL pressure on a wakeup. For a confirmed LOCAL-only
restore deficit it tries eligible idle VMs first and uses WARM borrowing
as fallback. GPU eligibility and the Runtime recheck still apply. For
measured Tool VMs, compare `sandbox_paused.victim_selection` fields
`pressure_scope`, `estimated_bytes`, `in_flight_bytes`, `gap_bytes` and
`checkpoint_seconds` with the actual pause event. A single demand can
trigger several checkpoints within the existing snapshot transfer limit.
The controller accounts for work already in flight when choosing additional
victims. Each admission still checks current memory and outstanding claims.
Inspect `memory_scheduling_decision` and `shared_memory_borrowed` for the
action and measured relief. A reservation alone never credits freed memory.

For a successful pause inspect `sandbox_paused.lifecycle_timing.victim_memory`.
The signed `local_anon_drop_bytes` and `charge_drop_bytes` measure changes
in the VM cgroup from before pause to an empty leaf on the same inode.
Missing or repopulated leaves have no delta. Report coverage separately.
Concurrent activity can also affect node totals. To use the 64 MiB COLD
write batches, rebuild and deploy CubeShim from the updated patch set
using a fresh source directory, then requalify and use a new run ID.
No guest image rebuild or retraining is required.

With the allowance enabled, a smaller demand restore can also pass a larger
demand restore blocked by the local budget. Inspect
`sandbox_restored.restore_admission` for `bypassed_restore_bytes`,
`sleep_s_by_reason`, `pressure_relief_s` and the monotonic timestamps of
queue entry, promotion and grant. The original reservation wait includes
these intervals. Match `snapshot_preparation_dispatch.forecast_sequence`
to the request's simulator observation to inspect the forecast at dispatch.

Inspect `snapshot_preparation_dispatch.estimates` by role. For each node and
VM size, Tool restores now share recent queue times across templates and
storage tiers. The first observation replaces the 4 s Paper12 prior. Compare
`seconds.queue` against `sandbox_restored.materialization_reservation_wait_seconds`
and check `snapshot_response_timing` for readiness before the response.
Keep `runtime_respect_prewarm` off for pressure-driven Runtime checkpointing
when a forecast expires during Tool checkpoint.

For Paper12, group `sandbox_paused` by session and
`victim_selection.claimed_monotonic_s`. If `primary_role` is `runtime`, the
first Runtime save leaves Tool resident. Check `retained_tool_local_bytes`
against `estimated_bytes` and the actual local anonymous bytes released.
The next Tool admission must verify SSH identity again. If `primary_role`
is `tool`, the controller may save both VMs under the same claim. Count
each saved VM once and match restores by session, role and snapshot generation.

For `prewarm: eta` with `mechanisms.restore.timing`, the defaults are
`prewarm_forecast: pressure` and `admission_mode: queued`. Paper12 and its optional
LLC policies select both explicitly. Remove any fixed
`median` or `p25` override from a custom baseline to inherit the new forecast.
The dispatcher uses the earlier P25 forecast only when measured restore
admission waiting exceeds restore service and readiness. Memory pressure alone
keeps the median forecast so that released RAM remains available longer.
Check `prewarm_quantile`, `prewarm_reason`, `queue_median_sum_seconds` and
`restore_seconds` in the dispatch event. Repeated Runtime saves use the same
fresh median return, retaining the additional round-trip amortization check.

For a shared-SSD run, inspect `snapshot_preparation_dispatch.runtime_only` when
several responses are due or the pair does not fit. Runtime can reconnect first.
If the generated response requests a sandbox tool while Tool is still paused,
queued ETA preparation can start its restore as soon as Runtime is resident.
This lets restore overlap relay reconnection and Agent processing. Check
`response_tool_restore_started` and `response_tool_restore_ready` together.
These events occur after generation and do not count as a forecast hit.
When the preparation pool or memory budget is full, normal command admission
restores the VM. Use a fresh run ID and qualification with the same templates.
Count the final `gpu_pair_prewarm_ready` event once per request. Compare
`slack_seconds` for eligibility and `priority_seconds` for dispatch order.
Use a new run ID and qualification for
the worker change. No host apply, image rebuild or retraining is needed.
For a controlled comparison copy the baseline and
change only `prewarm_forecast` to `median` or `p25`. All three modes use the
median for eviction protection and snapshot placement. Keep the same arrivals,
checkpoint settings, headroom and preparation limits. Compare Runtime
readiness at model response, exposed wait and speculative residency. Each
variant needs qualification and a new run ID. No host apply, image rebuild
or retraining is needed.

To compare against the ordinary budget, set
`mechanisms.restore.timing.demand_restore_headroom: false` in a copy of the
Full1280 baseline. Leave interleaving off for this comparison.
Keep the same node capacities, high watermarks, workload and snapshot policy.
Requalify and run with a new ID. Compare queue time, Tool throughput and the
`restore_admission` fields in `sandbox_restored` against the original baseline.
Count `promoted_on_response: true` separately. These requests started as
prewarms but needed demand admission once a model response was ready.
No host apply, rebuild or retraining is needed.

To use the previous VM footprint for restore admission, start with a managed
lazy snapshot baseline with idle reclaim and verified per-VM cgroups. In
`mechanisms.admission`, set `restore_growth_margin_mib: 256` for a 256 MiB
allowance above each VM's pre-checkpoint charge. The default `null` reserves
the full configured capacity. Keep Tool predictions active. With pressure
borrowing and a tiered pool, a positive
`mechanisms.shared_memory.shared_memory_resident_headroom_mib` reserves
additional growth space over observed shared residency while borrowed VMs
are present. For example, 16384 reserves 16 GiB in a 100 GiB pool. Account
for existing external occupancy before choosing this value.

With pressure-aware prewarm, inspect the fixed and dynamic margins in
`session_placement.candidates` and the final check in `creation_admission`.
`last_create_return_headroom_bytes` in each memory sample is the most recent
estimate. A resident VM waiting for a model no longer adds a recovery margin.
Check the estimate against saved and restored charges, outstanding claims,
queue waits, starts and completions. It reserves no physical memory.

For a Paper12 swap run, inspect `sandbox_paused.victim_selection` for
`released_byte_seconds_per_cost`. Compare the requester's measured shortfall
(`gap_bytes`) with `estimated_bytes` and `in_flight_bytes`. Check each actual
release against the next admission sample. Two independent Tools can pause
at once on a node, and admission can proceed after the first one frees enough
memory. For a LOCAL shortfall larger than each sampled Tool, compare
`gap_worker_seconds` with `expected_release_seconds` and the actual time
away. Very short releases may end before the other saves can free enough
memory. Report checkpoint and restore medians separately for the whole run.
The recent service medians only control whether to issue a second pause.

Keep these settings fixed when comparing storage or GPU policies. Reactive
restore can keep `restore.timing.demand_restore_headroom: true` even with
GPU forecasts off. Requalify and run with a new ID. No host apply, rebuild
or retraining is needed. Check restore queue time, VM charges before and
after restore, memory pressure and the number of restores that exceeded
their reservation. A successful admission does not guarantee the working
set will fit after execution resumes.

For the default policy, edit `environment.resources.managed_snapshot`.

```yaml
library: /usr/local/lib/clawbox/libclawbox-snapshot.so
access_sample_every: 8
access_max_windows: 4
access_window_seconds: 0.1
access_sample_pages: 4096
metrics_interval_seconds: 5
placement_interval_seconds: 1
hot_prefetch_mib: 64
local_compressed_mib: 256
local_root: /dev/shm
shared_high: 0.9
shared_low: 0.75
reclaim_mib_per_second: 1024
ssd_restore_mib_per_second: 512
```

MiB fields are capacities; bandwidths are initial estimates, not measurements.
Local compressed capacity is reserved per compute node from VM admission budgets.
Shared snapshots, bounded codec workspace, external occupancy and borrowed VM
memory use one budget. Admission respects pinned data.
Cost estimates use sparse data blocks and actual encoded object sizes, plus
recent measured operation-queue delay, rather than the full guest address space.
Unknown and distant returns start on SSD. Placement checks coalesce forecast
updates at `placement_interval_seconds`; an object is considered for memory when
promotion plus restore reaches its return window. Promotion stays within HIGH.
Check the measured copy time and private bytes read during restores. Large
objects stay on SSD when the estimated read savings cannot repay the copy.

Inspect `snapshot_access_coverage` for observed windows, valid samples, capacity
skips and discarded samples. `snapshot_storage_usage` reports shared/local
allocated backing, SSD allocated and cached bytes, backing retained by active
readers, and workspace reservation. SSD cache is sampled with `mincore` without
reading file contents. These are backing measurements; VM residency is measured
separately by its cgroup. Do not add SSD allocated bytes to DRAM use, or pinned
subtotals to the totals they belong to. `peak_shared_total_bytes` includes managed
shared backing and workspace; it is a ledger/cgroup total, not a measurement of
every host page on that NUMA node. Unrelated cache and kernel memory remain visible
in NUMA physical free-memory observations.

The standard hot-page policy groups observations by ClawTune's normalized Tool
command head, samples the first eligible window of each category, and then uses
the configured interval. For a small trial set `hot_prefetch_mib: 1` and
compare with zero under the same storage and fault history settings. One MiB
allows up to 16 full 64 KiB block reads per restore. The pager processes all
selected ranges from one block together, even when another layer owns a page
in the middle. Compare planning time, planned block bytes, native read bytes,
demand faults and restore latency. Use a new run ID and repeat qualification.

After a run, produce the Tool-category evidence table directly from its immutable
event log:

```bash
python3 scripts/analyze_snapshot_tool_modeling.py \
  /path/to/events/ARM_ID.jsonl \
  --json /path/to/tool-modeling.json \
  --markdown /path/to/tool-modeling.md
```

The report compares reuse with the previous occurrence of the same category and
with an immediately preceding different category, then lists hot-set size,
private-increment coverage, prefetch expansion and sampled hit rate per Tool.
Use the reported pair counts and measurement limits in paper tables; the hit
rate covers only planned pages that were present in the bounded page-idle sample.

Disk-backed encoded private objects require `O_DIRECT` for native packing,
relocation and restore. When background encoding is skipped, the durable raw
private increment is also read through the direct-I/O userfaultfd pager. The
controller calls targeted `POSIX_FADV_DONTNEED` after durable publication to
remove any pages introduced by external inspection. Qualification forces this
raw path and uses non-faulting `mincore` observations before and after full VM
restores; it fails if either raw or encoded COLD data becomes resident. Original
template mappings keep normal shared page-cache behavior. No global
`drop_caches` or host-wide page-cache limit is used.

Memory roots must be tmpfs and the cold root disk backed with `O_DIRECT` support.
Requires 4 KiB host pages, `CONFIG_IDLE_PAGE_TRACKING`, privileged pagemap/userfaultfd, libnuma/libzstd
and explicit local/shared NUMA placement. Install the matching host library and
versioned Shim through the existing build/install workflow, then run
`experiment qualify` before launch. Guest templates, agents and timeouts remain
unchanged. Policy changes require qualification and a new run ID, not image
rebuild or retraining; layout changes require host apply.

After interruption, `experiment abort RUN_ID` cleans this run's increments and
configuration after owned VMs stop. Old converted-template artifacts and unrelated
data are preserved.
The old branching runner, forced checkpoint trials and idle-page reclaim
settings have been removed. Start new runs from the maintained baseline.

### Cross-node resume study

Use an isolated, idle host with two compute nodes,
two local SSD domains and a shared WARM pool. Compare `home`, `load-aware`
and `cost-aware` with the same storage, workload and GPU timing.

For compressed migration set `private_storage: predictive`, `raw_restore_io: direct`,
`restore_fault_history: false`. Keep next-use
forecasts enabled. A short or missing forecast can leave a raw increment
alongside compressed ancestors. This single-host NUMA simulation shares
the object registry. Each SSD owns a separate pack directory. The sender
pins the lineage, stages local DRAM packs on its own SSD and transfers missing
pack blocks and indexes through the existing TCP path. Shared packs stay
in place. The destination rebinds stable IDs to verified local files and
decodes blocks on demand. Local DRAM packs initially land on the destination
SSD. Decision time includes export and staging of these local packs.
Use native restore calibration from the same storage mode. Demand decoding
can continue after resume and has no separate fixed surcharge.

Check `peer_predictive_verified` for both roles and directions after real
VM qualification. In `peer-summary.json`, `private_encoding` covers committed
objects, including index and allocation overhead. Compare `encode_service`
and `encode_wait` under `distributions_seconds`. The latter measures time
spent waiting at export or restore. These distributions can cover different
lineages and their quantiles cannot be subtracted to infer hidden time.

Check the saved plan against the Paper12 manifest before applying it.
Set the state root to `/data/clawbox-paper12-peer`, its receipt to
`receipt.json` there and the shared DRAM size to 102400 MiB on NUMA 2.
Use direct I/O for both images. The generated 16 GiB per domain
is too small for the template set. Size each independently and allow
for increments and metadata below the 85% limit. Verify the live
per-direction shaping and use a measured calibration for this storage mode.

If no plan exists, generate one once. Replace
the review placeholders with the host's actual device identities, free-space
budgets, NUMA assignments and saved shared-memory profile before checking it.

```bash
plan=peer.yaml
bash scripts/clawbox experiment snapshot-storage init "$plan"
# Review the plan before continuing. apply creates owned XFS images and a private network.
peer() { bash scripts/clawbox --sudo experiment snapshot-storage "$@"; }
peer check "$plan"
peer apply "$plan"
```

After reboot, recover the host profile first, then repeat check and apply.
Use the peer-enabled Cube installation matching the plan. For an initial
installation on the idle study host, set `CUBE_SOURCE` to the prepared Cube
checkout, `PYTHON` to the absolute environment interpreter and `SOCKET` to the
reviewed absolute Cubelet control socket. The installer restarts Cube services.
Skip the build and install on an already matching deployment.

```bash
bash scripts/build-cubesandbox-release.sh --peer-components --source "$CUBE_SOURCE"
sudo bash scripts/install-peer-cubesandbox.sh "$CUBE_SOURCE" "$PWD" "$plan" "$SOCKET" "$PYTHON"
```

For new templates, put the verified Runtime and all Tool template IDs in
`templates.txt`, one per line. Use fresh evidence filenames.

```bash
templates=()
while IFS= read -r id; do templates+=(--template "$id"); done < templates.txt
peer prepare "$plan" --control-socket "$SOCKET" "${templates[@]}" --receipt prepared.json
peer qualify-network "$plan" --output network.json
```

Paper12 resolves the applied receipt's storage mapping automatically. For
initial calibration, make a copy with `mechanisms.placement.resume_policy: home`
and omit `peer_storage.restore_calibration`. Keep both local SSDs enabled.
Qualify the two transfer directions with the source hidden and collect
Runtime admission and restore samples on this storage setup. Record the
measured effective payload rate, per-VM import time, native Runtime service
time and fallback resource wait using the [calibration fields](reference.md#managed-snapshot-compatibility).
Record which samples contributed, including missed or censored requests.
Then use the cost-aware baseline with a new qualification and run ID.

For an inline configuration without `peer_storage`, copy the applied receipt's `storage` mapping into the study baseline as
`environment.resources.snapshot_scheduling_storage`. Use `peer-local-ssd`
with `peer-network` and keep both nodes' capacities and transfer endpoints.
Add `host_receipt` and
`native_control_socket` with the actual absolute paths. Apply the
[peer settings](reference.md#managed-snapshot-compatibility), then use the
ordinary validate, qualify, preflight and run sequence below. Input validation
alone cannot establish host readiness. Qualification temporarily hides the
source SSD in Cube's mount namespace during each restore and checks the RAM
digest for both roles in both directions. Keep the host idle for this check.
For `tool_warm`, qualification additionally checks both directions for WARM
Tool generations, shared inode identity, destination accounting, a COLD
successor and retirement of the source alias. A raw-only receipt cannot
qualify that configuration. Inspect `peer-summary.json` for private Tool
checkpoint counts, capacity fallbacks and ready times by restore tier.
Decision latency includes exports. A zero-wait home decision skips export.

After all VMs stop, preview `peer cleanup-replicas "$plan" --run-id "$id"
--control-socket "$SOCKET"` for each owned experiment or probe ID
(`peer_run_id` in the probe result). Preview `peer cleanup "$plan"` when
retiring the mounts. Append `--apply` to each reviewed cleanup separately.
Storage cleanup preserves the images.

## 5. Validate, launch, and inspect

In commands below, `experiment.yaml` is the output of `resolve`. Alternatively
replace that positional input with `--baseline baseline.yaml --workload workload.yaml`.

```bash
bash scripts/clawbox experiment validate "$HOME/clawbox-specs/eval.yaml" --inputs
bash scripts/clawbox experiment describe "$HOME/clawbox-specs/eval.yaml"
bash scripts/clawbox experiment plan "$HOME/clawbox-specs/eval.yaml"
bash scripts/clawbox --sudo experiment launch "$HOME/clawbox-specs/eval.yaml" \
  --run-id eval-01 --detach
bash scripts/clawbox experiment status eval-01
bash scripts/clawbox experiment collect eval-01
bash scripts/clawbox --sudo experiment report eval-01
```

`status` reads the compact run index. `collect` expands its canonical arm-result
references when the complete machine-readable result is needed; the run does
not retain another embedded copy in `summary.json`.

`validate --inputs` parses and hashes input files. Use it when preparing or
replacing inputs. Normal `launch` reuses saved identities, checks host readiness,
reuses a matching qualification receipt or qualifies, and starts the supervisor.
`--detach` returns after launch; use `status` to check the outcome.

Host readiness also projects Cube's physical CoW growth for all offered Runtime
and Tool VMs. If the projection would reach Cube's 85% storage rejection point,
launch fails before creating a VM and reports the required headroom. Remove only
verified obsolete templates, or edit `resources.cubelet_storage_root` and the
measured `resources.cube_cow_headroom_per_vm_mib`; either edit requires a new
run ID but no image rebuild.

Under a large pause/restore wave, Cube may transiently reject an idempotent
sandbox resume while its state transition settles. The baseline field
`execution.cube_request_timeout_seconds` (seconds, default 130) bounds both an
individual Cube HTTP request and the total resume retry window. Increase it only
when retained logs show a longer transient transition; a change requires a new
run ID, not host apply, image rebuild or predictor retraining. Permanent resume
failure still fails the session after this budget. A timed-out pause uses one
additional request-budget window to observe the original operation reaching
PAUSED with complete snapshot metadata; it never resubmits Pause. Unresolved
timeouts leave the VM unavailable and fail the operation.

The current Cubelet patch lets native checkpoint work finish for up to 240
seconds independently of the 120-second control RPC. If its own wait expires,
it retains in-flight snapshot files until explicit VM teardown. Install the
updated Cubelet on an idle host and qualify once; no guest template rebuild or
predictor retraining is needed. Runtime SSH preload now uses the existing
`runtime_startup_timeout_seconds` budget instead of a separate 15-second limit.

Qualification executes the first model step and its real Tool calls for up to
16 cases, selected at evenly spaced positions in workload order (including both
ends). It validates all input cases and keeps the required snapshot, placement,
borrowing and template-sharing probes. This sample proves basic capability,
not execution of every template or performance at target load. Its default
worker bound is the smallest of target concurrency, creation concurrency and
sample count. Use `--qualification-concurrency N` to change simultaneous sessions.
Set `inference.configuration.qualification_case_limit` to change sample size;
set it at least as large as the corpus to execute every case. Managed simulator
qualification uses one cluster by default; set
`inference.configuration.qualification_simulator_cluster_count` to test more
(capped by the formal cluster count). Formal startup still verifies every
configured cluster before admitting VMs. These options require a matching new
receipt and a new run ID when editing a frozen spec, but no host apply, image
rebuild or retraining. Full-corpus template-sharing proofs remain reusable.
For custom Tool images, set `inference.configuration.openclaw_tool_home` to the
Tool user's home (default `/root`) so shell commands read the intended Git and
Conda settings. Replay requires the current Runtime image patch to avoid
unrecorded compaction requests; rebuild that image after updating the patch
and launch with a new run ID. See [workload preparation](workloads.md).

For replay, verify the [recorded tool behavior](workloads.md#import-replay-traces)
and case-specific Tool images before launch. `execution.policy_progress_timeout_seconds`
sets the total start/end acknowledgement deadline (30 seconds by default).
Use matching Runtime and Tool bridge images when changing that capability;
the deadline retries notifications only. Transport exhaustion is reported as
telemetry without replacing the Tool exit code; an explicit policy rejection
remains authoritative and fails the Tool.
For Tool-only GPU progress, keep `runtime_session_signals: false` and leave
`clawtune_signals.endpoint` unset. The Runtime then makes no background host
Session-ETA polls, even when `admission_eta` is true. Tool prediction and
start/end accounting continue normally. To consume host-corrected Session ETA,
configure an external `endpoint`, or enable `runtime_session_signals` with the
GPU bridge. This change takes effect in a new run without rebuilding images.
Changes to images, replay behavior or
sampling settings require a new run ID and fresh qualification when requested
by `launch`.

Keep `execution.policy_http_loop: auto` for the supported Linux host: it uses
uvloop to reduce policy HTTP socket handling and Python interpreter contention.
Install the updated host Python dependencies before the next run; the Linux
default requires uvloop. `asyncio` is available for a controlled comparison,
and `auto` selects asyncio on other platforms. The resolved loop is recorded
in host-knowledge evidence. This needs a new run ID, without host apply, VM
image rebuild, or retraining.

`execution.kb_update_threads` defaults to 2 observation workers per host-live KB
process (integer 0–8; 0 disables these workers). Unrelated pairs can predict while
an overlay update computes or writes its journal. The updating pair still waits
for its durable commit before proceeding, preserving learning order and generation
visibility. Change this with updated host code and a new run ID; no host apply,
image rebuild or retraining is needed.

`execution.kb_observation_mode` defaults to `sync`, matching the selected
collector baseline: each Tool response waits for a durable KB commit.
Optional `async` delivery waits for the host to take ownership of the observation,
then returns without waiting for KB
computation and journal completion. `queued` is distinct from `accepted` or
`duplicate`: it has no applied generation. Same-pair KB requests remain ordered.
Session finalization drains outstanding updates and reports failures; an abrupt
host process crash can leave queued updates unapplied, which the claim journal
reports as incomplete learning. Rebuild and qualify Tool templates advertising `kb_async_ack`
for async delivery, then use the normal `clawbox experiment` workflow with a new
run ID. Sampling, metric definitions, quality gates and prediction models are
unchanged. No retraining or host apply is needed.

Updated Tool collectors also publish nested `collector_timings` in each bridge
record: wall and thread CPU seconds for event isolation, lineage, resource
analysis, clause reduction, finalization and compact observation generation.
Nested timings are diagnostic counters, not additive E2E categories. They allow
later host-side analysis without another collector rebuild.

Host-live learning keeps measured targets, including real zeros. Missing resource
targets may use a zero prior only for successful, valid workloads of at most
500 ms; long, interrupted or unknown-duration executions retain missing targets.
Missing duration, total environment memory and PMU counters/ratios are never
filled with zero. A single pipeline producer with a supported small streaming
helper can reuse valid window-matched environment memory as an approximate label.
LatticeKB remains first, with the existing ToolKB fallback and a final ToolKB RSS
proxy when no environment-memory estimate exists. See the [reference](reference.md)
for seed selection. Updating the host-live ingestion code and host seed needs
fresh session state and a new run ID, not VM image rebuilding. Keep existing
experiment artifacts unchanged.

The SSH audit includes connect, send, response-header and response-body timings;
host HTTP handler time excludes earlier intake waits.
The collected Runtime `sidecar-client-timing.jsonl` (or full `sidecar.log` when
retained) includes `sidecar_http_timing` records with
request/response boundaries and prediction, trace and monitor stage timings.
Stage wall time includes scheduling and I/O waits; `thread_cpu_seconds` measures
only that stage's thread CPU. These nested timings must not be added to the
end-to-end partitions. Updated source and a new run ID deploy these records;
no VM image rebuild is needed.
Plugin trace wall timestamps use `Date.now()` in nanosecond units with
millisecond precision; durations use the monotonic clock. Deploying plugin
code changes requires a Runtime image refresh and a new run ID. Existing
templates and archived traces keep their recorded clock implementation.

The updated ClawTune model proxy loads its TLS trust context once per process,
while keeping request-local clients and stream cleanup. Deploy this change by
refreshing only the Runtime image from the updated ClawTune source, then qualify
with a new run ID. Restart the sidecar after changing CA certificates or its
`SSL_CERT_FILE` / `SSL_CERT_DIR` environment; no Tool rebuild or retraining is needed.

For managed GPU simulation,
`inference.configuration.serving_sim_model_io_process: true` (default) isolates model
HTTP I/O from the worker's Python threads. Set it to `false` for an explicit
in-process comparison. GPU timing and
policy signal callbacks remain unchanged. Model request diagnostics are stored
under `serving-sim/<arm>/model-io/`; parent diagnostics describe the signal loop.
Use updated host source and a new run ID; no VM rebuild, host apply or retraining
is required. An I/O process failure fails requests without reexecuting them.

A detached local Agent can load modules during SSH identity verification.
Compare arrival to the first model request and check `model_startup_wait`
and `policy_http_timing.startup_gate_seconds` for early requests. The
worker's SSH join overlaps startup and should not be added to these waits.
Use the updated worker and a new qualified run ID. No host apply, image
rebuild or retraining is needed for this startup change.

`inference.configuration.policy_ssh_preload: true` (default) imports the SSH
policy wrapper once per Runtime VM. Every invocation forks a fresh process and
retains its own arguments, environment, stdio, admission and completion handling.
Set it to `false` to measure the ordinary Python launcher. A failed handoff fails
the call without reexecuting it. The listener belongs to the Runtime and is
removed with that VM; use updated host source and a new run ID, without rebuilding
images or retraining. KB updates also reuse identical immutable coverage tries
across resource targets; measured statistics and prediction ordering are unchanged.

`inference.configuration.policy_ssh_control_persist_seconds: 60` (default)
reuses the authenticated Runtime-to-Tool OpenSSH connection for Tool calls whose
idle gap is at most 60 seconds. The control socket is private to the Runtime and
keyed by Tool sandbox, endpoint epoch and route, so a recreated or rerouted Tool
VM cannot inherit an old connection. After restore, the identity probe opens a
fresh master. The first Tool call can use it once both the strict host key and
task identity checks pass and the Tool bridge is ready. Set it to `0` to force a fresh handshake per
call; the supported range is 0 to 300 seconds. Cancellation still uses a separate
SSH channel and Tool commands retain independent deadlines. Deploying connection
reuse needs updated host source, the updated ToolBridge in the Tool image, Tool
template qualification and a new run ID. It does not require a Runtime image
rebuild, host apply or retraining.

`inference.configuration.clawtune_console_mode: quiet` (default) disables the
plugin's human-readable per-turn summaries during experiments. Structured traces,
predictions, measurements, warnings and errors remain available. Use `verbose`
when interactive turn summaries are useful. This needs updated host source and a
new run ID, without images or retraining.

For snapshot-enabled Runtime VMs, keep
`inference.configuration.runtime_completion_notifications: true` (default).
The Runtime sends a completion wakeup through the same authenticated policy
endpoint after writing its exit file. The worker waits locally and confirms
the file before collecting results, instead of repeatedly opening directory
notification streams. `runtime_completion_watch_seconds` (default 10, range
1–60 seconds) bounds file reconciliation when a wakeup is lost or the Runtime
changes residency. Cancellation is checked at least once per second between
bounded file checks. Set notifications to `false` for a directory-watch
comparison. These settings require a new run ID and updated host code, without
host apply, image rebuild or retraining; the worker installs its notifier in
the Runtime during setup. `runtime_completion_wait` records whether a wakeup
was observed, how many file checks ran, and the wait duration. Completion
wakeups do not release Tool reservations or determine task success.

Admission ETA polling uses a separate host pool controlled by
`execution.policy_forecast_workers` (default 16 threads, minimum 1). When all
workers are busy, the host returns an unavailable ETA with reason
`forecast_capacity_busy`; the next normal poll can retry. Tool start/end and
completion acknowledgements do not queue behind these forecasts. This setting
requires a new run ID, but no host apply, image rebuild or retraining.
Large admission memory scans use a separate read-only host process. Every scan
reads current VM charges; reservation identities and amounts are rechecked in
the policy owner before admission. This host-code update needs qualification
and a new run ID, without changing memory budgets, images or the prediction seed.
In the host request ledger, `callback_queue_seconds` measures executor waiting
and `callback_seconds` measures callback execution, including its internal locks
and policy waits. Both are parts of `latency_seconds`, not additional time;
the latter still includes genuine admission waiting on the admission route.
For knowledge delays, inspect the compact `policy_http_timing` events for
`/v1/kb/preview`, `/v1/kb/predict` and `/v1/kb/observe`. Their `knowledge_seconds` includes
request dispatch, owner work and return delivery; admission also records this
field for its knowledge claim. In host-KB `operations/owner-*.jsonl`, each
`owner_queue` row partitions waiting into `parent_outbox_seconds`, `ipc_seconds`,
`child_inbox_seconds` and `session_serial_seconds`. These four parts sum to
`seconds`; prediction computation follows them. Collecting these fields needs
updated host code and a new run ID, without an image rebuild or host apply.

Host knowledge learning reuses identical feature coverage and parent searches
across resource targets within each update. It retains each target's measurements
and predictions; existing seeds need no retraining. Deploy this improvement with
updated host code and a new run ID, without changing templates or host settings.

The Runtime launcher supplies OpenClaw's usual Node warning option before
startup to avoid an extra CLI process restart. On Linux, the SSH shim waits
for process-exit notifications instead of timed polling; command deadlines
and cancellation still apply. Both changes ship with the host source and need
only a new run ID, without rebuilding existing templates. In `policy-ssh.jsonl`,
`bootstrap_seconds` covers Python module initialization through shim entry
(not interpreter startup), and `completion_post_seconds` covers the completion
HTTP request, including any retry. These are diagnostic portions of the
existing end-to-end intervals, not extra time to add to the total.

Runtime image builds batch OpenClaw's remote file attribute checks into two
SSH calls instead of four for existing files. Each Read invocation also reuses
its file content for MIME detection and the result. For a mount root directly
under `/`, such as `/testbed`, the pinned read also performs the access checks,
reducing an ordinary Read from six remote calls to one. Nested mount roots
retain canonical-path validation and use three calls. Mount-boundary and hardlink checks still apply;
file attributes and content are never reused across Read invocations. Deploy this change through
the [Runtime refresh workflow](installation.md#refresh-the-runtime-predictor-and-kb),
select the refreshed template, qualify it, and use a new run ID. No Tool image
rebuild, host apply, or KB retraining is required.

Keep `execution.runtime_trace_flush_span_start: false` (default) for normal
performance runs. Native trace records are still appended and the plugin waits
for all queued writes before closing at agent/session end. Set it to `true`
only when each span start needs a host-crash durability barrier: it adds an
`fsync` to metadata and every span start, which can accumulate I/O and delay
agent completion at high concurrency. This setting does not change trace
content or log retention. It needs a new run ID, without host apply, image
rebuild, or retraining.

Keep `execution.runtime_node_compile_cache: false` (default) for fresh session
VMs. This avoids writing a Node module compile cache that the single agent
process cannot reuse. Set it to `true` when comparing cache behavior or using
a Runtime template with a prepared compatible cache. Changing the field needs
a new run ID; it does not require host apply, an image rebuild or retraining.
Preparing a cache inside a template does require a Runtime image refresh.

Keep `execution.runtime_fast_module_resolution: true` (default) to avoid
repeated parsing of OpenClaw's package exports while loading ordinary ESM
chunks. This requires Node with `module.registerHooks` (the supported Runtime
uses Node 22.23.2). Only regular `.js` files directly in the installed module
package's `dist` directory use the shortcut; package imports, symlinks, nested
packages and a separate `dist/package.json` use Node's normal resolution.
Set `false` for a resolver comparison. Changes need a new run ID, without
host apply, image rebuild, or retraining.

For a recorded `/testbed` case, check which interpreter installed the
dependencies and which ran the tests. If the recording shows that bare
`python3` resolved to `/usr/bin/python3`, and replay instead installs into
Conda before a system Python test, list the exact case ID in the baseline.

```yaml
execution:
  replay_system_python_cases: [example-case]
```

Replace `example-case` with a case from the workload. Use the same list for
all arms. Verify that the Tool image has the recorded system Python version.
Run validation and qualification again, then use a fresh run ID. Check the
install and test results in the actual replay. Qualification can sample
other cases or stop before the install. Leave the list empty for the
usual Conda testbed environment.

Recorded replay defaults to `execution.runtime_workdir_validation: root_once`.
It performs the original remote check on first use of a direct fixed root such
as `/testbed`, then reuses a successful result in that SSH backend. This removes
a separate maintenance command before subsequent exec calls. Subdirectories,
nested roots, live remote-skills sessions and failed checks are not cached.
Keep the root directory stable throughout the task; use `per_call` if a workload
replaces its root with a symlink. Actual command startup still fails if its
working directory is missing. Command content, prediction/admission and Tool
resource collection are unchanged.

`execution.runtime_signal_validation: compiled` compiles the immutable signal
schema once using the Runtime's installed `jsonschema-rs==0.63.2`, avoiding
Python schema traversal and repeated protocol-path lookup on each signal.
Schema/identity checks and synchronous KB completion remain enabled. Set
`python` for the original validator. Both options are delivered by the existing
Runtime startup preload/sidecar launcher; change the baseline, choose a new run
ID, and use the normal `experiment launch` qualification. Neither option needs
host apply, a Runtime/Tool template rebuild, or retraining. For an unchanged
control arm, explicitly set `per_call` and `python`.

For repeated package downloads, set `execution.apt_cache_proxy_url` and
`execution.pypi_cache_index_url` to your reachable host caches. Explicit cache
settings apply even with `sandbox.allow_internet_access: true`; other network
access follows that policy. Omit the cache fields to use direct package access
in open VMs. Verify an actual APT update/install and pip install before a large
run. See [package network setup](installation.md#package-network-setup).
Changing these fields requires a new run ID, but no image rebuild or retraining.

The supported host Tool bridge reports execution measurements on the host.
Its Runtime plugin keeps completion signals and execution IDs, but skips
local execution-scope and telemetry queries. The matching ClawTune sidecar
does not wait for a local launcher scope for an unregistered execution ID;
registered local launches retain their scope grace period. Deploying these
completion-path fixes requires refreshing the Runtime image/template from
both current source trees and using a new run ID. No Tool image rebuild,
host apply, or retraining is required. Keep an active run's templates frozen.

For high-concurrency runs, leave `execution.worker_cyclic_gc_enabled: false`
(the default) to defer host-worker cyclic garbage collection until execution
and cleanup finish. This avoids whole-worker pauses while callbacks are due.
Reference counting remains active; unreachable cycles can retain extra host
memory until worker exit. Set the field to `true` to restore automatic cyclic
collection. Use a new run ID after changing it; host apply, image rebuild,
retraining, and template requalification are unnecessary.

An explicit `--qualification FILE` must pass the receipt coverage checks. Omit it
for automatic receipt management, or use `--force-qualify` to replace it. Receipt
reuse checks implementation, input hashes, image identities, target node, source
case inventory, sampled case coverage, policy names, and required probe evidence. Re-registering the same
Runtime image can reuse its receipt; Tool sharing proofs bind exact templates.
Changing only offered concurrency or arrival timing does not require repeating
the capability smoke; `launch` decides whether to
reuse it.

Requalify once when upgrading to receipt version 31. It checks the actual
Tool overlay digest, GPU bridge, host-live selection and observation mode.
Each host-live arm must exercise prediction and commit its observations.
If this fails, inspect the arm's `host_knowledge` and ToolBridge `kb_error`.
For older templates, use the [startup overlay](workloads.md#apply-a-small-collector-repair-at-tool-startup).

For baselines that require shared template RAM, prepare reusable
[physical-sharing evidence](workloads.md#prove-template-sharing). A new Tool
template requires a new proof; ordinary predictor-only changes do not.

## 6. Resume or stop a run

Repeat `launch` with the same frozen specification and run ID to resume an
interrupted run. If it is active, the command reports that state; if it already
succeeded, it prints the report. Any specification change requires a new run ID.

Plain `experiment resume RUN_ID` reuses the saved attempt and its host KB.
Completed traces are retained. Traces whose Tool filesystem or Agent progress
cannot be recovered are marked incomplete and are never replayed into learned
state. Traces still waiting for arrival or a VM preparation slot may proceed
because their VM work has not started. To restart all traces cold, explicitly use
`experiment resume RUN_ID --attempt-id NEW_ID`. Prior attempt evidence is retained;
resumed results identify recovered traces and cannot represent uninterrupted
throughput timing.

```bash
bash scripts/clawbox --sudo experiment launch \
  /data/clawbox-results/eval-01/experiment.yaml --run-id eval-01 \
  --cleanup-timeout-seconds 180 --detach
bash scripts/clawbox --sudo experiment abort eval-01
bash scripts/clawbox experiment status eval-01
```

`abort` stops the supervisor and cleans up its owned VMs. After verified cleanup,
pending/running arms become `cancelled`; already-terminal outcomes are retained.
Failed-session cleanup cancels pending model responses and replay waits, retaining
them as errors instead of waiting for the recorded model delay to finish.
`destroy` performs
owned-VM cleanup without deleting result files. Both default to 8 concurrent
delete requests and a 180-second deadline; use `--cleanup-workers` and
`--cleanup-timeout-seconds` for a larger cleanup window. They fail if remaining
ownership cannot be verified. Retry with the same run ID after resolving the
reported service or transport error.

`launch`, lower-level `run`, and `resume` also accept
`--cleanup-timeout-seconds` (seconds, default 180). This is the supervisor's
deadline for final owned-VM cleanup; it does not change workload timing or VM
lifetimes. Set a larger value for dense runs when the host cannot destroy every
owned VM within 180 seconds. A new value affects only that invocation and does
not require host apply, image/template rebuild, retraining, or a new run ID.

After an ambiguous VM-creation error, run `abort` before starting a replacement
run. Preserve the failed run directory. See [results and measurements](results.md)
for output files and timing interpretation.

## Diagnose VM creation under load

On the experiment host, start the bounded kernel and Cube log capture in one
terminal. Use a new output directory for each capture:

```bash
sudo python3 scripts/capture-creation-kernel.py \
  --output /data/clawbox-create-diagnostic-001 --seconds 3600
```

Wait for `Creation trace ready`, then run the normal `clawbox experiment launch`
command in another terminal with the frozen experiment YAML and a new run ID.
The capture records IRQFD assignment, IRQ-bypass registration/unregistration,
routing-table submission and cgroup attachment. It also copies new Cube log
bytes. It does not launch or stop experiments. Ctrl-C ends capture and removes
only its own trace instance and probes; stop the experiment separately with
`clawbox experiment abort RUN_ID` when its diagnostic window is complete.

The host needs root access and tracefs with `CONFIG_KPROBE_EVENTS`. Missing
kernel functions fail capture before the ready marker. No image rebuild or
host apply is needed. Correlate host-monotonic trace times, thread identities,
Cube sandbox IDs and `sandbox_created` spans. Kernel observations cover the
whole host and include nested calls: do not sum `kvm_irqfd_assign` and its
IRQ-bypass child. Inspect `coverage.json` for ring-buffer overruns and missed
return probes before calculating durations. In-flight calls at capture end
are incomplete observations, not zero-duration operations.

## Set CubeAPI's open-file limit

The preferred persistent configuration is `cube_api_nofile: 65536` in
`host.yaml`. `host check` previews it; `host apply` on an idle host invokes the
same helper below and verifies the running process. Higher limits are retained.
Set `CLAWBOX_NOFILE_LIMIT=65536` in the selected `machine.env` separately for
the experiment process. Full1280 preflight verifies both actual soft limits.

Before large concurrent runs, check CubeAPI's per-process file-descriptor limit.
A low limit can produce `Too many open files` and fail creation or updates.
After installing/configuring CubeSandbox, run on the host:

```bash
bash scripts/configure-cube-api-nofile.sh --minimum 65536
sudo bash scripts/configure-cube-api-nofile.sh --minimum 65536 --apply
```

The first command previews the change. The second preserves higher existing
limits, installs a persistent systemd drop-in, and raises the running CubeAPI
process's limit without restarting it. It does not start an inactive service.
`--minimum` is a descriptor count per process (default 65536); it must not exceed
the host's `fs.nr_open`. No image rebuild, retraining, or `host apply` is needed.
If an experiment already failed, keep its evidence and use a new run ID when
rerunning it. See the [option reference](reference.md#cubeapi-open-file-limit).

## Managed snapshot mapping limit

For snapshot policies requiring at least 2,560 VM slots, preflight checks
that the host allows at least 1,048,576 virtual memory areas per process.
It never changes the limit. Short runs can pass before repeated checkpoints
fragment the memory image.

```bash
sysctl vm.max_map_count
getconf PAGESIZE
```

For the 3 GiB Tool VM on a 4096-byte page host, 1,048,576 leaves room for
786,432 one-page ranges, existing VMM mappings and the restore reserve.
On an idle experiment host, use the following temporary adjustment if needed.
It affects the entire host until reboot or another sysctl change. Record the
old and new values and keep the same limit across comparison arms.

```bash
current=$(sysctl -n vm.max_map_count) && {
  if [ "$current" -lt 1048576 ]; then sudo sysctl -w vm.max_map_count=1048576; fi
} && sysctl vm.max_map_count
```

Recheck after reboot. Qualify again and use a new run ID after changing the
host. See the [mapping budget](reference.md#managed-snapshot-mapping-limit).

## Connect the GPU serving simulator

Start from a working baseline/workload pair and its verified host profile and
per-case templates. Keep the kunpeng creation baseline. The simulator runs on
ordinary CPUs; its native environment must independently pass the adapter's `check` on
the chosen host architecture before a joint run. A service that starts without
passing the simulator's native checks is not ready for this experiment.

Copy the CPU baseline before changing inference settings. Saved template IDs
remain explicit; loading a baseline never imports a different host profile.

Prepare the bundle offline on a host with the selected traces and prediction artifacts.
Both the existing workload's schema-6 CPU replay and
the original format-5 source are needed: schema 6 alone has no reliable recorded
completion/reasoning token counts. Explicit saved `source_trace` metadata or the
workload's separate `source_reference` supplies the original path. Otherwise
create `sources.json` with `{ "CASE_ID": "/absolute/original.trace.jsonl" }`.

```bash
clawbox experiment prepare-serving-sim --baseline cpu.yaml --workload workload.yaml --source-map sources.json --output /absolute/gpu-bundle
```

In the new workload set `tasks.source: swe_rebench`,
`tasks.input: /absolute/gpu-bundle/workload.json`, and clear `tasks.cases` so the
manifest is loaded. In joint.yaml set `inference.backend: serving_sim`, and under
`inference.configuration` set `model`, `base_url`, `api_key_env` and
`serving_sim_catalog_manifest` to the verified simulator and bundle values.
Choose idle reclaim and prewarm independently; GPU reclaim requires serving_sim.
Repeated queue-rank updates keep a current forecast until its original expiry;
they do not renew it. A real queue-layer or native phase change invalidates it.
Inspect `callback_queue_seconds` and `signal_age_seconds` in the simulator
observations when forecasts arrive late. Unavailable phase changes are logged
without initiating another memory-pressure sweep. This controller update needs
a new run ID and qualification, but no host apply, image rebuild or training.

```bash
clawbox experiment validate --baseline joint.yaml --workload workload.yaml --inputs
```

Leave `CLAWBOX_SIM_API_KEY` unset for a local simulator without authentication,
or set it to the simulator's configured key. Remove any provider-specific
`inference.configuration.clawtune_config` from this spec, since that field
overrides direct model and endpoint settings.

After changing the set of Tool templates, [generate a matching proof](workloads.md#prove-template-sharing)
and update `evidence.template_base_sharing_artifact`. A null path skips the sharing check.

The CPU runtime needs only `workload.json` and `manifest.json`; these can be copied
to its host without either input trace or the GPU catalog. The GPU service needs
`catalog.json` and `traces/`. `gpu-provenance.json` records offline source identities.
The CPU manifest contains task bindings, total call counts, background-execution
settings, arrival-reference durations and prediction-validation identities, but no
recorded conversations or per-call model durations. Preparation validates recorded
Tool command coverage against the selected prediction artifacts; changing those
artifacts or a task requires a new bundle. Runtime validation verifies the CPU
manifest, and the connected service must report its matching GPU catalog digest.

The bundle keeps the CPU replay's adapted tools and workspace paths, original
output lengths and finish reasons, and the action-ID mapping. It never replaces
unknown reasoning counts with zero. Recorded source-model outputs evaluated with
a different simulated model are a workload prediction, not model accuracy or
original-model performance evidence. Use a new bundle directory for changed
inputs; repeat preparation with an existing output fails without overwriting it.

The simulator source is a ClawBox asset. A complete ClawBox checkout or install
contains the `serving_sim` package, Continuum profile, ThunderAgent configuration
and native build sources; no separate GPU repository checkout is used. Run the
ClawBox-owned launcher from this checkout (or use the installed
`clawbox-serving-sim` command). Source provenance and the ClawBox changes are
listed in `docs/serving-sim-provenance.md`.

The launcher adds ClawBox management routes and current-request process identity
metadata. Native token timing, model outputs and per-session signals remain
owned by the bundled simulator. ARM dependency selection, tokenizer-cache reuse
and `GLOO_SOCKET_IFNAME=lo` belong to this launcher; an explicit interface
setting is preserved.
Reserve its actual CPU budget separately from experiment VM CPUs.
`--cores` bounds real simulator CPUs; `--topology` selects simulated GPUs.

The bundled simulator tree is `e38039ea618727b65e180aaf2fc05aa357b6f420`.
It is based on the original `sim-release` revision
`ab16142d9835052d5966f3c19679ce6d22789004` and includes the ClawBox scheduler
work recorded in the provenance document. Updating ClawBox updates the source;
run `setup` again when native assets change, retain the old environment and run
outputs, and use a new run ID with fresh qualification.

```bash
export SIM_VENV=/absolute/simulator-venv
python3 -m clawbox.integrations.serving_sim setup --cores 4
python3 -m clawbox.integrations.serving_sim check --cores 4
```

Setup builds the Rust simulator extension and native shims in the current
checkout. Preflight checks that all three libraries exist even when reusing
a virtual environment. Run `check` above to verify dynamic loading. Existing
pinned tokenizer caches can be reused. Point the new experiment at this
environment and use a new run ID with fresh qualification; the simulator update
alone needs no VM image rebuild, host apply or retraining.

This release changes the standard `8A` GPU topology: shared-prefix checkpoints
are enabled by default. Record the new simulator revision and topology digest;
do not mix its results with an older GPU baseline. The Mooncake native shim also
changed, so run `setup` for the new checkout before `check` (a Python-only source
update is insufficient). Existing OpenClaw bundles remain usable. A TraceLab
synthetic source must contain `history_tokens` for every model call; if absent,
regenerate the source with current sim-release and prepare a new bundle instead
of filling missing history with zero. The OpenClaw importer does not import
TraceLab synthetic workloads.

ClawBox keeps actual Agent prompts for prefill/KV simulation and normal `k=1`
pacing. It does not enable the upstream trace-prompt or accelerated warm-up
modes, which would change these experiment inputs. Upstream many-cluster replay
capacity results do not establish this workflow's capacity.

For automatic GPU startup and finalization, add the following to the existing
experiment YAML. Use verified local paths and CPU IDs reserved outside the VM
compute sets; the values below are examples. Keep `base_url` local and choose an
unused port. The simulator environment must already be installed with `setup`.

```yaml
inference:
  backend: serving_sim
  configuration:
    model: qwen36-r2
    base_url: http://127.0.0.1:8000
    api_key_env: CLAWBOX_SIM_API_KEY
    serving_sim_catalog_manifest: /absolute/gpu-bundle/manifest.json
    serving_sim_diagnostic_interval_seconds: 1.0
    serving_sim_diagnostic_detail: compact
    serving_sim_keepalive_expiry_seconds: 2.0
    serving_sim_launch:
      venv: /absolute/simulator-venv
      trace_catalog: /absolute/gpu-bundle/catalog.json
      tokenizer_dir: /absolute/downloaded-tokenizer-snapshot
      cache_dir: /absolute/existing-simulator-cache
      hf_hub_cache: /absolute/huggingface/hub
      cpu_affinity: [240, 241, 242, 243]
      cores: 4
      topology: 8A
      scheduling_policy: native  # native, continuum, or thunderagent
      collaboration_policy: "off"  # off, retention-only (ThunderAgent), or joint-kv
      collaboration_forecast_horizon_seconds: 120.0
      collaboration_event_grace_seconds: 5.0
      collaboration_late_grace_seconds: 2.0
      decode_time_scale: null
      tpot_ms: null
      cluster_count: 1
      routing: sticky_balanced_by_case
      persistence: final
      nofile: 65536
      startup_timeout_seconds: 180
      shutdown_timeout_seconds: 720
```

Use three separate runs with otherwise identical baselines and
`scheduling_policy` set to `native`, `continuum`, and `thunderagent`.
Continuum automatically uses the
bundled qwen36-r2 prefill profile; ThunderAgent automatically uses the bundled
Dynamo policy and 1,800-second soft affinity. Do not combine these comparisons
with CPU-refill controls. Model requests carry `program_id` and `turn_id`.
All turns use ordinary admission. Continuum consumes recorded Tool names
only when generation finishes. When a session actually ends, the worker sends
`program.finished` or `program.cancelled` to release its state. ThunderAgent
requires the updated native shim. For an existing simulator environment run
`PYO3_PYTHON="$SIM_VENV/bin/python" BUILD_JOBS=4 bash serving_sim/routers/dynamo_shim_d66/build.sh`
from the new checkout, restart the service and qualify with a new run ID.

With `collaboration_policy: "off"`, ClawBox sends only terminal notices.
For ThunderAgent use `retention-only` with `gpu_scheduler_bridge: false`
to keep the same KV retention algorithm as `joint-kv` without CPU updates.
Compare `kv-pins.jsonl` and completed requests' `kv` fields in `realized.json`.
With ETA and restore timing enabled, the default `pressure` policy uses the
CPU admission state and recent queue delays to choose the median or the lower
quartile of historical output lengths still possible at this prefix.
Both estimates use the same observed decoding rate and GPU queue estimate. Use fresh
qualification and a new run ID. No host apply, image rebuild or training is needed.
With `joint-kv`, the worker that most recently served the program receives
forecasts and readiness events to adjust KV retention. The original scheduler
still selects workers and orders requests. Terminal events release program
state. Check the GPU service's `scheduler-signals.jsonl` for accepted messages
and `validity.json` for dispatch counts. A dispatch alone does not prove a
deadline changed. Changing the policy or timing requires fresh qualification
and a new run ID. Reuse compatible Tool templates without retraining.

For Continuum KV retention (including `joint-kv`), numeric forecasts are usable
only before `observed_at + valid_for_s`. Actual request turn IDs retire the
previous turn's forecast state; `joint-kv` does not need extra `turn.started`
traffic. Tool completion replaces that Tool's forecast, and Runtime readiness
replaces its restore forecast while preserving other outstanding dependencies.
When all numeric forecasts expire, the pin returns to its original base deadline,
without renewing that deadline. Readiness events keep the configured event grace.
`runtime.restore_eta` estimates only the Runtime's remaining queue, restore and
post-restore readiness costs. The pair preparation budget and safety margin still
control when preparation starts. Without a Runtime cost estimate, only the ready
event is sent. After deploying this host/simulator update, use the normal
`experiment launch --baseline ... --workload ... --run-id NEW_ID` sequence with
fresh qualification; no host apply, template rebuild or retraining is needed.

Leave both speed fields `null` for calibrated timing. To study a different GPU
decode speed explicitly, set **one** field: `decode_time_scale: 2.0` multiplies
the decode part of each step by two; `tpot_ms: 20.0` targets 20 milliseconds per
output token. Both require positive finite values and use the upstream hybrid
step model. Prefill, block copy/zero work, queueing and transport still contribute
latency, so `tpot_ms` is not an exact client-observed token interval or whole-call
duration. Both are non-physical settings, recorded in service metadata and native
`validity.json`; they are not calibrated hardware predictions. Manual `serve`
accepts the matching `--decode-time-scale` or `--tpot-ms` option. A speed change
requires a new run ID and qualification, but no host apply, VM image rebuild or
retraining. Keep the same explicit speed setting across compared arms.

For the five-method CPU/GPU comparison, generate explicit reviewed inputs with
`scripts/prepare_gpu_method_comparison.py`. The generator converts Paper12 to `raw` in all five arms.
Use a calibration measured in raw mode for those generated arms. The reactive controls cannot use `tool_warm`, which requires ETA.
All methods inherit the same demand restore setting, including its default
when the timing block omits the flag.
`native`, `T0`, and `C0` disable both
directions of the project coordination: they use wait-aware snapshot reclaim,
response-pending Runtime checkpointing, LRU idle-victim selection and reactive
restore. The managed store keeps its single supported `next-use` residency
mode, while `clawtune_signals.gpu_response_forecasts: false` prevents it from
receiving GPU deadlines and selects its unknown-next-use fallback. `T+` and
`C+` retain the selected GPU-forecast CPU policy and use
`joint-kv`. Both enhanced arms enable a bounded DRAM return cache on the
original worker. ThunderAgent keeps its classifier and worker selection.
Continuum keeps its program ordering and estimator. The generated screening workload preserves the exact
prefix of the frozen Full1280 arrival offsets and sets a fixed observation window.
Every method still requires a new run ID and qualification.

For a cache ablation, edit `inference.configuration.serving_sim_launch` in
each generated plus baseline. The following settings are in effect by default
for the two generated plus arms. Other baselines leave `return_cache` unset.

```yaml
return_cache:
  trigger: tool-finished
  budget_mib: 4096
  min_tokens: 16384
  protect_after_seconds: 5.0
  prefetch_after_seconds: 30.0
  ttl_seconds: 120.0
```

For a turn with one `exec`, the worker checks the previous prompt after five
seconds without a return. Under cache pressure it copies reusable attention
and recurrent pages to a private part of its CPU tier. This leaves 48 GiB
per standard card for Mooncake. From 30 seconds after inference finishes,
the matching CPU completion can trigger a load even after the GPU pin expires.
Busy links, low GPU headroom, a local hit or a poor cost estimate skip the load.
The next request uses normal vLLM prefix matching. Parallel tools and
maintenance completions do not trigger these copies.

Compare `return_cache: null` (original pin deadlines), `trigger: demand`
(same protection with loading at request arrival), and `trigger: tool-finished`
(early loading). Use `trigger: timer` to isolate the timing value of the CPU
event. Keep arrivals, CPU policy, engine count, memory budgets and timing
fixed. Inspect `validity.json` under `collaboration.return_cache` for each
worker's copied bytes, skipped loads and matched prefixes. Verify actual
`kv.cached_tokens`, first-token latency and Agent Tools/s across matched runs.
Local tokens can include data that Mooncake already had. Requalify with a new
run ID. Compatible templates need no rebuild, host apply or training.

To isolate one direction, copy the indicated generated baseline under a new
name and keep the same workload, scheduler and resource budgets. Edit
`collaboration_policy` under `inference.configuration.serving_sim_launch`
and the signal fields under `execution.clawtune_signals`.

| Direction | Start from | `collaboration_policy` | `gpu_scheduler_bridge` | `gpu_response_forecasts` |
|---|---|---|---|---|
| GPU to CPU only | `tplus` or `cplus` | `"off"` | `false` | `true` |
| CPU to GPU only | `t0` or `c0` | `joint-kv` | `true` | `false` |

Set `return_cache: null` for the original direction-only controls. It is
required to be absent or null with `collaboration_policy: "off"`.
Keep `runtime_session_signals: false`. Starting from the indicated baseline
preserves the matching VM reclaim, checkpoint and restore settings. The bridge
adds live Tool progress to `joint-kv`. To disable CPU feedback completely,
select `"off"` and disable the bridge together. Run `clawbox experiment validate
--baseline FILE --workload WORKLOAD` before qualification.

For CPU-to-GPU comparisons, keep `gpu_scheduler_bridge: true`,
`collaboration_policy: joint-kv`, the Tool overlay and Return Cache settings
identical. Compare `gpu_scheduler_information: completion`, `duration`, and
`all`. These expose completion/readiness, then initial duration/restore ETA,
then live progress/finishing information respectively. All three still collect
Tool progress. Inspect `gpu_scheduler_information_filtered` and the actual
scheduler signal and KV deadline logs for the selected information level.
Validate each baseline with the command above, qualify it, and run a new ID.
Changing the information level requires no host apply, image rebuild or retraining.

Scheduler collaboration delivery is ordered per program in the background.
Tool start/completion callbacks enqueue the observation and do not wait for the
GPU HTTP acknowledgement. The terminal program event is the delivery barrier;
any earlier transport/protocol failure invalidates the arm. A numeric forecast
keeps its observation timestamp while queued and is dropped if its validity has
already expired before transmission. Actual lifecycle facts are never dropped.

Current sim-release records lag measurements without the former fixed-threshold
warning verdict. Inspect `lag` in each cluster's `validity.json` and the retained
`correctness.gpu_validity` reports; successful finalization alone does not establish
timing fidelity.

With `serving_sim_launch`, run `clawbox experiment qualify` and then
`clawbox experiment run` as below; skip the manual `serve` commands and manual
shutdown. Each qualification/formal arm gets a fresh service and output under
its `gpu-service/` artifact directory. CPU failure and timeout still close every
service and check every final report. A single cluster keeps
`gpu-service/output` and `gpu-service/service.log`; a multi-cluster pool uses
`gpu-service/clusters/000/`, `001/`, and so on. Inspect the aggregate
`gpu-service/process.json` plus the affected cluster log on failure. Use
`clawbox experiment abort RUN_ID` for a
running experiment and `clawbox experiment destroy RUN_ID` after an
interruption; preserve failed evidence and use a new run ID, since a partially
consumed GPU service cannot resume. After reboot, restore and verify the saved
host configuration before starting the new run. External services remain
manually managed when `serving_sim_launch` is absent.

Paper12 runs two independent 6A clusters on ports 18096 and 18097.
The first two entries of `cpu_affinity` select logical CPUs 240 and 242,
on separate physical cores. The eight entries are a pool of allowed CPUs.
The topology specifies six simulated engines per process. Check both cluster
receipts for timing, scheduling, affinity and cache geometry. Leave both
decode overrides unset. See [Paper12](#full1280-paper-comparison-on-kunpeng)
for the selected policies and [input checks](#kunpeng-input-checks) for host validation. Changing the GPU scheduler also requires compatible
collaboration and signal settings.

### Kunpeng input checks

From a configured checkout on kunpeng, verify the Tool archive and validate
the current inputs without creating VMs. Pass the same host and creation
standard to qualification and launch. If the archive is missing, restore the
matching file or [package a replacement](workloads.md#apply-a-small-collector-repair-at-tool-startup)
and bind the replacement to the Paper12 baseline. For a Tool-only update,
[build from source](workloads.md#build-from-the-two-git-checkouts), then
[verify the archive and write new baselines](workloads.md#select-the-archive-on-the-experiment-host).
Use the generated baseline path in validation, qualification and launch.
Keep the matching host configuration, creation standard and workload.
For the original archive, verify the published checksum first. For a new
archive, the binding command performs this check against its receipt.

```bash
standards=/home/weitianc/.config/clawbox/standards
baseline=configs/experiments/full1280/paper12/baseline.yaml
(cd "$standards/tool-progress-fae15ef" && sha256sum -c SHA256SUMS)
```

For the replacement example set
`baseline="$HOME/clawbox-builds/tool-progress-v1/full1280/paper12/baseline.yaml"`
and run the following check.

```bash
standards=/home/weitianc/.config/clawbox/standards
bash scripts/clawbox experiment validate \
  --baseline "$baseline" \
  --workload configs/experiments/full1280/paper12/workload.yaml \
  --host-config configs/experiments/full1280/paper12/host.yaml \
  --creation-standard "$standards/creation-145-20261108/manifest.json" --inputs
```

Leave both decode override fields null to use the simulator's native model;
there is no fixed milliseconds-per-token value under varying load.

The clusters use consecutive ports starting at `base_url`. Sorted cases assign
unique traces round-robin. All rollouts of a trace stay on one cluster. Inspect
the logs by `cluster_id`. A failed signal stream or incomplete native close
invalidates the arm. Reserve CPUs outside the VM pools, verify available
memory and check the actual placement during qualification. Cluster startup
has a separate 600-second timeout. Changing CPU placement, routing, ports or
cluster count requires fresh qualification.

Reserve the listener ports against automatic ephemeral source-port allocation
before starting the pool, especially on hosts whose ephemeral range begins below
the simulator port. From the checkout on the Linux host:

```bash
python3 scripts/configure-simulator-ports.py --base-port 18096 --cluster-count 2
sudo python3 scripts/configure-simulator-ports.py --base-port 18096 --cluster-count 2 --apply
```

The first command previews the merged range. Apply preserves existing reserved
ports, updates the live sysctl and saves `/etc/sysctl.d/99-clawbox-simulator-ports.conf`
for reboot. Repeat after changing the range. Reservations prevent automatic source
port allocation, not another service explicitly binding those ports. No image
rebuild or retraining is needed. The pool still checks that its ports are free.

Both `persistence: final` and `persistence: native` retain the current simulator's
incremental input flushes and step-memory release; summaries are written at
startup and graceful shutdown. Preserve the final `realized.json` with its
`realized-inputs.jsonl` and `realized-tokens.bin` sidecars. A finalized report
does not imply valid timing: inspect `validity.json` separately.

For lower logging overhead use `serving_sim_diagnostic_detail: compact` and a
process sampling interval such as 5 seconds. Request stage records still contain
every request ID and submit/header/first-SSE/terminal/DONE times. Under GPU-aware
reclaim, signal records keep every phase/decision edge plus a global one-second
summary of repeated queued updates; result metrics retain accepted and suppressed
counts. Every queued estimate still updates scheduling state. Retained records
distinguish native queue/boundary transitions from forecast-phase transitions;
alternating `queued` and `response_forecast` messages alone do not trigger a
phase change or repeated pressure work. Native queue events still invalidate
the preceding estimate; each forecast updates its value and expiry. Real phase,
eligibility and prewarm changes wake policy waiters. `gpu_signal_metrics`
includes `pressure_rechecks` and `progress_notifications` counts to audit this
work. Updated host code and a new run ID are required, without host apply,
image rebuild or retraining. Retained records
include virtual/scheduled/emitted/received times and callback duration.
When ETA prewarm is unexpectedly rare, compare `signal_age_seconds` at
callback start with `valid_for_s` on delivered forecasts. Use
`transport_age_seconds` and `callback_queue_seconds` to locate the delay.
Callbacks preserve session order. Across sessions use timestamps and signal
sequence within each cluster to reconstruct delivery order. Join CPU
`serving-sim/ARM_ID/requests.jsonl` and `observations.jsonl` with the managed GPU's
`output/clawbox-diagnostics.jsonl`, or each multi-cluster
`clusters/NNN/output/clawbox-diagnostics.jsonl`, by `cluster_id` and request ID
(and signal sequence for signals).
Unix timestamps are seconds; `monotonic_ns` is nanoseconds on the same host.
Server `first_sse_emitted` and `done_emitted` mark handoff to the HTTP stream;
compare them with client `times.first_sse` and `times.done`. These deltas include
HTTP/event-loop delivery, not just network propagation. CPU submit to server
`request_received` also includes client encoding and request handling.
This changes diagnostics only, not arrivals or simulated LLM timing.

Set `tokenizer_dir` to the existing model snapshot printed by simulator setup
when running with `--sudo` or another account whose Hugging Face cache differs.
This lets fresh shells reuse those assets without relying on an earlier shell's
`HF_HOME`; no model download or image rebuild is needed.
Set `hf_hub_cache` to the Hugging Face hub cache used during simulator setup;
native processor initialization uses that cache independently of `tokenizer_dir`.
Set `cache_dir` to the `SERVING_SIM_CACHE` directory used during setup for native
caches. Omitting these fields uses the launcher's environment/default lookup.

Recorded inference (`replay` and `serving_sim`) requires the current Runtime
context guards: OpenClaw must not add summary requests when its local context
estimate grows. Refresh an older Runtime with
`clawbox experiment images --profile /absolute/host.json --role runtime`, adopt
`runtime.template_id`, `runtime.image_digest` and `runtime.source_image_reference` from the updated profile
in the new experiment's `environment.runtime`, and qualify it again.
Preserve the old templates and case-specific Tool mappings. This update needs
no Tool rebuild or ClawTune retraining; live inference keeps its context guards.

The following commands describe the manual-service alternative using the same
bundled source:

```bash
export SIM_VENV=/absolute/simulator-venv
python3 -m clawbox.integrations.serving_sim setup --cores 4
python3 -m clawbox.integrations.serving_sim check --cores 4
python3 -m clawbox.integrations.serving_sim smoke --cores 4 --out /absolute/native-smoke
python3 -m clawbox.integrations.serving_sim serve --scheduling-policy native \
  --cores 4 --topology 8A --trace-catalog /absolute/gpu-bundle/catalog.json \
  --k 1 --port 8000 --out /absolute/gpu-qualification
```

In another shell, qualify the joint experiment:

For a matched topology comparison, read `/v1/clawbox/simulator/info` and copy its
`topology_digest` into `inference.configuration.serving_sim_topology_digest`
before qualification. Without this optional field, the actual topology is
recorded but not compared against an expected value. Freeze the simulator
revision, tokenizer and cost-model assets separately; the topology digest
does not cover those files.

```bash
clawbox experiment qualify --baseline joint.yaml --workload workload.yaml --concurrency 1 --receipt /absolute/joint-qualification.json
```

Stop that simulator with Ctrl-C. Start a fresh service with the same settings and
`--out /absolute/gpu-formal-01`, then run the single configured arm:

```bash
clawbox --output-root /absolute/results experiment run --baseline joint.yaml --workload workload.yaml \
  --run-id joint-01 --qualification /absolute/joint-qualification.json
```

Use another fresh simulator process and output directory for each comparison
arm. Stop the service after the arm so it saves its realized inputs and validity
report. For large runs, add `--persistence final` to both qualification and formal
simulator launches to avoid rewriting all accumulated requests after every call.
The default `native` retains those intermediate reports. With `final`, use Ctrl-C
or SIGTERM after the CPU arm exits, wait for shutdown, and check that
`clawbox-persistence.json` has `finalized: true`; abrupt termination loses deferred
GPU reports. This changes reporting only, with no host apply, image rebuild or
retraining. Keep both GPU output and the CPU run directory. The CPU records actual
Tool work, VM lifecycle and transport observations; the simulator records its
predicted GPU timeline. Inspect wall-clock delivery lag before interpreting a
large-concurrency result.

For traces without reasoning counts (including the 502-trace workload), use:
```yaml
mechanisms:
  idle_reclaim: {policy: gpu, scope: agent_and_tool}
  checkpoint: {mechanism: incremental-cow, storage: tiered, residency: next-use}
  restore: {prewarm: eta, prewarm_lead_seconds: 2.0}
```
Merge these fields into the existing baseline; keep its qualified environment,
shared capacity and managed-snapshot budgets. Replace the removed `prewarm_events`
field. Validate the baseline/workload, qualify at small concurrency, then launch
with a new run ID using the commands above and the current ClawBox adapter.

The sequence is queue → prefill admission → first output token → decoding →
complete response. Hot-page preparation runs at restore; GPU phase events do not trigger a separate cache policy. GPU-side
`response_forecast` protocol 2 estimates remaining tokens from completed responses
in the same cluster. It favors similar previous-turn lengths and uses only samples
longer than the current generated prefix. A new service starts with empty history.
For engines with sufficient recent completions, it averages the live seconds
per token with the median observed over complete, uninterrupted decodes. This
keeps a short burst of tokens from advancing restore too far under pressure.
During cold start or with too few long samples the ETA is unknown. The simulator
still replays the recorded output length internally. The ETA targets native complete-response
readiness, including the simulator's return delay, excluding HTTP delivery and CPU
restore. It is not an ETA for the next Tool command.

Fresh response ETA determines which idle pairs are eligible for GPU reclaim.
The next-use policy ranks snapshot residency with this estimate.
ETA prewarm starts Runtime then Tool when remaining time is at most
the configured lead. Ordinary memory admission and Tool bridge readiness still
apply. A deferred Tool prewarm retries on subsequent fresh forecasts. Actual
response delivery always waits for Runtime readiness; Tool commands retain their
normal admission path.

For an OpenClaw run without peer handoff, check the new SSH endpoint after
each Tool restore. The worker runs the identity probe from Runtime alongside
the Tool bridge check. A successful prewarm records `native_ssh_identity_ready`
with the model request ID before `gpu_pair_prewarm_ready`. The first real Tool
command reuses the verified route. Compare the interval from model response
to first Tool start as well as the VM restore time. Use a new run ID and
qualify the updated worker. No host apply, template rebuild or retraining is needed.

Queue ETA requires a native queue/prefill estimate, recent observed queue-to-first-token
delays and a fresh engine generation rate. Prefill admission invalidates it until output
progress establishes a rate. KV waits, preemption, recomputation and expired
observations invalidate ETA; pending restores recheck it before starting.
Already-started restores finish. Missing reasoning counts need no special fallback.
Short calls may finish before a usable forecast; their actual response restores
Runtime and their actual command restores Tool.

See the [inference and GPU policy options](reference.md) for defaults and which
changes require a new run, qualification, image build or retraining.

To evaluate measured snapshot timing, merge the following into a **new copy** of
your selected baseline. The initial 2/3-second budgets below are editable starting
budgets per VM, not measured host performance. Replace them with qualification
observations when available. Successful operations update the rolling estimates.
Checkpoint and restore/readiness costs determine the minimum useful idle interval.
Measured admission waiting advances the restore lead, but does not raise the reclaim
threshold under pressure. This avoids retaining more idle VMs merely because restore
admission is congested; it does not guarantee every restore finishes before demand.

```yaml
mechanisms:
  idle_reclaim:
    policy: gpu
    scope: agent_and_tool
    cost_aware: true
  restore:
    prewarm: eta
    timing:
      initial_checkpoint_seconds: 2.0
      initial_restore_seconds: 3.0
      initial_queue_seconds: 0.0
      safety_margin_seconds: 0.5
      minimum_released_seconds: 1.0
      sample_window: 32
      quantile: 0.9
      max_concurrent_prewarms: 2
      prewarm_memory_budget_mib: 8192
      poll_interval_seconds: 0.1
```

The selected Full1280 baseline uses this adaptive ETA path as the standard policy,
with queued admission, at most 8 concurrent preparations and a 65536 MiB pair
budget. Each missing VM initially contributes 4 seconds for admission and
3 seconds for restore. Add a single 0.5-second margin for the pair.
The initial lead is 7.5 seconds for one VM or 14.5 for both. Ordinary admission
still applies. For an ETA-off comparison use `raw` in both arms because
`tool_warm` requires timed ETA.

The same baseline permits 32 total lifecycle transfers but only 8 concurrent
checkpoint or spill writes. Demand restore bypasses the smaller write limit and
uses the total lifecycle budget, so it does not wait merely because all eight
checkpoint slots are occupied. Checkpoint and restore can still contend for the
same physical storage bandwidth. Changing either limit requires a new run ID and
qualification, but no host apply, image rebuild or retraining.

For predictive storage, check first and later generations separately when
interpreting the measured costs. The controller shares samples across templates
of the same role, capacity, compression and tier in each compute domain. A
restored VM's next save uses the later-generation history. Queue estimates
still cover both generations. Use a fresh run ID and qualification on upgrade.

Choose the speculative memory budget to fit at least one intended VM pair within
the existing host budget. It counts configured Runtime/Tool capacities and remains
charged after early restore until the model response; a pair that cannot fit is
restored on demand. Native phase signals alone never invent an ETA. Expired or
unknown forecasts stop pending preparation until a fresh forecast arrives.

By default, `mechanisms.restore.timing.admission_mode: queued` lets a due
forecast join the existing restore queue while inference is still running.
To wait for an empty admission queue and enough ordinary memory for each
missing VM, set `idle_only` in a baseline copy. The dispatcher checks again
on the next poll while the forecast remains valid. Both modes retain the
ordinary memory admission checks. The prewarm concurrency and memory
bounds also cover these queued preparations. A response arriving during a
committed preparation waits for that same work; session/arm shutdown cancels an
uncommitted memory wait. Native restore already in progress is not interrupted.
Earlier speculative requests may delay later real demand or trigger pressure
reclamation, so compare full-window throughput and demand latency against
`prewarm: off` with the same resources and CPU policies. This mode has not yet
demonstrated a global throughput improvement. Use a new run ID and qualification;
no host apply, image rebuild or retraining is needed.

Use the same saved machine environment in each fresh shell:

```bash
bash scripts/clawbox --machine-env "$MACHINE_ENV" experiment validate --baseline timing.yaml --workload workload.yaml
bash scripts/clawbox --machine-env "$MACHINE_ENV" experiment plan --baseline timing.yaml --workload workload.yaml
bash scripts/clawbox --machine-env "$MACHINE_ENV" --sudo experiment qualify --baseline timing.yaml --workload workload.yaml --concurrency 2 --receipt timing-qualification.json
```

Then use the normal launch/status/abort workflow above with a new run ID. Preserve
the selected creation and GPU standards. For a mechanism comparison, use identical
checkpoint gates and inputs in the reactive and timed arms; gate-induced timing
is not production throughput evidence. Compare response-to-ready and first-Tool
latency, early-residency cost and total memory. The qualification snapshot probe
alone does not prove ETA dispatch coverage: confirm `snapshot_preparation_dispatch`
and `snapshot_response_timing` in the real replay events. Keep `restore.timing: null`
for the existing fixed-lead control; disable `cost_aware` independently for ablation.
To retain conventional pressure-driven idle reclamation, set
`idle_reclaim.policy: wait` and `idle_reclaim.cost_aware: false` while keeping
`restore.prewarm: eta` and `restore.timing`. Adaptive preparation skips resident
VM roles and rechecks residency before dispatch; a later eviction remains eligible.
With `idle_reclaim.policy: wait`, response forecasts schedule preparation without
adding extra pressure-reclaim sweeps; only the GPU reclaim policy rechecks
eligibility on forecast changes.

The selected Full1280 baseline uses `runtime_checkpoint: amortized` under
`mechanisms.idle_reclaim` to avoid checkpointing Runtime immediately before it is
needed. It keeps `scope: agent_and_tool`, `placement.resume_policy: home`, and the
measured `restore.timing` configuration. After saving Tool, Paper12 retains
Runtime if the response has arrived or no fresh forecast is available.
With `runtime_respect_prewarm` enabled, the earliest fresh median return
must be farther away than the Runtime checkpoint plus the pair's preparation
lead and the minimum released interval. Compare the actual memory release
interval with that forecast. The schema default for `runtime_checkpoint` is
`always`.
Launch with the same documented `clawbox experiment launch --baseline ...
--workload ... --run-id ... --detach` workflow and a new run ID; host apply,
image rebuilding and retraining are unnecessary. Inspect `runtime_checkpoint_decision`
alongside throughput, actual memory and checkpoint/restore service. Fewer snapshots
alone do not prove a benefit. Explicit profile/qualification checkpoints still
exercise both VMs.

It also uses `policy: gpu`, `cost_aware: true`, and `order: lru` in the same
`idle_reclaim` block. Under memory pressure, only sessions with a fresh predicted
idle interval long enough to repay measured checkpoint and restore work are
eligible. On NUMA hosts the controller ranks sampled Tools by estimated
bytes released per checkpoint second for the constrained resource. With
no NUMA measurements it uses the remaining benefit window, then LRU.
Missing or short forecasts do not trigger a checkpoint.
Inspect checkpoint frequency, restore latency and full-window throughput together.

Before guest RPCs, the native Shim gives snapshot-restored guests up to 30 seconds
to reconnect, with 2 seconds per CONNECT attempt and 200 ms between attempts
(at most 15 attempts). This accommodates the guest's 10-second RCU/NMI diagnostic
after a snapshot clock jump. Healthy restores do not wait for this deadline.
Ordinary boot retains its single attempt and 10-second deadline. This correction
requires only a host Shim rebuild and installation; keep existing Tool and Runtime
templates, qualify the changed binary, and use a new run ID.

The maintained native Shim allows up to 60 seconds for the guest container RPC
when restoring an existing task snapshot; ordinary template creation keeps its
10-second limit. Install the rebuilt Shim before qualification; guest templates
do not need rebuilding. Keep the enclosing `execution.cube_request_timeout_seconds`
above this limit (default 130 seconds). This is a deadline, not a delay or a retry.
If preparation fails, inspect `snapshot_preparation_failed` for the session,
request and original exception chain. The run still fails; preparation errors
are not treated as successful cache misses.


### Use tool forecasts in ThunderAgent

While a tool runs, the GPU can keep the conversation's attention keys and
values (KV) for the next request. The `cpu-kv` policy uses tool forecasts to
estimate when each conversation will need that cache again. It leaves the
GPU's physical cache capacity unchanged.

On the hybrid Qwen stack, a reply can still be decoding when vLLM releases
the state needed to reuse its prompt. With `reorder_kv`, the engine prefers
to keep these state blocks through decoding and the handoff to the tool.
It checks the local prefix index when the next request arrives. A return
with at least half of its prompt cached locally can pass younger cold work
in the ordinary waiting queue. Older requests regain precedence. This
changes GPU batching and leaves VM admission and task arrivals unchanged.

For the two one-time exec updates, use the following settings under
`inference.configuration.serving_sim_launch`. Omit `return_cache`, which
belongs to `joint-kv`. Keep `execution.clawtune_signals.gpu_scheduler_bridge`
enabled and `gpu_scheduler_information` at its default of `all`.

```yaml
scheduling_policy: thunderagent
collaboration_policy: cpu-kv
cpu_kv:
  reorder_kv: true
  rank_native_pauses: true
  lend_native_reservations: true
  pause_horizon_s: 5
```

Use the same baseline and workload preparation and `clawbox experiment qualify`,
`preflight`, and `run` sequence above. Select ThunderAgent and `cpu-kv` in the
launch configuration, enable `execution.clawtune_signals.gpu_scheduler_bridge`,
and use a fresh run ID. Keep the CPU policy and resource budgets identical to
the native ThunderAgent control (`collaboration_policy: off`). Inspect
`cpu_kv.counts.changed_allocations`, `decode_boundaries_bypassed`,
`return_promotions`, `regular_head_checks` and `return_watermark_steps`.
The hybrid scheduler handles requests that already hold KV blocks first.
It checks headroom again each time it looks at the ordinary queue, including
after a transfer finishes in the same step. The final two counters count
ordinary queue checks with extra headroom and steps ending with it enabled.
Multiple checks can occur in one step. Check actual local prefix hits,
transfers, time to first token and completion rates separately.
On hybrid engines, inspect `recent_handoff_blocks_bypassed` alongside the
time from one model response to the next submission. This counter tracks
free blocks spared during a short gap in CPU feedback. Such blocks remain
available when the scan runs out of ordinary replacement candidates. See the option
reference for `cpu_kv` timing and search bounds. Updating this Python policy on
an existing compatible installation needs a new run ID and qualification.
It requires no change to the host plan, template, training data or native libraries.
The bridge must use the Tool VM's live progress path for `cpu-kv` as well as
`joint-kv`. Verify numerical `tool.progress` events actually arrive in
`scheduler-signals.jsonl` before interpreting a progress ablation. Initial
`handoff.forecast` events alone do not establish progress coverage.

To isolate CPU-informed ThunderAgent pause choices, set `cpu_kv.reorder_kv: false`
and `cpu_kv.rank_native_pauses: true`. Rebuild the bundled Dynamo shim, then use
the ordinary qualification and experiment commands. This changes only native
Acting-program pause order and speculative resume eligibility; an actual GPU
request remains eligible regardless of an earlier CPU forecast. Keep the original
KV capacity for the primary comparison. This candidate also requires measured
benefit before drawing a performance conclusion.

The optional `cpu_kv.lend_native_reservations` lets an actual waiting GPU request
reclaim the native classifier's retention allowance from a freshly predicted
far-returning CPU program. It pauses only enough eligible programs to fit the
waiting request within the native resume threshold. Without waiting GPU demand,
it leaves their charges intact. It does not increase physical GPU capacity. Keep
it explicit in the run configuration and compare at the same KV budget.

For a GPU memory sensitivity study, save an explicit topology file and set
`serving_sim_launch.topology` to its absolute host path. Start from the expanded
standard topology and change card `hbm_bytes` (KV capacity in bytes) in both arms.
If a smaller KV budget cannot fit 512 Mamba states, lower `max_num_seqs` equally
in both arms (MTP k=2 supports limits up to 512). Native vLLM still checks that the
configured context length fits. Keep native step timing, record the topology file
with the run inputs, then qualify and run under new IDs. Report these settings as
a capacity sensitivity simulation, not a measurement of a different GPU model.
