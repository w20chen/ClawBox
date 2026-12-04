# Run experiments

ClawBox's supported interface is `clawbox experiment`. Each session has a
**Runtime VM**, which runs OpenClaw, and a **Tool VM**, which executes commands
in the task workspace. Complete the [host installation](installation.md) before
following this walkthrough.

For the selected kunpeng Full1280 default (main, retained collector templates,
16 GPU engines and study options off), use the maintained
[baseline](../configs/experiments/full1280/kunpeng/baseline.yaml) and
[workload](../configs/experiments/full1280/kunpeng/workload.yaml).
The [manifest](../configs/experiments/full1280/kunpeng/manifest.json) records
the selected versions and host asset locations. Historical host copies remain
frozen; use the checked-in inputs for current defaults. The CLI always
uses the explicitly supplied `--baseline` and `--workload`; it does not silently
replace older experiment inputs.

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
It also validates a configured template-sharing proof against the exact current
Tool template set. After changing cases/templates, use `prove-template-sharing`
with matching raw `--resume-result` files to reuse prior measurements, then set
`evidence.template_base_sharing_artifact` to the new proof.
It prints all failed checks with remedies and exits nonzero. It does not create
VMs or repair the host. `--json` saves the same report for audit. `launch`
rechecks transient readiness and reuses a matching qualification receipt;
otherwise it runs the existing real-VM qualification. Qualification finishes
before `--detach` returns. Readiness does not prove Full1280 performance.

On NUMA-bound hosts, LOW/HIGH watermarks protect actual free memory on the
selected compute node as well as the VM cgroup budget. For example, capacity
500 GiB and HIGH 480 GiB trigger relief when that node has less than 20 GiB free,
even if VM charges alone are below HIGH. Existing tmpfs and kernel allocations
therefore cannot silently consume the headroom. Check `local_free_bytes` and
`admission_used_bytes` in watermark events; VM resource reports still contain
only VM charges. Deploying this host-side correction needs a new qualification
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

To evaluate CPU competition from waiting VMs, edit a copy of the baseline and set
`mechanisms.runtime.pressure_control.idle_cpu_weight: 1` (default `null`, disabled).
Keep `agent.subagents: false` and `mechanisms.placement.cpu_qos_policy: off`.
This lowers both Runtime and Tool group weights only during actual model waits
or dependency-install gate waits with no executing or other ready Tool request.
Response generation and admission restore the original weights before work
resumes; the VMs remain alive and are not frozen. It does not change arrivals,
dependency-install concurrency, CPU affinity, or memory admission.
Use the host checks, `experiment qualify`, and `experiment launch` steps below
with a new run ID. No host apply, image rebuild, or retraining is needed when
the existing per-VM cgroup routing is verified. Compare full-window Tool and
model delivery throughput and check `idle_cpu_weight_changed` events; do not
interpret reduced idle CPU time alone as an application speedup.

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

### Prewarm shared template RAM

Use this optional step when multiple sessions reuse the same immutable base.
Keep the SSD originals. Install the patched native release described in
[installation](installation.md); existing guest templates remain reusable.

```bash
bash scripts/clawbox --sudo experiment base-cache init base-cache.yaml \
  --baseline baseline.yaml --workload workload.yaml --capacity-mib 8192 \
  --template YOUR_RUNTIME_TEMPLATE --template YOUR_SELECTED_TOOL_TEMPLATE
# Review the resolved files and budget in base-cache.yaml.
# If this is a Shim-only native update, install the tested build into the
# exact vmm_binary path printed by init, while the VM pool and cache are idle:
# sudo bash scripts/install-incremental-cubesandbox.sh --shim-only BUILT_SHIM INSTALLED_SHIM
bash scripts/clawbox --sudo experiment base-cache prepare base-cache.yaml
bash scripts/clawbox --sudo experiment base-cache prepare base-cache.yaml --apply
bash scripts/clawbox --sudo experiment base-cache status --verify-bytes
```

For the guest-agent reconnect correction, follow the source preparation,
Shim build and `--shim-only` installation in [installation](installation.md).
Clean the active base cache before installation, then prepare it again and
launch a new run ID with `--force-qualify`. Reuse the existing Tool and Runtime
templates.

Preparation copies each unique SSD base once to NUMA-bound, non-swapping tmpfs,
verifies its bytes and activates a fixed cache. Repeat prepare reuses an identical
cache. Keep the host idle during prepare/cleanup; do not launch VMs concurrently.
`init` reads the native XFS catalogs and does not change templates. For manually
reviewed paths, `examples/base-template-cache.yaml` shows the same plan format.
In the experiment YAML set `environment.resources.base_template_cache: required`
and use the same WARM root/node and an adequate shared-memory budget. Cached
bases count once in the existing WARM occupancy, alongside snapshots and shared
live memory. The preparation time is separate from VM arrival/creation timing.
Budget for the full RAM-file sizes of the selected unique bases, including zero
pages; allocation is completed during preparation. Unselected templates keep
using SSD. Choose the frequently reused bases that fit in WARM, leaving room
for checkpoint deltas and shared live memory.
When cases override the Tool template, select their actual template IDs; the
generic `environment.sandbox` template may not be used by any trace.

