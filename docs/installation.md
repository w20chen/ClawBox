# Install an experiment host

Install on a dedicated ARM64 Linux host with KVM, systemd, cgroup v2, Docker,
and enough NUMA and storage capacity for the intended experiment. The supported
backend is the patched standalone CubeSandbox release.

For an installed host, use [updates](#update-an-existing-host) or
[recovery](#recover-after-reboot). The steps below provision a new host; they do
not need repeating for ordinary source or KB updates. Commands run from the
ClawBox checkout unless a block explicitly changes directory.

The repository does not contain ready-to-run guest images. Obtain these matched
artifacts from a compatible deployment:

- Runtime and Tool VM images.
- `vmlinux-bm`, `version`, and `version.json` for the guest kernel.
- ClawTune source matching both images.
- Access to a registry where the new host can push immutable image references.

Export from an existing host when available:

```bash
bash scripts/export-machine-assets.sh /data/clawbox-transfer \
  --profile "$HOME/.config/clawbox/host.json" --with-clawtune
```

The export includes checksums. It does not export live VMs, host configuration,
credentials, or experiment results.

## 1. Install host tools and ClawBox

The following package names target Ubuntu 24.04 ARM64:

```bash
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv python3-dev git docker.io \
  docker-buildx build-essential libzstd1 libnuma1 curl jq rsync numactl e2fsprogs util-linux
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
```

Log out and back in after adding the Docker group, then verify the host and
install the project:

```bash
test "$(uname -m)" = aarch64
test -c /dev/kvm
test "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs
docker info >/dev/null
docker buildx version

mkdir -p "$HOME/src"
cd "$HOME/src"
git clone https://github.com/w20chen/ClawBox.git
cd ClawBox

sudo bash scripts/build-snapshot-store.sh /usr/local/lib/clawbox

read -r -p 'Source SSH address (user@host): ' ASSET_HOST
sudo install -d -o "$USER" -g "$(id -gn)" /data/clawbox-transfer
rsync -a "$ASSET_HOST:/data/clawbox-transfer/" /data/clawbox-transfer/
(cd /data/clawbox-transfer && sha256sum -c SHA256SUMS)
tar -xzf /data/clawbox-transfer/clawtune-source.tar.gz -C "$HOME/src"

bash scripts/bootstrap-python.sh \
  --python python3.12 --clawtune "$HOME/src/ClawTune"
source .venv/bin/activate
clawbox experiment --help
```

Reuse existing packages and environments when they satisfy these checks. Use
`--direct-network` only when the installation must bypass inherited proxy
settings. ClawTune, the host Python package, and both VM images must share a
compatible integration contract.
The native Zstd helper is a standard host component. `experiment host check`
verifies its executable and format contract before host apply or a run.

## 2. Build and install CubeSandbox

Build the pinned patched release with the exported kernel:

```bash
cd "$HOME/src/ClawBox"
(cd /data/clawbox-transfer && sha256sum -c SHA256SUMS)
export CUBE_SOURCE_DIR="$HOME/src/CubeSandbox"
bash scripts/build-cubesandbox-release.sh \
  --assets /data/clawbox-transfer --source "$CUBE_SOURCE_DIR" --jobs 1
python -m pip install -e "$CUBE_SOURCE_DIR/sdk/python"
```

The helper pins CubeSandbox v0.7.0, applies the required endpoint, networking,
image-provenance, snapshot, cgroup-routing, bounded RPC, and guest-agent reconnect
patches, including the pinned upstream PR #1343 incremental-snapshot data-loss
fix, and builds Cubelet and Shim. It does not install or restart services.
Repeating the same patch set
reuses the source checkout. If the patch set changes incompatibly, preserve the
old checkout and pass a new empty `--source` directory.
The COLD snapshot writer flushes large contiguous ranges in bounded batches.
Updating this native path requires rebuilding/installing the host binaries and
a new run ID; guest templates remain reusable. WARM snapshots retain their cache.

Managed NUMA placement starts shims directly in their assigned cgroup. The host
must use cgroup v2 and permit `clone3(CLONE_INTO_CGROUP)` (Linux 5.7 or newer).
Install matching Cubelet and CubeShim binaries from the same prepared source;
guest templates do not need rebuilding for this placement update.

`--mirror cn` selects China package and Go mirrors; `--direct-network` bypasses
inherited host proxies. GitHub release assets must also be reachable.

Install the exact archive printed by the build:

```bash
read -r -p 'Absolute path of the new release archive: ' RELEASE_ARCHIVE
test -s "$RELEASE_ARCHIVE"
INSTALL_STAGE=$(mktemp -d /tmp/clawbox-install.XXXXXX)
tar -xzf "$RELEASE_ARCHIVE" -C "$INSTALL_STAGE"
cd "$INSTALL_STAGE"/cube-sandbox-one-click-*
cp env.example .env
read -r -p 'Host IPv4 address reachable from guests: ' HOST_IP
printf '\nCUBE_SANDBOX_NODE_IP=%s\n' "$HOST_IP" >> .env
sudo bash install.sh
sudo bash smoke.sh
systemctl list-units 'cube-sandbox-*' --no-pager
```

Review `.env` before installation, especially storage devices and ports. If the
deployment uses S3lvol, enable and configure its backend before accepting the
Cubelet as ready. Continue after `smoke.sh` passes.

## 3. Import images and save machine settings

```bash
cd "$HOME/src/ClawBox"
source .venv/bin/activate
docker load -i /data/clawbox-transfer/guest-images.tar
read -r -p 'Registry namespace (host[:port]/namespace): ' REGISTRY
docker tag clawbox-transfer/runtime:research "$REGISTRY/runtime:experiment"
docker tag clawbox-transfer/tool:research "$REGISTRY/tool:experiment"
docker push "$REGISTRY/runtime:experiment"
docker push "$REGISTRY/tool:experiment"
docker image inspect --format '{{json .RepoDigests}}' "$REGISTRY/runtime:experiment"
docker image inspect --format '{{json .RepoDigests}}' "$REGISTRY/tool:experiment"

mkdir -p "$HOME/.config/clawbox"
cp examples/clawbox-machine.env.example "$HOME/.config/clawbox/machine.env"
chmod 600 "$HOME/.config/clawbox/machine.env"
sudo install -d -o "$USER" -g "$(id -gn)" \
  /data/clawbox-results /data/clawbox-specs
```

Edit `machine.env` and supply:

| Variable | Required value |
| --- | --- |
| `CUBE_API_URL`, `CUBE_NODE` | Installed API URL and actual registered node name |
| `CUBE_PROXY_NODE_IP`, `CUBE_PROXY_PORT_HTTP` | Installed proxy listener |
| `CLAWBOX_CONTROL_HOST`, `CLAWBOX_MODEL_GATEWAY_HOST` | Host address reachable from guests |
| `CLAWBOX_RUNTIME_IMAGE`, `CLAWBOX_TOOL_IMAGE` | Immutable `registry/name@sha256:...` references |
| `CLAWTUNE_ROOT`, `CLAWTUNE_SIDECAR_SRC` | Absolute paths to the matching source |
| `CLAWTUNE_KB_SEED` | Optional immutable seed path; defaults to ClawTune `bootstrap-v2`. Applies to new state and image builds; existing state is retained. |
| `CUBE_SOURCE_DIR` | Patched CubeSandbox checkout |
| `CLAWBOX_OUTPUT_ROOT` | Writable result directory outside the checkout |

Add control and proxy addresses to both `NO_PROXY` and `no_proxy`. Leave template
IDs empty until registration.

The normal `experiment launch` path reuses saved workload readiness metadata and
does not repeat a full corpus audit. Use `experiment validate SPEC --inputs` after
you intentionally replace trace or prediction files; it is the slower command that
reparses and rehashes all inputs.
For mixed guest sizes, the launch quota check uses the configured case assignment
and reports aggregate VM demand separately from physical-memory admission.
After changing selected templates, pass earlier raw proofs with repeated
`experiment prove-template-sharing --resume-result PATH` options to reuse
unchanged template mappings. Only missing templates need new sharing probes.

For host-live learning, use the current host checkout when starting a new run.
The injected Runtime SSH shim keeps standard OpenClaw launcher environment
setup separate from executable payload clauses, so observations match prediction
commands. This host update needs a new run ID, without rebuilding guest images.

### Package network setup

Keep project-specific proxy and pip mirror exports in the selected ClawBox
`machine.env`, which `scripts/clawbox` loads, rather than changing the host's
general shell proxy settings. For pip builds without SOCKS support, use a working
HTTP proxy endpoint in `HTTP_PROXY`, `HTTPS_PROXY` and their lowercase equivalents.
Keep internal Cube and cache addresses in `NO_PROXY` and `no_proxy`. If that
proxy uses an SSH forward, keep its tunnel connected. Verify package downloads
after loading the project environment in a fresh shell. These host settings
alone do not configure Tool VMs.

Use `scripts/clawbox-package-cache start --bind-address HOST_IP` and
`scripts/clawbox-pypi-cache start --bind-address HOST_IP`, with `sudo bash`, to
create persistent host caches. Both accept `--data-root` for existing or new
cache storage; inspect existing containers before changing paths. In the
experiment YAML, set `execution.apt_cache_proxy_url` to
`http://HOST_IP:3142` and `execution.pypi_cache_index_url` to
`http://HOST_IP:3141/root/pypi/+simple/`. These explicit settings work with either
internet policy. Use a new run ID; no template rebuild, host apply or retraining
is needed.

If the host needs an HTTP proxy for PyPI downloads, configure the cache itself:

```bash
sudo bash scripts/clawbox-pypi-cache start --bind-address HOST_IP \
  --data-root /path/to/existing/cache --network-host \
  --upstream-proxy http://127.0.0.1:8118
```

Host networking lets this Linux container reach a proxy bound to host loopback;
the cache still binds only the specified address and port. The proxy must be
running and reachable. Host shell proxy exports alone do not reach the container.
To change an existing cache, stop it, rename its container to a unique backup name
with `docker rename`, and run the command with the same data root. Keep the backup
stopped while its replacement uses that data. Repeated identical starts reuse the
running service; changed proxy/network settings fail with a remedy. Freeze these
settings before a new experiment run ID; no guest image rebuild or retraining.

Choose cache upstream mirrors reachable from your host. Preserve existing cache
data and back up its configuration before changing mirrors. Verify `apt-get
update`, an actual package install, and `python3 -m pip install` in a disposable
Tool VM before the next experiment. A running cache service alone does not prove
download access.

## 4. Register templates and verify VM access

Register the standard 1 GiB Runtime and 3 GiB Tool pair:

```bash
cd "$HOME/src/ClawBox"
bash scripts/register-machine-templates.sh \
  --output-dir "$HOME/clawbox-templates/first" \
  --runtime-memory-mib 1024 --tool-memory-mib 3072 \
  --cpu-millicores 2000 --runtime-disk 20G --tool-disk 40G

set -a
source "$HOME/.config/clawbox/machine.env"
set +a
```

The helper registers both templates, waits for READY, verifies kernel binding,
and updates `machine.env` only after both succeed. Use a new output directory and
new template aliases when changing an image or VM size.

To study guest free-page reporting, first update the Cubelet, Shim and managed
snapshot library using the source/build steps above. Set
`environment.resources.guest_free_page_reporting: true` in the experiment
baseline. Each restored Runtime and task-specific Tool VM receives a zero-target
reporting device without rewriting its template. The guest kernel must support
virtio-balloon, page reporting and PCI hotplug. Refresh template-sharing evidence
with reporting enabled, then qualify with a new run ID before formal execution.
The qualification checks guest negotiation; also measure host physical memory
after freeing pages and after another checkpoint/restore. This does not shrink
declared RAM or require an image rebuild.

When registering new templates, `--guest-free-page-reporting` can instead include
the device at cold boot. That registration flag requires the exact immutable
image in local Docker and readable by the registration user. Registration
inherits its full environment before adding the flag and checks the saved
template environment. Preserve existing templates. A new default Tool template
does not replace the workload's task-specific templates.

Template cold boot uses the default Shim on PATH when Cubelet has no runtime
path override. Keep `/usr/local/bin/containerd-shim-cube-rs`, the service copy,
and the selected versioned component on the same tested build. Updating only
the versioned restore binary does not enable the new device in a template.
The lifecycle installer updates all three paths.

Verify CubeSandbox's semantic TCP endpoint instead of guessing guest IPs:

```bash
python scripts/validate-cubesandbox-tcp-endpoints.py \
  --runtime-template "$CLAWBOX_RUNTIME_TEMPLATE" \
  --tool-template "$CLAWBOX_TOOL_TEMPLATE" \
  --node "$CUBE_NODE" --control-host "$CLAWBOX_CONTROL_HOST" \
  --count 4 --output "$CLAWBOX_OUTPUT_ROOT/endpoint-check.json"

python scripts/smoke-cubesandbox-agent-pair.py \
  --runtime-template "$CLAWBOX_RUNTIME_TEMPLATE" \
  --tool-template "$CLAWBOX_TOOL_TEMPLATE" \
  --node "$CUBE_NODE" --control-host "$CLAWBOX_CONTROL_HOST" \
  --cancel-probe --output "$CLAWBOX_OUTPUT_ROOT/agent-pair.json"
```

These probes check endpoint identity, cancellation, snapshot restore, and guest
telemetry. Resolve probe failures before launching. BCC requires headers prepared for
the running guest kernel configuration; build a corrected Tool image and register
a new template if the probe reports invalid kernel coverage.

## 5. Configure the host

Create an editable plan from detected topology and saved machine settings:

```bash
bash scripts/clawbox experiment host inspect
bash scripts/clawbox experiment host init \
  "$HOME/.config/clawbox/host.yaml" --detect
```

Review `host.yaml` before applying it. Set the actual template IDs and node,
select compute CPU lists and available memory budgets, and choose dedicated
WARM, COLD, and output paths. Detection reports physical facts; it does not
measure how much capacity other workloads can spare. On a host without a
separate WARM NUMA node, set `warm: false`. See the
[host-field reference](reference.md#host-plan) for units and defaults.
For large-concurrency runs, review `ip_local_port_range`; changing it requires
`host apply` after reboot but no image rebuild or predictor retraining.

```bash
bash scripts/clawbox experiment host check "$HOME/.config/clawbox/host.yaml"
bash scripts/clawbox --sudo experiment host apply \
  "$HOME/.config/clawbox/host.yaml" \
  --profile "$HOME/.config/clawbox/host.json"
```

Apply on an idle VM pool. It checks services and storage, probes VM access, and
writes the applied profile only after success. Repeat it after reboot or host
configuration changes. To reconstruct an editable plan from an existing profile,
use `host init NEW.yaml --from-profile PROFILE.json`. `host init` never overwrites
an existing plan.

Verify incremental snapshots on the configured storage. The default two
rounds check a WARM restore, then a WARM-to-COLD spill and restore. The
probe checks the guest's state after each restore. Use a fresh output path.

```bash
PYTHONPATH=. python scripts/validate-tiered-storage.py \
  --template "$CLAWBOX_TOOL_TEMPLATE" --node "$CUBE_NODE" \
  --warm "$CLAWBOX_WARM_ROOT" --cold "$CLAWBOX_COLD_ROOT" \
  --helper-image "$CLAWBOX_TOOL_IMAGE" \
  --expected-memory-mib 3072 \
  --output "$CLAWBOX_OUTPUT_ROOT/storage-check.json"
```

Finish with the [smoke experiment](guide.md#2-run-a-smoke-experiment), including
final task validation and owned-VM cleanup.

## Recover after reboot

Use the explicit machine environment and saved host plan. Preview recovery,
then apply on an idle VM host. The command reuses the maintained Cubelet/egress
startup ordering (first starting CubeAPI/CubeMaster and their installed service
dependencies), waits for the cgroup/storage heartbeat and runs host apply,
including its real VM create/execute/destroy probe. A large TAP pool increases
startup time; `--timeout-seconds` defaults to 1200 for service readiness:

```bash
bash scripts/clawbox --machine-env /absolute/machine.env --sudo experiment host recover \
  /absolute/host.yaml --profile /absolute/host.json
bash scripts/clawbox --machine-env /absolute/machine.env --sudo experiment host recover \
  /absolute/host.yaml --profile /absolute/host.json --apply
# From the directory created by experiment prepare:
bash /data/my-experiment/experiment.sh --sudo preflight
```

The apply step requires an idle Cube VM cgroup and reclaims clean cache retained
in its reusable leaves; it never deletes VM/template files or unrelated data.
An empty cgroup with an active experiment lease also blocks recovery/apply.
If bootstrap dependencies are unavailable after interruption, repair the Python
environment first. The lower-level `recover-cubesandbox-after-reboot.sh` remains
available for service startup, but its success alone is not experiment readiness.

For S3lvol, also require an active backend and `/var/run/s3lvol.sock`. The
snapshot filesystem must remain below 85% use. Preview recognized crash-dump
cleanup with `experiment host clean`; never delete Cubelet data or Docker volumes
by size. Resume interrupted experiments only after host readiness is restored.

## Update an existing host

Use this table to select the smallest required update. Keep immutable inputs and
results for previous runs. Any change to an experiment specification requires a
new run ID; `launch` reuses qualification when its capability inputs still match.

| Change | Required action |
| --- | --- |
| ClawBox Python, scheduling, reporting, or CLI | Update the checkout. An editable installation sees the changes in new processes; bootstrap again when dependencies or installed console entry points change. Reinstallation removes obsolete generated commands such as `clawbox-experiment-worker`. No image rebuild. |
| Managed snapshot source | Build `scripts/build-snapshot-store.sh /usr/local/lib/clawbox` as root and rebuild/install the versioned Shim using the guide. Qualify with a new run ID. No guest image rebuild or retraining. |
| Host-side ClawTune predictor or selected prediction artifact | Update the host source/artifact and experiment evidence path. No Tool-image rebuild. Update Runtime separately if its predictor or seed must also change. |
| Runtime predictor, seed, prepared cache, or plugin | Rebuild and register **one shared Runtime template**. Start fresh Runtime state and qualify the new template. Reuse all task-specific Tool templates. |
| Tool collector, Tool Bridge, guest measurement contract, or guest dependencies | Rebuild the affected Tool image layers and register new Tool templates. For a corpus, use the [collector refresh](workloads.md#refresh-tool-collectors) to preserve task dependencies. |
| VM vCPU, RAM, disk, image, or workspace | Register new templates with the intended shape/content, update the host plan or workload, and qualify. Editing baseline/workload files does not resize templates. |
| SDK-only patch | Reinstall the patched host SDK. No service restart or VM-image rebuild. |
| CubeSandbox server/placement/snapshot patch | Build matching Cubelet/Shim binaries, install on an idle host, recover services, and apply the host plan. Guest templates remain reusable when their content and kernel are unchanged. |
| Host CPU lists, budgets, mounts, network settings, or Cube quotas | Check/apply the reviewed host YAML, then update the baseline. No image rebuild. |
| Trained KB's environment, measurement semantics, or training data | Train new immutable artifacts against the matching environment. A cold-start seed is selected explicitly and does not require workload-specific training. |
| Only timing diagnostics, arrivals, concurrency, or scheduler parameters | Validate the new specification and use a new run ID. No image rebuild or retraining. |

The private snapshot cleanup update needs only a rebuilt Cubelet. On a
successful final VM destroy, Cubelet checks layer ownership under the
publication lock. It skips the global scan only for an exclusive direct
snapshot with no pending publication, rollback or managed dependency and
zero layer grace time. Other snapshots keep the full scan. In the native
phase log, inspect `cubelet.cleanup_final` for `cleanup.LocalOnly`,
`cleanup.PublicationWaitNS` and `cleanup.GCNS` (nanoseconds). Qualify with
a new run ID. Existing guest templates and the Shim are unchanged by this
cleanup patch.

For a Cubelet-only repair, the existing installer also accepts
`sudo bash scripts/install-incremental-cubesandbox.sh --cubelet-only /absolute/path/to/tested/cubelet`.
It requires an empty VM pool, preserves a backup, replaces only Cubelet, and
restarts Cubelet/egress. Repeating the command with an identical binary and
active services does not restart them. To roll back, use the same command with
the printed backup's `cubelet` file. API, Master, Shim, SDK and templates remain
unchanged. Run the real VM storage gate and experiment qualification before a
new experiment; service startup alone is not validation.

The paused-snapshot dispatch patch fixes WARM-to-COLD relocation after the VM
has exited: relocation uses the snapshot catalog under the lifecycle lock,
without first requiring a live VM registry entry. Install the patched Cubelet
before running experiments that may fill WARM storage.

### Refresh the Runtime predictor and KB

The Python dependency, host, Runtime and Tool sidecar use ClawTune `main` at
`fae15ef1e99129203b7786fa457dfa2d801c97f1`. ClawBox owns its host KB adapters,
Runtime plugin adaptation, and compact Tool collector. Keep the ClawTune source
unchanged. The canonical seed contains ToolKB, TrieKB, and LatticeKB; the removed
execution-context KB is not restored.

Export the pinned source without switching or editing the ClawTune checkout:

```bash
python scripts/prepare-clawtune.py --clawtune-root /absolute/path/ClawTune \
  --output "$HOME/clawtune-hostkb-pinned"
bash scripts/bootstrap-python.sh --clawtune "$HOME/clawtune-hostkb-pinned"
```

Use a new export directory; the command refuses to overwrite one. Save the export
path as `CLAWTUNE_ROOT` in `machine.env` and set `CLAWTUNE_SIDECAR_SRC` to
`$CLAWTUNE_ROOT/services/sidecar/src`. The explicit sidecar path takes precedence
over the root and must not still point to an older checkout. Select its `seeds/bootstrap-v2` in the
experiment configuration. Reusing the same seed bytes needs no retraining.

This revision uses nested `tool.load`, `trie.load`, and `lattice.load` prediction
branches and `tool.pmu`. Refresh the Runtime image even if an older sidecar
still passes its health check: the older plugin uses incompatible completion
endpoints. The updated host adapter also supplies read-only Session previews.
ClawBox keeps host execution receipts in the control response, outside public
prediction signals. Optional publication is configured under baseline
`execution.clawtune_signals`; see the [walkthrough](guide.md#4-set-arrival-and-execution-limits).

For an existing kunpeng installation with the pinned Tool archive, run only
the Runtime refresh when the Runtime revision differs. The 502 task templates
remain reusable. Verify the selected archive and [host inputs](guide.md#kunpeng-input-checks)
and qualify the new Runtime before launch. Keep the previous profile and
template for runs that still use the previous revision.

For the first host-live deployment, refresh one Runtime and one Tool template,
then validate a small experiment before refreshing the task corpus:

```bash
bash scripts/clawbox experiment images --role runtime \
  --profile "$HOME/.config/clawbox/host.json"
bash scripts/clawbox experiment images --role sandbox \
  --profile "$HOME/.config/clawbox/host.json" \
  --kernel-source /absolute/path/to/guest-kernel-source \
  --kernel-build /absolute/path/to/guest-kernel-build
```

Docker, Go, and Node.js/npm are required. Use headers matching the actual Cube
guest kernel; the command verifies the configuration. Build settings are saved
for repeat execution. The commands update the template entries in the profile.
Copy the new IDs into the editable host plan and update corresponding machine
settings before host apply/export. Preserve the previous profiles and templates
for existing runs. Generate and qualify a new experiment from the updated profile.

After the small experiment passes, use the
[Tool collector corpus refresh](workloads.md#refresh-tool-collectors), preserving
each task's workspace and dependencies. Further host-only KB sharing-policy
changes within the same wire protocol require no Runtime or Tool rebuild.

To deploy only the remote filesystem batching and Read reuse improvements,
run the Runtime refresh above with the current ClawBox source. Preserve the
Tool template and seed, select the new Runtime template in the host plan, and
qualify a new run. Both Runtime image build paths apply the same OpenClaw patch.

### Upgrade a retained kunpeng installation

Use this procedure when the host, shared Runtime and guest collector all
move to the same ClawTune revision. Keep the previous checkout, machine
environment, profile, Runtime template and Tool archive together for rollback.
Use separate, clean sibling Git checkouts named `ClawBox` and `ClawTune` in
a new release directory. Run from ClawBox with the existing SDK and Python
environment. Check out the pinned ClawTune commit in the **new** clone.

```bash
release=$(dirname "$PWD")
rev=$(python -c 'import json; print(json.load(open("configs/experiments/full1280/paper12/manifest.json"))["clawtune_revision"])')
git -C ../ClawTune checkout --detach "$rev"
cp -n "$HOME/.config/clawbox/host.json" "$release/profile.json"
cp -n "$HOME/.config/clawbox/machine.env" "$release/machine.env"
chmod 600 "$release/machine.env"
```

In that copy set `CLAWTUNE_ROOT` to the absolute path of the new clone and
`CLAWTUNE_SIDECAR_SRC` to its `services/sidecar/src`. If the recorded Runtime
already exists and matches the revision, reuse it. Otherwise build one shared
Runtime using the previous profile as the starting point.

```bash
bash scripts/clawbox --machine-env "$release/machine.env" experiment images \
  --role runtime --profile "$release/profile.json"
cat "$release/profile.images.json"
```

Check `clawtune_revision` against the pin. Use the reported Runtime
`template_id` and `source_image_reference` for `CLAWBOX_RUNTIME_TEMPLATE` and
`CLAWBOX_RUNTIME_IMAGE` in the staged environment. Use that same ID in the
host plan and the same ID, image reference and `image_digest` under
`environment.runtime` in each new baseline. Keep the Tool identities and
resource budgets unchanged. Use the [source build and binding commands](workloads.md#build-from-the-two-git-checkouts)
for the Tool archive. The selected archive was built with Go 1.26.1 and
GNU tar. For an exact reproduction compare its SHA256 with the baseline.
Bind any different build to new baselines and qualify them separately.

Restore the [simulator libraries](guide.md#connect-the-gpu-serving-simulator)
in the new checkout before the VM checks. Reuse native assets only with
matching sources. Include the Mooncake shim's versioned dependencies when
copying its library directory. Run the probe below and the
[input checks](guide.md#kunpeng-input-checks) with the staged environment
(`export CLAWBOX_MACHINE_ENV="$release/machine.env"`). Qualify and preflight
each baseline with its workload and a fresh output path. A small smoke can
use a workload copy with `submission.max_active_sessions: 16`. Keep the
original workload for formal preflight and launch. The smoke does not
establish full capacity.

Once verified on an idle host, switch the saved `machine.env`, `host.json`,
`host.images.json` and Runtime ID in `host.yaml` together. Use the new checkout
for future commands. To roll back, restore the previous files and run from
the previous checkout with its baseline and archive. Leave frozen runs intact.

### Verify Tool progress in a VM pair

Run on an idle host with the configured SDK, a free policy port and a
selected baseline. The Tool template needs curl, Python 3 and pytest in
`/opt/conda/envs/testbed`. For a staged release set `CLAWBOX_MACHINE_ENV`
to its machine file. The following command reads both template IDs and the
overlay digest from the selected baseline.

```bash
(
  set -ea
  source "${CLAWBOX_MACHINE_ENV:-$HOME/.config/clawbox/machine.env}"
  export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
  baseline=configs/experiments/full1280/paper12/baseline.yaml
  read -r runtime tool archive digest < <(python - "$baseline" <<'PY'
import sys, yaml
b = yaml.safe_load(open(sys.argv[1]))
env, overlay = b["environment"], b["execution"]["tool_runtime_overlay"]
print(env["runtime"]["template_id"], env["sandbox"]["template_id"],
      overlay["path"], overlay["sha256"])
PY
  )
  out=$(mktemp -d "$HOME/clawbox-pair-XXXXXXXX")
  python scripts/smoke-cubesandbox-agent-pair.py \
    --runtime-template "$runtime" --tool-template "$tool" --node "$CUBE_NODE" \
    --control-host "$CLAWBOX_CONTROL_HOST" --policy-port 18114 \
    --tool-runtime-overlay "$archive" --tool-runtime-overlay-sha256 "$digest" \
    --tool-progress-probe --output "$out/pair.json"
  echo "$out/pair.json"
)
```

Require exit status zero and `status: PASS`. The probe checks pytest with
6 selected out of 100 tests, a paced guest-local curl download and a deliberately
missing interpreter. The last command should exit 127 with an eBPF failure
record. The probe also checks pause, restore, telemetry and VM cleanup.
Continue with normal experiment qualification.

### Apply SDK timeout patches

The release builder applies the required source patches. For an existing SDK
checkout that needs only the timeout updates, source the saved settings and
apply these patches idempotently:

```bash
cd "$HOME/src/ClawBox"
source .venv/bin/activate
set -a
source "$HOME/.config/clawbox/machine.env"
set +a
for patch in sdk-control-timeouts.patch sdk-lifecycle-timeouts.patch \
  sdk-filesystem-timeouts.patch sdk-filesystem-watch-timeouts.patch; do
  patch_path="$PWD/deploy/cubesandbox/$patch"
  if ! git -C "$CUBE_SOURCE_DIR" apply --reverse --check "$patch_path" 2>/dev/null; then
    git -C "$CUBE_SOURCE_DIR" apply --check "$patch_path" || exit 1
    git -C "$CUBE_SOURCE_DIR" apply "$patch_path" || exit 1
  fi
done
python -m pip install -e "$CUBE_SOURCE_DIR/sdk/python"
```

New workers load the updated SDK. If a patch conflicts, use a newly prepared
source checkout rather than modifying a running experiment's environment.

## Replace the snapshot backend

Follow the [managed snapshot installation commands](guide.md#update-the-managed-snapshot-backend)
on an idle host. Install the shared library and the actual versioned Shim, then
qualify with a new run ID. Existing templates remain reusable. The retired peer
storage, whole-snapshot promotion and separate base-cache workflows do not apply
to the managed snapshot backend.

## Maintain storage

Preview recognized crash dumps, then explicitly apply the cleanup:

```bash
bash scripts/clawbox --sudo experiment host clean
bash scripts/clawbox --sudo experiment host clean --apply
```

Defaults select recognized dumps at least 24 hours old and 100 MiB in size under
`/var/crash` and `/var/lib/systemd/coredump`. `--root` selects dedicated crash
directories; `--older-than-hours` and `--min-size-mib` adjust selection. Recent,
growing, or unrelated files are excluded. The command preserves VM/template
storage, results, Docker volumes, and unrelated datasets.

## Common remedies

| Failure | Action |
| --- | --- |
| Incomplete Python environment | Run `bootstrap-python.sh` with matching ClawTune and patched SDK sources; verify `pip check`. |
| Fresh bootstrap cannot use an inherited SOCKS proxy | Use `bootstrap-python.sh --direct-network` when direct package access is available. |
| Missing/mismatched template or workspace | Register the correct image and update the profile/workload; inspect with `doctor SPEC --probe-vm`. |
| Cube scheduler quota rejection (`130597`) | Compare offered VM shapes against Cube's reported quotas, then review host quota settings. Configured quota exhaustion does not establish physical-memory exhaustion. |
| Runtime readiness timeout | Inspect `openclaw/SESSION/sidecar-startup.log` and the configured readiness deadline. |
| Snapshot storage rejected | Check WARM capacity and COLD filesystem use; Cube rejects snapshot writes above 85% filesystem use. |
| Interrupted or ambiguous VM creation | Preserve the run, execute `experiment abort RUN_ID`, recover host readiness, then resume or use a new run ID for changed inputs. |