Create/restore select the WARM file only for private memory mappings. Snapshot
lineage retains the SSD identity, so COLD spill still reuses the durable base.
The cache stays fixed for the experiment; no runtime eviction is performed.
If physical template-sharing evidence was measured on cached files, regenerate
that [evidence](workloads.md#prove-template-sharing) when replacing the cache.
Use a new run ID and qualify the new native binary. After a reboot, apply the
host plan to restore WARM and rerun prepare before starting an experiment.

```bash
# After all VMs have been destroyed; preview first. SSD templates are preserved.
bash scripts/clawbox --sudo experiment base-cache cleanup
bash scripts/clawbox --sudo experiment base-cache cleanup --apply
```

If preparation was interrupted or cached files were damaged, use `cleanup --config
base-cache.yaml` to preview its owned partial files, then repeat with `--apply`
and prepare again. This never removes the source SSD templates.

For a cache-off comparison, clean up first and set
`environment.resources.base_template_cache: disabled`. Use the same new native
binary for both arms; it also buffers lineage JSON reads. Comparing an old
binary against a cached new binary would mix both changes in the result.

### Update checkpoint and restore on an existing host

On an idle standalone v0.7.0 host, prepare a new source directory with the
current patch set. Reuse the installed builder image and the existing guest
templates. Set the two storage paths below to the roots in your host plan.
After installation, set `cube_source` in your editable host plan/profile to
the new source directory so future host checks use the matching sources.

```bash
export CUBE_SOURCE_DIR="$HOME/src/CubeSandbox-lifecycle"
bash scripts/build-cubesandbox-release.sh --lifecycle-components --source "$CUBE_SOURCE_DIR" --jobs 8
sudo bash scripts/install-incremental-cubesandbox.sh --lifecycle-components \
  "$CUBE_SOURCE_DIR" "$PWD" /absolute/warm-root /absolute/cold-root
```

The installer preserves backups, updates Cubelet/Shim/runtime and the Zstd
helper, and enables managed cross-tier lineage. COLD-to-WARM reuses SSD layers;
WARM-to-COLD also shares ancestors in place: retained tmpfs pages stay in WARM,
and only newly modified pages are written to COLD. A COLD generation can therefore
depend on WARM files and cannot survive their loss. Those managed WARM layers
remain charged to the shared-memory pool for their actual allocated bytes, even
after the original snapshot package has been retired. Retiring or deleting a
checkpoint triggers a scan of both tiers. It frees pages no remaining checkpoint
or rollback record references, including pages inside shared ancestor files;
the last reference disappearing allows the managed file itself to be removed.
A running VM keeps its source checkpoint protected until it is replaced.
Reclamation runs during cleanup, not on every guest write or a background timer.
Pending publication and unregistered hardlinks conservatively retain pages.
The WARM pool refreshes freed-space accounting on its next observation (ordinary
refreshes are limited to once per second).
It requires separate WARM
tmpfs and COLD disk filesystems, no live VMs, and no active base cache. It
restarts Cubelet when its binary or settings change; rebuilding the prepared
TAP pool can take several minutes. If only Shim/runtime/helper changes, the
idle host keeps its existing Cubelet process and TAP pool.
Service startup alone is not readiness: use `experiment launch` below, which
refreshes host state and runs real VM qualification. Use a new run ID and retain
`environment.resources.snapshot_compression: zstd-page`. No guest rebuild,
kernel change or predictor retraining is needed. This update does not enable
crash rollback or peer storage; those require their matching API/Master setup.
The matching Cubelet also decodes compressed WARM victims directly on COLD,
so a full WARM pool can spill without first reserving raw expansion space.
With `checkpoint.storage: tiered`, a demand restore also moves its own paused
generation to COLD if other spillable snapshots cannot provide expansion space.
This avoids waiting for space retained by live VMs. `warm-only` keeps its capacity
wait and never falls back to disk. This host-code change requires fresh
qualification and a new run ID, without rebuilding Runtime or Tool templates.
The normal `experiment qualify` snapshot probe forces this full-WARM restore
case for compressed tiered storage and verifies both Runtime and Tool state.
Keep the configured compression helper installed at its absolute path on the
host; do not replace Cubelet while an experiment is running.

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
For explicit snapshot-branching cases, `tasks.cases[].source_reference` is a
scenario file relative to workload.yaml, including cases with `source: synthetic`.
The resolved run snapshot retains its absolute path for launch and resume.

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

Create a separate baseline per method. For C0/C2/B, copy the same reviewed
baseline and change `mechanisms.placement.tool_call_cpu_policy`. For B supply
`evidence.prediction_artifact` even when `mechanisms.admission.tool` is `off` or
`fixed`. The duration prediction and memory admission are independent consumers.
B with `off`/`fixed` accepts an unavailable memory estimate in all prediction
modes; the native model targets are retained and the projected memory estimate
is `null`. Fixed admission still reserves its configured MiB budget. Predicted
admission still requires a valid host-memory estimate. A missing duration target
skips CPU binding; invalid command identity or prediction artifacts remain errors.
Use a new run ID and qualification. For serving_sim, prepare a new bundle so its
prediction-validation receipt records the selected consumers; no host apply,
image rebuild or retraining is required for this change.
C2 and B both use `mechanisms.placement.tool_call_cpu_poll_interval_seconds`
(default 0.25 s); set it to 1 s when reproducing the historical Full C2 cadence.
Measurement frequency no longer changes this control interval.

For predicted memory admission set `mechanisms.admission.tool: predicted` and
provide an independently validated prediction artifact. For fixed admission set
`static_tool_memory_mib` in the same admission group to an explicitly calibrated
MiB value. No implicit `auto` calibration changes the baseline. The reference
contains [prediction options](reference.md#prediction-and-evidence); training
uses `experiment train --help` and requires separate training evidence.

Future WARM/tiered baselines use `mechanisms.checkpoint.residency: next-use`;
keep `lru` and `value` only for explicit comparison arms. Set storage
`tiered`, and idle reclaim `wait` or `gpu`; use `inference.backend: serving_sim`.
Both Tool-only and pair scope are supported. Prewarming is separately selected by
`mechanisms.restore.prewarm: eta` with `prewarm_lead_seconds: 2.0`;
the default `off` leaves restore reactive. The lead is an explicit restore-time
budget including margin, not an automatically measured restore cost. Native snapshot, WARM budget and measured
snapshot support prerequisites still apply; no borrow/checkpoint cost model is
used. See [option relationships](option-relations.md).

Keep `mechanisms.coordination.action_selection: context-first`. Tool admission
and active Tool progress first try to borrow shared memory for that Tool, then
may checkpoint one safe idle model-wait Session. Periodic/model-wait pressure
uses the reverse order. Each path tries each action at most once, and an active
requester is excluded from checkpoint fallback. Changing either residency or
coordination policy requires a new run ID, but no image rebuild or retraining.

Retain the verified kunpeng creation environment unless studying a component of
it. The historical creation reference is provenance, not a loadable new input.
Transcribe its verified environment and selected mechanism values into a baseline;
do not overwrite that reference or regenerate its templates merely for this change.

## 4. Set arrival and execution limits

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
```

Set the named token environment variable in the shell running the experiment;
omit `token_env` if the receiver requires no credential. The secret is passed
to Runtime VMs and is not written into the frozen experiment configuration.
ClawBox permits the configured receiver destination in Runtime network rules.
Run the normal `experiment validate --baseline baseline.yaml --workload workload.yaml --inputs`,
qualification and launch sequence with a new run ID. Changing only signal
settings needs no host apply, image rebuild or retraining after the updated
Runtime is installed. An unset endpoint disables external publication.

`admission_eta` (default `true`) includes host admission waiting in Session ETA
for host-live shell tools. Install the updated Runtime adapter and a Tool image
whose bridge supports execution progress events; qualification checks this and
reports when an image rebuild is needed. It records policy HTTP arrival through
the Tool bridge's execution-start notification, including worker queueing,
memory/CPU admission, dependency-install limits, VM restoration and SSH startup.
Only after that boundary does it subtract elapsed execution time from the KB
duration. The start notification follows guest payload release, so its delivery
latency remains a timing error; it is not a synchronized guest timestamp.

Waiting estimates learn online within the current host policy domain, comparing
queue depth/age, active workload, measured memory pressure, requested memory,
restoration and dependency limits. Ongoing waits count as censored observations;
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

`execution.dependency_install_concurrency` belongs to the baseline and defaults
to `null` (unlimited). An explicitly saved positive limit is preserved. A small
limit can serialize package installation independently of VM or Tool admission;
`describe` shows the effective setting.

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
The runtime memory controller retains memory protection for these groups,
but does not apply CPU release boosts to idle BE groups.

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

For a four-replica placement study, configure `execution.tool_placement` with
the measured target inventory, recorded prefix sequence, and host-specific CPU
layouts described in the [option reference](reference.md#tool-placement-study).
Use one parent session slot per group, on cores outside every replica layout.
Groups reserve disjoint domains, including their parent slots. The default
`isolation_domain: llc` reserves outer LLC domains; `cluster` permits more groups
on disjoint hardware clusters that still share the upper LLC. List groups in
parent-slot order. Set `repetitions: 1` for one packed/spread pair per tool;
this gives no estimate of repeat variability.

After a run, summarize preserved trials with
`python scripts/analyze-tool-placement.py RUN_ROOT --output NEW_DIRECTORY`
(requires NumPy, SciPy and Matplotlib in the analysis environment). The output
includes raw paired timing summaries, standalone plots and memory-footprint
strata. Nonzero exits and network/environment flags remain visible; mismatched
exit outcomes are excluded from timing comparisons. Memory footprint is a proxy
and does not directly measure the cache working set.
The `clean_success` subset also excludes network-command candidates, including
common install/download commands detected in the saved command text. This
conservative screen does not prove that a download occurred.
The summary also separates profiling run IDs, so baselines collected under
different isolation settings can be reviewed separately.
Keep resident VMs and admission/runtime control off. Launch the edited YAML with
the usual `clawbox experiment launch placement.yaml --run-id UNIQUE_ID` command.
Qualification checks native snapshot forks, memory/filesystem restoration and
four-event PMU coverage; normal corpus smokes check image and SSH capability.
Every selected tool is reached through its recorded prefix. Its pre-tool snapshot
is reused for paired trials, with fresh replicas each time. Native snapshots are
released after those trials; invocation inputs, boundary/state witnesses, raw
measurements and snapshot identities remain under the run's `tool-placement`
directory. This needs a new run ID and qualification, but no image rebuild,
retraining, or host apply when the configured CPU/NUMA pools already exist.

`execution.sandbox_create_concurrency` defaults to 8 VM pairs. Preparation and
actual creation have separate limits of this size, so waiting for memory does
not occupy an actual-create slot. Tool calls have no corresponding global
single-worker limit. See [execution options](reference.md#execution) for Cube
request, lifecycle-transfer, package-install, and Runtime readiness limits.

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

To evaluate partial RAM reclaim while retaining an idle VM, add
`execution.idle_page_reclaim: {max_mib: 256, min_run_kib: 4, min_reclaimed_mib: 32}`
to a baseline with `agent_and_tool` idle reclaim and incremental-cow COLD backing.
Install the updated native Shim on an idle host using the installation workflow,
then run the usual `clawbox experiment qualify --baseline BASELINE --workload WORKLOAD`
and `clawbox experiment launch --baseline BASELINE --workload WORKLOAD` commands
with a new run ID. Qualification must include `idle_page_reclaim_verified: true`.
Inspect `idle_page_reclaimed` events: `rebased_bytes` is written/remapped data,
whereas `observed_reclaimed_bytes` is net cgroup relief. Insufficient relief or
continued pressure uses ordinary whole-VM checkpoint. Set the field to `null`
for the control, retaining the same memory budget and native binary.
The implementation selects large contiguous private ranges first and writes
compact backing files. It limits mappings to the available VMA budget; a VM
with no mapping headroom uses the ordinary checkpoint path.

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

For a small, directed snapshot-page access study, add an explicit profiling
block and launch through the same experiment command:

```yaml
execution:
  snapshot_page_profile:
    case_ids: [tobymao__sqlglot-3842]
    roles: [runtime, tool]
    interval_seconds: 2.0
    max_windows_per_generation: 1800
    force_model_wait_checkpoints: true
    checkpoint_tiers: [warm, cold, warm]
```

Run one session at a time so another VM cannot reference the same shared Base
PFNs during a page-idle window. The forced option uses real model waits and the
ordinary pair checkpoint/restore path, but deliberately changes snapshot timing;
do not compare its throughput with a formal run. Leave the whole block absent
for normal experiments. Launch must use `--sudo`; validation fails before VM
arrival when the kernel page-idle bitmap or pagemap access is unavailable. The
result's `page-access` directory contains compressed exact per-page
`accessed_windows` and `present_windows` arrays plus the lineage/range map.

To run task-independent GPU-event page preparation, add:

```yaml
execution:
  snapshot_page_management:
    mode: gpu_event
    candidate_source: shared_lineage
    trigger_event: prefill_start
    prefetch_budget_mib: 1024
    per_vm_prefetch_mib: 32
    max_inflight_mib: 128
    io_workers: 2
    candidate_chunk_kib: 128
    batch_window_milliseconds: 25
    prefetch_bandwidth_mib_s: 256
    max_ranges_per_vm: 512
    signal_max_age_seconds: 5
```

No case list, workload name, access profile, or generated hotset is used. The
controller resolves each VM's current incremental lineage newest-first, removes
ancestor page versions overwritten by a newer layer, and batches imminent COLD
restores for 25 ms. Physical ranges are ranked by the number of waiting VMs that
reference the same device/inode/offset divided by bytes newly read. Equal-value
ranges use a deterministic hash order, avoiding a file-prefix bias. One physical
read can therefore prepare all waiters sharing an immutable ancestor, while
private deltas naturally rank lower.

This mechanism expands the ordinary zstd-page snapshot early, preserves its
compression-reuse manifest, and reads the bounded selection into the Linux page
cache. WARM accounting and lifecycle state remain unchanged; demand restore
cancels that VM's remaining benefit. `per_vm_prefetch_mib` limits bytes selected
for each waiter; `prefetch_budget_mib` and `max_inflight_mib` bound concurrent
working set and reads. Use a new run ID. This requires
`serving_sim`, snapshot pause and incremental-COW COLD/tiered storage. Wait/GPU
selection, either scope and compressed/uncompressed snapshots are supported.
No image rebuild or host apply is required.
Leave the block absent for the baseline and normal experiments.

For preparation that survives a GPU event arriving before checkpoint completion,
use the following block in a copy of the same baseline. Keep the workload and
host budgets fixed, then use the resolve/validate/launch sequence below with a
new run ID. Full-VM prewarm remains a separate choice.

```yaml
mechanisms:
  restore:
    prewarm: 'off'
    prewarm_lead_seconds: 2.0
    promotion: 'off'
execution:
  snapshot_page_management:
    mode: state_driven
    runtime_trigger_event: prefill_start
    tool_trigger_event: first_token
    candidate_source: shared_lineage
    prefetch_budget_mib: 1024
    expansion_budget_mib: 1024
    per_vm_prefetch_mib: 32
    max_inflight_mib: 128
    io_workers: 2
```

The state-driven mode prepares data while the VM remains paused. It remembers
accepted phase boundaries until the actual model wait ends and rechecks when
the checkpoint commits. Runtime and Tool use separate boundaries; choose
`tool_trigger_event: disabled` for a Runtime-only preparation arm. Selected
`prewarm: eta` cancels preparation when a fresh response forecast enters the
configured restore lead time and full VM restoration starts.
`promotion: off` avoids whole-lineage copying on demand; `if_fit` explicitly
reproduces the earlier next-use promotion behavior and also works with LRU.

`expansion_budget_mib` limits outstanding prepared expansion allowances; read
budgets do not pin or bound Linux's total page cache. Compare demand-only and
state-driven arms with the same physical memory/CPU budget and normal cache
behavior. Check preparation completion/cancellation, response-delivery wait,
first Tool completion and throughput. Application prefetch bytes alone do not
prove SSD I/O savings. These changes require a new run ID, but no host apply,
guest rebuild or ClawTune retraining.

For a source-of-benefit experiment that must not depend on incidental memory
pressure, set `execution.snapshot_checkpoint_gate` identically in a demand arm
and a preparation arm. Select the same `case_ids` and finite `checkpoint_tiers`;
leave `snapshot_page_management` null only in the demand arm. Run counterbalanced
AB/BA order, use `snapshot-storage reset-cache --apply` before every arm, and
compare matching COLD generations. This gate intentionally changes when selected
sessions checkpoint, so it isolates preparation/decompression from the demand
path but is not production-throughput evidence.

### Tool access history without a second page cache

Use `tool_access` to learn pages referenced during Tool calls. The tracker arms
Linux page-idle before returning admission and samples it after the SSH process
has exited, before making the Tool reclaimable. It keeps the last few completed
windows across snapshot generations. Overlapping calls on one Tool form one
window. Runtime is not tracked by this mode; its preparations are skipped.

`pinned_page_cache` retains the selected SSD file pages with read-only shared
mappings and `mlock`, and verifies placement on the configured shared NUMA node.
It creates no tmpfs copies or alternate RAM lineage. Restored VMs use the same
inode pages through their ordinary private mappings; writes still use CoW.
LRU eviction releases the lock and mapping. File-cache discard is advisory:
still-resident pages continue to count against the physical node ceiling.

Start from a copy of your baseline and keep its workload unchanged. Edit these
fields, retaining the other environment and mechanism settings:

```yaml
environment:
  resources:
    snapshot_compression: none
    base_template_cache: disabled
mechanisms:
  shared_memory:
    borrow: 'off'
  checkpoint:
    storage: disk
    residency: lru
  restore:
    promotion: 'off'
    prewarm: 'off'
execution:
  snapshot_page_management:
    mode: state_driven
    candidate_source: tool_access
    backend: pinned_page_cache
    access_history_steps: 3
    candidate_chunk_kib: 4
    prefetch_merge_kib: 1024
    prefetch_budget_mib: 64
    per_vm_prefetch_mib: 32
    max_inflight_mib: 64
    max_ranges_per_vm: 8192
    warm_cache_mib: 64
    warm_cache_max_mappings: 4096
    shared_node_limit_mib: 262144  # example only: review your actual node occupancy
```

`warm_cache_mib` is a reservation inside the existing WARM budget. Separately,
`shared_node_limit_mib` is the maximum physical use of the **whole shared NUMA
node**, including ordinary SSD page cache, pinned pages, kernel memory and other
occupants. Pinned pages are counted once. Select this ceiling using the node's
current `MemTotal` and `MemFree`, not its installed capacity alone:

```bash
grep -E 'MemTotal|MemFree' /sys/devices/system/node/node2/meminfo
```

Replace `node2` with `environment.resources.warm_numa_node`. Keep the same
physical ceiling, compute budgets, CPU placement and workload across comparisons.
If measured occupancy plus the unused pin reservation cannot fit, qualification
fails with the capacity remedy; preparation skips when later pressure consumes
that headroom. A physical ceiling breach fails the experiment.

This mode requires a 4 KiB-page Linux host with `CONFIG_IDLE_PAGE_TRACKING`, root
access to pagemap/kpageflags, `libnuma.so.1`, permission to lock/migrate pages and
the existing native file-backed incremental restore. It does not support copy
restore, compressed snapshots, peer SSD domains, live shared-memory borrowing or
the separate template cache. Keep diagnostic `snapshot_page_profile` disabled.
No kernel, Shim or guest-template rebuild is needed on a host meeting these
prerequisites. Changing the mode requires a new run ID and fresh qualification;
it requires no ClawTune retraining or host apply unless host prerequisites change.

Save `CLAWBOX_NOFILE_LIMIT=65536` in your selected `machine.env` before using
the wrapper in a fresh shell (the login hard limit must permit it).

```bash
bash scripts/clawbox --sudo experiment validate --baseline hotset-baseline.yaml --workload workload.yaml
bash scripts/clawbox --sudo --output-root /data/hotset-check experiment qualify --baseline hotset-baseline.yaml --workload workload.yaml --concurrency 1 --receipt /data/hotset-check/qualification.json
bash scripts/clawbox --sudo --output-root /data/hotset-runs experiment launch --baseline hotset-baseline.yaml --workload workload.yaml --run-id hotset-study-001 --qualification /data/hotset-check/qualification.json
```

Qualification checks known read-only and untouched guest pages, two incremental
generations, restored contents, and identical physical pages in the keeper and
VM mappings. It does not prove Full1280 throughput. Inspect
`snapshot_tool_access.service_seconds` and `thread_cpu_seconds`: scanning runs on
the Tool boundary and its cost must be included in results.

For a matched retention control, change only `backend` to `page_cache`. With
`tool_access`, that control selects and places the same hot pages but releases
the lock after preparation, leaving normal Linux replacement enabled. Compare
first-Tool latency, actual SSD I/O, physical memory and collection overhead;
`read_bytes` here means newly resident file-cache bytes, not device I/O.
`cache_copied_bytes: 0` and same-inode/PFN qualification distinguish this mode
from the existing copied `warm_blocks` backend. Do not use global `drop_caches`.

The access signal is conservative: shared physical aliases can inherit another
VM's accesses, and a host compound page is tracked as one folio. A newly faulted
or replaced page is included conservatively. These are real access-window
observations, not exact per-VM instruction counts or 4 KiB heat within a hugepage.
Unobserved VMs skip speculative preparation; there is no resident-page fallback.

### Expendable WARM blocks with learned restore footprints

Use this mode when the experiment studies bounded DRAM caching separately from
authoritative snapshot placement. Keep checkpoint state on SSD and select the
following fields in a copy of the baseline:

```yaml
mechanisms:
  checkpoint:
    storage: disk
  restore:
    promotion: 'off'
execution:
  snapshot_page_management:
    mode: state_driven
    runtime_trigger_event: prefill_start
    tool_trigger_event: first_token
    backend: warm_blocks
    candidate_source: restore_resident
    warm_cache_mib: 1024
    warm_cache_vmm_binary: /data/cubelet/root/component_versions/cube-shim/v0.7.0-clawbox-standalone/bin/containerd-shim-cube-rs
    observe_after_seconds: 1.0
    prefetch_budget_mib: 1024
    max_inflight_mib: 128
    per_vm_prefetch_mib: 32
    candidate_chunk_kib: 128
```

Set the binary path to the installed version on your host. The WARM pool must
already be applied as NUMA-bound tmpfs with `noswap`; changing its size or NUMA
node requires `experiment host apply`. Build the current native patch set using
the installation walkthrough in [installation.md](installation.md). On an idle
host, install just the resulting Shim with the maintained installer:

```bash
sudo bash scripts/install-incremental-cubesandbox.sh --shim-only \
  "$CUBE_SOURCE/CubeShim/target/release/containerd-shim-cube-rs" \
  "$INSTALLED_SHIM"
bash scripts/clawbox --sudo experiment qualify \
  --baseline baseline.yaml --workload workload.yaml --concurrency 2 \
  --receipt qualification.json
```

`restore_resident` reuses observations only within the same VM lifecycle, across
checkpoint generations. A new VM starts with lineage candidates even if another
VM uses the same template. This avoids treating unrelated private guest addresses
as a common working set. The observation remains a resident-page estimate, not
page-access heat. To compare block sizes, set `candidate_chunk_kib` to `64` or
`128` while keeping byte budgets fixed; small blocks can also hit
`max_ranges_per_vm`, so report actual selected bytes. These selection changes need
a new run ID and qualification, but no host apply, image rebuild or retraining.

For page-sized selection with batched reads, use `backend: page_cache` and
`candidate_source: restore_resident`, set `candidate_chunk_kib: 4` and
`prefetch_merge_kib: 64`. Keep the same byte budgets and set
`max_ranges_per_vm: 8192` to allow up to 32 MiB of 4 KiB candidates. Selection
precedes merging: no unselected neighboring pages are read. Compare
`selected_range_count` with `prepared_io_range_count` and `read_bytes`; fewer
preparation calls do not establish fewer physical SSD reads or faster execution.
After a footprint has been observed, only its addresses are intersected with the
current lineage before constructing page candidates. Spare budget is not filled
with unobserved pages. `profile_filtered_candidates` reports this path. This
avoids enumerating every page of a multi-GiB snapshot for a small observed set.
Before the first observation, this mode reports `working_set_unobserved`, performs
no speculative reads, and learns the footprint after the normal demand restore.
This still uses the present-PTE footprint rather than measured access frequency.
Qualify this baseline using the command above before running a new experiment.
For this mode, qualification records `merged-prefetch-proof.json` with actual
preparation reads and cross-generation footprint reuse, alongside guest-state
and Runtime RAM checks. This is functional evidence, not a throughput benchmark.

The installer reports a backup and rollback command. Qualification checks actual
WARM file mappings, Runtime RAM/PID survival, a mutation to zero pages, a second
incremental checkpoint, then restore after removing the expendable copies.
`warm-cache-proof.json` records these checks under the native snapshot probe.
Normal session cleanup releases pins; successful arm cleanup removes its cache
directory. Failed cleanup is reported and retains the evidence instead of
crediting space that may still be mapped.
After an interruption, `experiment abort RUN_ID` (or `experiment cleanup RUN_ID`
after the worker has stopped) also removes that run's abandoned block-cache
directory. It rejects still-mapped files or unexpected directory entries and
preserves other runs' caches and authoritative snapshots outside the owned cleanup.

The cache budget is part of the shared memory budget, not extra memory. Compare
`backend: page_cache` and `backend: warm_blocks` with identical host budgets,
reclaim policy and LLM timing configuration. Compare demand and ETA restore with
the same cache backend to isolate scheduling. Inspect `cache_published_bytes`,
native `memory.restore_warm_blocks`, `learned_selected_bytes`, cache eviction,
`snapshot_working_set_observation`, response waiting, throughput and actual NUMA
memory. Published/mapped bytes do not by themselves establish speedup or physical
SSD reads saved. No image rebuild or ClawTune retraining is needed.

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
the deadline retries notifications only. Changes to images, replay behavior or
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
VM cannot inherit an old connection. Set it to `0` to force a fresh handshake per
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

For template-aware placement, prepare reusable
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

## Local SSD domains and peer restore

Use two independent SSD-backed XFS pools for compute nodes `node0` and `node1`,
and the existing NUMA-bound shared-DRAM pool for WARM snapshots, base RAM and
live borrowing. The peer network transports missing immutable objects over TCP.
The destination imports the complete snapshot into its native storage domain
before restoring it. A single host with two NUMA nodes is a logical-node study;
it does not establish performance across two physical machines.

Start with the [installation workflow](installation.md), then apply the ordinary
host plan on an empty VM pool. After reboot, run
`sudo bash scripts/recover-cubesandbox-after-reboot.sh 1200` and repeat host apply
before writing WARM data. Install matching domain-capable CubeAPI, CubeMaster,
Cubelet and SDK components before preparing replicas.

Create an editable peer host plan:

```bash
bash scripts/clawbox experiment snapshot-storage init peer-host.yaml
```

Replace every `REVIEW` value with observed host facts. Set each backing filesystem
UUID, image path, mount, capacity, CPU/NUMA domain and unused namespace/address.
TCP helpers use the same declared CPU sets and local NUMA memory policy as their
logical compute node; install `numactl` before applying the plan.
Set each node's `direct_io: true` for SSD performance measurements so the outer
loop backing file cannot satisfy COLD reads from another page cache. Apply
verifies the actual loop-device setting. Reset inner SSD file residency before
matched arms as described below.
Choose capacities after counting all template RAM, PMEM images, kernel, frozen
rootfs, snapshot generations, live CoW growth and transfer staging. The pools
must remain below Cube's 85% rejection threshold, with additional free space on
each backing filesystem. `apply` preallocates the new image; it does not format
an existing disk or replace an existing image. The generated `peer-host.yaml`
contains the editable fields; fill in the actual filesystem identities and
available capacity before applying it.

If available capacity is inside a linear LVM XFS filesystem, first inspect its
physical allocation groups. Two arbitrary files on that filesystem do not prove
independent SSDs:

```bash
bash scripts/clawbox --sudo experiment snapshot-storage inspect-backing \
  --backing-device /dev/mapper/REVIEW > backing-inspection.json
bash scripts/clawbox --sudo experiment snapshot-storage reserve-image \
  --image /REVIEW/node0.image --capacity-mib 1572864 \
  --backing-device /dev/mapper/REVIEW --physical-device /dev/REVIEW_SSD0 \
  --allocation-group REVIEW_FIRST --allocation-group-end REVIEW_LAST \
  > node0-reservation.json
```

Review the observed free space and choose groups wholly on the intended SSD.
Repeat with a different SSD and a new image for node1. The command reserves and
initializes only new owned files; it never writes directly to filesystem blocks.
If chunk preparation stops, repeat its command with
`--resume-receipt /path/to/the/image.allocation-ID.json`; it verifies and retains
completed chunks before continuing.
Wait for both results to say `status: verified`, then add their `physical_device`
and `receipt` paths as each node's `physical_device` and
`image_allocation_receipt`. Set `backing_mount` to the actual common filesystem
mount and retain its UUID. The shared filesystem metadata/log must be reported
as a single-host limitation even though all pool payload extents are disjoint.

```bash
bash scripts/clawbox --sudo experiment snapshot-storage check peer-host.yaml
bash scripts/clawbox --sudo experiment snapshot-storage apply peer-host.yaml
bash scripts/clawbox --sudo experiment snapshot-storage qualify-network peer-host.yaml \
  --output network-qualification.json
```

The network test temporarily uses a lower rate to check that two overlapping
transfers share one directional limit, then restores the configured rate. Its
fixture timings are transport qualification, not workload performance. The
configured Mbit/s is an upper bound; report the measured rate separately.
Run this check before workload measurements. It uses two temporary 128 MiB
objects by default, verifies concurrent duplicate requests transfer an object
only once, records interface bytes, and removes its fixtures. `--output` must
name a new file; `--size-mib` changes each object's size within 16–1024 MiB.

Before preparing templates, complete the existing-host build/install sequence in
[Add two local SSD storage domains](installation.md#add-two-local-ssd-storage-domains).
It includes both the matching peer components and the patched versioned Shim:
`--peer-components` alone leaves the installed Shim unchanged. Direct COLD
checkpoints require the patched Shim's `fadvise64` seccomp permission. Install
the peer components first to preserve the complete original backup, then clean
the active base cache and use `install-incremental-cubesandbox.sh --shim-only`
with the built and installed versioned paths shown there. Keep the host idle
through installation and cache preparation; reprepare the cache after changing
the Shim because the registry records its binary identity.

Prepare the exact Runtime and case-specific Tool templates. Supply the native
control socket configured at installation and a new receipt filename:

```bash
bash scripts/clawbox --sudo experiment snapshot-storage prepare peer-host.yaml \
  --control-socket "$PEER_CONTROL_SOCKET" \
  --template "$RUNTIME_TEMPLATE" --template "$TOOL_TEMPLATE_A" --template "$TOOL_TEMPLATE_B" \
  --receipt template-preparation.json
```

Preparation defaults to one template at a time. Add `--workers 4` to prepare four
templates concurrently when importing a larger case set; immutable objects shared
by templates are copied once per SSD. This changes preparation throughput only,
outside the measured replay, and requires a new receipt filename. It does not
limit experiment sessions or change their arrivals. Repeat preparation completes
missing component version files in owned packages while preserving existing RAM
base paths used by an active base cache.

Copy the applied receipt's `storage` fields into
`environment.resources.snapshot_scheduling_storage`, add `host_receipt` and
`native_control_socket`, and match its node IDs to `compute_nodes`. Set the
experiment's WARM budget no larger than the applied pool. A global
`cold_snapshot_root` is unnecessary: each node uses its local domain. Keep
`execution.snapshot_branching` unset for ordinary replay traces.

Use `mechanisms.idle_reclaim.policy: wait` with `scope: agent_and_tool` and
`mechanisms.placement.resume_policy: home`, `load-aware`, or `cost-aware`.
All three use the same snapshot and transfer machinery. Migration is permitted
only when both roles are fully paused and no conflicting Tool claim or lifecycle
operation remains. Runtime resumes before model-response delivery; Tool resumes
on its next actual request. Cost-aware selection additionally requires measured
`restore_costs` with provenance. Calibrate before freezing the comparison; do not
change replay times or arrivals between arms.

For a shared base cache, run `experiment base-cache init base-cache.yaml
--baseline baseline.yaml --workload workload.yaml --template ID --capacity-mib N`,
review the plan, then `experiment base-cache prepare base-cache.yaml --apply`.
Peer initialization resolves RAM in both domain catalogs. `aliases` maps each
template to its other SSD RAM paths; preparation verifies identical content and
registers both local identities against one charged WARM file.

Continue with `validate --inputs`, `doctor --probe-vm`, `qualify`, `launch
--qualification ... --run-id NEW_ID`, `status`, `collect`, and `report` as in the
ordinary workflow above. Qualification verifies bidirectional restore and target
backing files, WARM-to-COLD relocation, and a subsequent native checkpoint
directly into COLD followed by Runtime-first recovery. These exercise distinct
paths. Separately run an ordinary trace calibration to establish actual
pressure and migration opportunities; the short qualification replay does not
establish those conditions. Freeze replica inventory and costs before running
the policy comparison.

For a bounded comparison, set `submission.measurement_window_seconds` identically
in every arm and inspect `peer-summary.json` after `collect` and `report`.
A planned cutoff can leave the general run status `failed`/`TimeoutError`;
check that the measurement window closed at its cutoff, the peer report marks
`fixed_window_observed: true`, and VM cleanup is verified. Keep unfinished
sessions in the denominator; an early infrastructure failure is not usable as
a full-window throughput result.
The peer report counts agent-tool SSH operations, including command execution
and filesystem operations; backend-maintenance is excluded. Do not interpret
that rate as LLM tool calls or completed traces per second.
VM CPU samples count increments after the first verified cgroup observation;
pooled counters can contain earlier usage. Missing or reset counter intervals
are unknown, recorded as `unobserved_counter_intervals` in `peer_cpu_sample`
events and `memory_sample.peer_cpu`, rather than zero CPU.
Audit older per-node CPU results before comparison if their recorder did not
establish this baseline.

After aborting or finishing a run, stop its worker and wait for VM cleanup.
Use that run's ID as `RUN_ID`, then preview and apply replica cleanup before
the next comparison. This requires an idle VM host and no active peer transfers:

```bash
bash scripts/clawbox --sudo experiment snapshot-storage cleanup-replicas peer-host.yaml \
  --run-id "$RUN_ID" --control-socket "$PEER_CONTROL_SOCKET"
bash scripts/clawbox --sudo experiment snapshot-storage cleanup-replicas peer-host.yaml \
  --run-id "$RUN_ID" --control-socket "$PEER_CONTROL_SOCKET" --apply
```

Native references are released before deleting that run's replicas. Prepared
templates, other runs, and objects with remaining references are retained.
Record the retained template/WARM inventory when preparing the next comparison;
replica cleanup does not reset the shared base cache.

For matched cold-SSD comparisons, run cache reset after qualification and
replica cleanup, immediately before each formal arm. Preview first, then apply:

```bash
bash scripts/clawbox --sudo experiment snapshot-storage reset-cache peer-host.yaml
bash scripts/clawbox --sudo experiment snapshot-storage reset-cache peer-host.yaml --apply
```

This requires the applied owned mounts, an idle VM host and no active peer
transfers. It syncs and requests page-cache eviction only for regular files
inside the two SSD pools and their exact owned loop-image files, counting
device/inode identities once. Inner files are synced first, then the backing
images; their requested bytes and residency are reported separately. This also
removes eligible preparation remnants when formal loops use direct I/O. Shared WARM bases remain
warm; original templates outside the pools are untouched. The output reports
requested bytes and actual `mincore` resident-page counts before/after without
reading file contents. Eviction advice is not guaranteed: compare the measured
remaining residency and retained template inventories across arms before
claiming equal starting conditions. Save each command's JSON with that run's
evidence. Reset requires no image rebuild, retraining or new host apply; every
comparison arm still uses a new run ID.

When finished using the peer pools, preview and apply host cleanup:

```bash
bash scripts/clawbox --sudo experiment snapshot-storage cleanup peer-host.yaml
bash scripts/clawbox --sudo experiment snapshot-storage cleanup peer-host.yaml --apply
```

Cleanup stops owned helpers, removes their network namespaces and unmounts the
owned loop pools. It preserves images, results, original templates and the
shared-DRAM mount. Repeating `apply` recovers the saved pools and helpers, and
loads changed helper code after verifying that no peer transfer is active.
Storage identity/capacity changes require a new pool/plan; shaping changes require
apply and a new run ID. Scheduling/budget edits require a new run ID, not guest
image rebuild or ClawTune retraining. Native interface changes require matching
component installation and fresh qualification.

Historical branching results remain **Simulated Cross-Node Restore**: their
copied files were not consumed by Cube. They cannot serve as peer-restore
evidence. The former NFS host-plan schema is not accepted by this workflow.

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

```bash
clawbox experiment validate --baseline joint.yaml --workload workload.yaml --inputs
```

Leave `CLAWBOX_SIM_API_KEY` unset for a local simulator without authentication,
or set it to the simulator's configured key. Remove any provider-specific
`inference.configuration.clawtune_config` from this spec, since that field
overrides direct model and endpoint settings.

If you select a different set of cases, its reusable template-sharing proof must
match that exact Tool template set. Set `evidence.template_base_sharing_artifact`
to `null` to let qualification verify the selected templates with real VMs.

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

Keep the GPU repository unmodified. Run the ClawBox-owned launcher from the
ClawBox checkout (or use the installed `clawbox-serving-sim` command). It imports
the original simulator application, adds ClawBox management routes, and attaches
current-request process-identity metadata to chat responses. Native token timing,
model outputs and per-session signals remain owned by the simulator. ARM dependency selection,
tokenizer-cache reuse and `GLOO_SOCKET_IFNAME=lo` belong to this launcher;
an explicit interface setting is preserved. No upstream source patch is applied.
Reserve its actual CPU budget separately from experiment VM CPUs.
`--cores` bounds real simulator CPUs; `--topology` selects simulated GPUs.

For sim-release `ab16142d9835052d5966f3c19679ce6d22789004`, upgrade using a new
GPU checkout and a separate simulator environment; retain the previous checkout,
environment and run outputs. Clone on Linux to preserve native build scripts:

This exact commit is required: startup rejects another revision or tracked
source edits. The integration does not send CPU feedback to the GPU scheduler;
model requests, GPU progress signals, response forecasts and ClawTune continue
to operate. Changing the GitHub branch does not update existing host checkouts;
set `sim_root` in a new baseline revision and qualify it.

```bash
git clone --branch sim-release https://github.com/HCAHOI/agent-sched-bench-gpu.git /absolute/agent-sched-bench-gpu
git -C /absolute/agent-sched-bench-gpu checkout --detach ab16142d9835052d5966f3c19679ce6d22789004
export SIM_VENV=/absolute/simulator-venv
python3 -m clawbox.integrations.serving_sim setup --sim-root /absolute/agent-sched-bench-gpu --cores 4
python3 -m clawbox.integrations.serving_sim check --sim-root /absolute/agent-sched-bench-gpu --cores 4
```

Use your authorized Git transport for this repository. Setup builds the new
Rust simulator extension and the native shims. Existing pinned tokenizer caches
can be reused. Point the new experiment at this checkout/environment and use a
new run ID with fresh qualification; the simulator upgrade alone needs no VM
image rebuild, host apply or retraining.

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
      sim_root: /absolute/agent-sched-bench-gpu
      venv: /absolute/simulator-venv
      trace_catalog: /absolute/gpu-bundle/catalog.json
      tokenizer_dir: /absolute/downloaded-tokenizer-snapshot
      cache_dir: /absolute/existing-simulator-cache
      hf_hub_cache: /absolute/huggingface/hub
      cpu_affinity: [240, 241, 242, 243]
      cores: 4
      topology: 8A
      decode_time_scale: null
      tpot_ms: null
      cluster_count: 1
      routing: sticky_balanced_by_case
      persistence: final
      nofile: 65536
      startup_timeout_seconds: 180
      shutdown_timeout_seconds: 720
```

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

The default Full1280 baseline uses two independent `8A` clusters, exposing 16
A-role engines with native calibrated token timing. This is the selected
moderate-pressure point: prior observations showed more LLM contention than 32
engines without the persistent queue growth seen with 8 engines. Capacity is
still finite;
check observed queueing before describing the LLM tier as unconstrained. This
explicit baseline setting does not change the generic single-cluster schema
default or existing frozen experiments:

```yaml
    base_url: http://127.0.0.1:18096
    serving_sim_launch:
      # Keep the path/cache fields from the managed example above.
      cpu_affinity: [240, 241, 242, 243, 244, 245, 246, 247]
      cores: 8
      topology: 8A
      cluster_count: 2
      decode_time_scale: null
      tpot_ms: null
      routing: sticky_balanced_by_case
      startup_timeout_seconds: 600
```

On kunpeng, the current default baseline and matching workload are
`configs/experiments/full1280/kunpeng/baseline.yaml`
and `workload.yaml` in the same directory. Use these as `--baseline` and
`--workload` in the preparation workflow above, retain the creation standard,
and use a new run ID. `launch` qualifies the changed inputs before running;
configuration validation alone does not qualify the 16-engine baseline.
This selects main's retained collector templates and synchronous KB. Python
preload and authenticated SSH reuse remain enabled. Native-client and HTTP-pool
candidate implementations are not included in this main. Optional snapshot
timing, prewarm, page management, partial page reclaim and idle CPU weighting
are explicitly disabled; Runtime checkpoint remains `always`. Fixed-root
directory-check reuse and compiled signal validation are enabled explicitly.
The previous standard and frozen 32-engine performance inputs remain unchanged.
This selection needs no image rebuild, retraining or host apply; qualify the
new combination before its first formal run.

From a configured checkout on kunpeng, validate the current inputs without creating VMs:

```bash
bash scripts/clawbox experiment validate \
  --baseline configs/experiments/full1280/kunpeng/baseline.yaml \
  --workload configs/experiments/full1280/kunpeng/workload.yaml --inputs
```

Leave both decode override fields null to use the simulator's native model;
there is no fixed milliseconds-per-token value under varying load.

`base_url` is the first of four consecutive local ports (18096--18099 here).
`cores` is the maximum real
CPU budget for the pool: cluster 0 uses the first CPU, cluster 1 the second, and
clusters wrap round-robin when `cluster_count` exceeds `cores`. The topology is
still per cluster; do not replace the pool with one `4x8A` topology. Cases are
sorted deterministically, each unique trace is assigned to one cluster, and all
rollouts of that trace remain there. An explicitly grouped 80-base × 16-rollout
workload gives 20 base traces per cluster. `concurrency: 1280` alone does not
select that grouping: round-robin assignment repeats the configured corpus.
All signal streams are
consumed and logged with `cluster_id`; one failed stream or incomplete native
close invalidates the arm.

Before using four clusters, reserve the CPU set outside VM compute CPUs, verify all
four ports are unused, and leave memory for independent simulator processes.
Each cluster uses one configured CPU, so this four-cluster pool uses CPUs
240--243 from the example's eight-CPU budget. Check actual available memory
and simulator process growth during qualification. Changing `cluster_count`, routing, ports, or CPU
placement requires qualification and a new run ID. It does not require host
apply, VM image rebuild or retraining unless the reserved host CPU/service limits
themselves change. Multi-cluster cold startup may need a larger
`startup_timeout_seconds` (600 seconds in the example); this deadline is outside
workload execution.

Reserve the listener ports against automatic ephemeral source-port allocation
before starting the pool, especially on hosts whose ephemeral range begins below
the simulator port. From the checkout on the Linux host:

```bash
python3 scripts/configure-simulator-ports.py --base-port 18096 --cluster-count 4
sudo python3 scripts/configure-simulator-ports.py --base-port 18096 --cluster-count 4 --apply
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
include virtual/scheduled/emitted/received times and callback duration. Join CPU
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

The following commands describe that external-service alternative:

```bash
export SIM_VENV=/absolute/simulator-venv
python3 -m clawbox.integrations.serving_sim setup --sim-root /absolute/agent-sched-bench-gpu --cores 4
python3 -m clawbox.integrations.serving_sim check --sim-root /absolute/agent-sched-bench-gpu --cores 4
python3 -m clawbox.integrations.serving_sim smoke --sim-root /absolute/agent-sched-bench-gpu --cores 4 --out /absolute/native-smoke
python3 -m clawbox.integrations.serving_sim serve --sim-root /absolute/agent-sched-bench-gpu \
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
  restore: {prewarm: eta, prewarm_lead_seconds: 2.0, promotion: 'off'}
execution:
  snapshot_page_management:
    mode: state_driven
    runtime_trigger_event: prefill_start
    tool_trigger_event: first_token
```
Merge these fields into the existing baseline; keep its qualified environment,
WARM capacity and page-preparation budgets. Replace the removed `prewarm_events`
field. Validate the baseline/workload, qualify at small concurrency, then launch
with a new run ID using the commands above and the current ClawBox adapter.

The sequence is queue → prefill admission → first output token → decoding →
complete response. Prefill admission prepares Runtime snapshot pages; the first
token prepares Tool pages. Neither starts full VM restore. GPU-side
`response_forecast` combines the **recorded current call's total output length**
with observed token progress and rolling generation speed. This is a trace-length
oracle experiment, not a predictor of unknown live-model output length. No future
call or recorded LLM duration is consulted. The ETA targets native complete-response
readiness, including the simulator's return delay, excluding HTTP delivery and CPU
restore. It is not an ETA for the next Tool command.

Fresh response ETA drives all three decisions: GPU reclaim chooses the idle
pair with the longest remaining time above the threshold; next-use ranks snapshot
residency; ETA prewarm starts Runtime then Tool when remaining time is at most
the configured lead. Ordinary memory admission and Tool bridge readiness still
apply. A deferred Tool prewarm retries on subsequent fresh forecasts. Actual
response delivery always waits for Runtime readiness; Tool commands retain their
normal admission path.

Queue ETA is available only with both a usable native queue/prefill estimate and
a recent engine generation rate. Prefill admission invalidates it until output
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
    promotion: 'off'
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

Choose the speculative memory budget to fit at least one intended VM pair within
the existing host budget. It counts configured Runtime/Tool capacities and remains
charged after early restore until the model response; a pair that cannot fit is
restored on demand. Native phase signals alone never invent an ETA. Expired or
unknown forecasts stop pending preparation until a fresh forecast arrives.

To test whether restoration queueing can overlap model inference, set
`mechanisms.restore.timing.admission_mode: queued` in a new baseline copy.
The default `idle_only` waits for the compute domain's admission queue to empty
before starting preparation. `queued` lets a due forecast join the existing
restore admission queue while inference is still running; it does not grant
memory or skip the ordinary admission checks. The prewarm concurrency and memory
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

To avoid checkpointing Runtime immediately before it is needed, add
`runtime_checkpoint: amortized` under `mechanisms.idle_reclaim` in the baseline
above. Keep `scope: agent_and_tool`, `placement.resume_policy: home`, and the
measured `restore.timing` configuration. Tool is reclaimed first; Runtime is
retained if the response has arrived or a fresh forecast leaves insufficient
time to cover its checkpoint, restore/readiness and minimum released interval.
An unavailable forecast preserves ordinary reclamation. For an ablation using
only actual response readiness, select `response_pending`; `always` is the default.
Launch with the same documented `clawbox experiment launch --baseline ...
--workload ... --run-id ... --detach` workflow and a new run ID; host apply,
image rebuilding and retraining are unnecessary. Inspect `runtime_checkpoint_decision`
alongside throughput, actual memory and checkpoint/restore service. Fewer snapshots
alone do not prove a benefit. Explicit profile/qualification checkpoints still
exercise both VMs.

To study how long reclaimed memory stays available, set `order: next_use` in the
same `idle_reclaim` block while retaining `policy: wait`. Reclamation still starts
only on the ordinary pressure path, but prefers a candidate whose fresh predicted
response is furthest away. If none has a usable forecast, LRU remains available.
Keep `runtime_checkpoint` and all resource budgets fixed when isolating this
ranking change. Use the same launch command and a new run ID; inspect checkpoint
frequency, restore latency and full-window throughput together.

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
