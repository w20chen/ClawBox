# Execution and measurement model

This page defines the semantics needed to interpret experiments. Use the
[walkthrough](guide.md) for commands, the [reference](reference.md) for settings,
and the [results guide](results.md) for artifacts and timing attribution.

## Sessions and Tool execution

Each session owns a **Runtime VM** running OpenClaw and a **Tool VM** containing
the mutable workspace. Templates can be reused, but sessions have separate live
VMs, workspaces, replay positions, and ownership.

For each command, the worker identifies its reservation, restores the Tool VM
if necessary, admits additional memory growth when that policy is enabled,
and resolves the current endpoint. It verifies identity, executes the command, collects
telemetry, and releases the reservation after completion. Execution IDs join
admission, SSH execution, progress, completion, and measurements. A restore can
change the endpoint without changing the command's identity.

Preparation and actual VM creation have separate bounded queues. Tool admission
callbacks run concurrently; they share brief atomic accounting operations.
Memory admission, lifecycle transfer and VM creation have separate controls.
Dependency installation follows ordinary Tool admission without a separate cap.

## Prediction and measurement

ClawTune supplies command predictions and guest measurements. Host cgroups
provide physical consumption and NUMA residency. The Runtime image contains
its own predictor, immutable bootstrap seed, and prepared startup cache;
updating host Python files does not update that image. Runtime's optional local
Tool eBPF monitor is disabled because commands execute in the separate Tool VM.
The Tool collector measures those commands.

Host admission supports three sources:

| Source | Prediction and host-memory conversion |
| --- | --- |
| Cold-start KB | P50 Lattice memory-extra, then Lattice RSS proxy, ToolKB memory-extra, or tool-class memory-extra. The selected signal is used directly with scale 1 and offset 0; this is not measured guest-to-host calibration. |
| Trained runtime KB | Frozen LatticeKB/ToolKB queried for the incoming command, with the training artifact's measured guest-to-host mapping |
| Frozen command table | Precomputed predictions for covered commands, with the same artifact calibration |

Training derives the host-growth mapping from paired guest and host samples,
using an upper-quantile ratio and residual. It requires successful validated
runs and retains training provenance. Current ClawTune training/seed policies can
impute missing labels as zero and accept partial or approximate native labels.
A zero prediction is therefore not proof that a command consumes no memory.

Prediction coverage and accuracy are different. Coverage means a query found a
usable prediction. Assess duration and memory accuracy against matched execution
measurements on held-out tasks; P50 estimates are neither upper bounds nor
guarantees. Unavailable result measurements must remain distinct from zeros
introduced by a training policy.

## Capacity and admission

| Quantity | Meaning |
| --- | --- |
| Configured VM memory | Guest-visible capacity |
| Host cgroup charge | Observed physical consumption plus host overhead |
| Predicted growth | Estimated additional command demand |
| Admission reservation | Growth committed but not yet visible in samples |
| `memory.max` | Enforced host cgroup limit |

Creation and restore reserve configured capacity until measurements account for
growth. Tool admission reserves additional growth without counting resident
pages again. Each compute domain has a LOCAL budget; one atomic ledger accounts
for shared-pool claims. By default a live borrower reserves configured VM
capacity. When `shared_memory_resident_headroom_mib` is configured, completed
borrows instead use one aggregate `memory.numa_stat` residency sample plus the
fixed growth headroom; an in-progress rebind still reserves the VM's complete
configured capacity. Snapshots and live borrowing share that budget.

By default, reservations at or below **4 MiB** bypass memory-ledger accounting.
This includes eligible fixed-budget filesystem and maintenance calls. Calls
remain active and measured; the threshold is not a cap on actual consumption.
Setting `small_tool_admission_bypass_mib: 0` disables this exception.

The automatic **LOW routing fast path** is separate: an already resident Tool
VM whose demand fits below LOW can avoid unnecessary routing work. Ordinary
reservation accounting still applies unless the small-reservation bypass also
qualifies. Neither path skips execution or final validation.

## Runtime pressure control

Pressure control is independent of admission and idle checkpointing. It samples
VM cgroups, CPU pressure, command progress, and release history. Memory
protection and CPU release boost require their configured evidence and
contention conditions. Guest command completion alone does not prove host
memory release.

CPU boost changes cgroup weight, not vCPU count or affinity. Memory protection
changes reclaim priority without pinning the guest working set. Required PSI
interfaces are checked during qualification. Controls reset after completion,
timeout, loss of pressure, or VM replacement.

## CPU placement and NUMA memory

Managed placement assigns both session VMs to one compute node. Round-robin,
explicit, and load-aware placement are available. Load-aware placement considers
CPU use, scheduling pressure, offered vCPU commitments, memory residency, and
outstanding claims. It does not measure memory bandwidth.

CPU masks restrict eligible cores; they do not reserve them or change vCPU
quotas. The `c0` Tool policy uses the full assigned pool. `c2` can narrow an
eligible call to one LLC cluster and expands again on pressure or completion.
Short, filesystem, and maintenance calls keep the full pool. B uses a pre-call
duration prediction independently of whether memory admission is enabled. C2/B
control polling has its own interval, separate from memory measurement.

Changing `cpuset.mems` sets allocation policy and can request migration, but
does not establish complete physical migration. Residency comes from
`memory.numa_stat`; unattributed charge is conservatively included once in
host accounting. NUMA allocation-event counters count pages, not remote traffic
bytes. This is a single-host NUMA experiment, not a simulated cross-host fabric.

## Checkpointing and shared memory

Checkpointing does not interrupt active Tool commands. During an outstanding
model request, idle reclaim can checkpoint the Tool VM or both VMs. A pending
replay response is held until Runtime is restored; Tool can remain checkpointed
until its next command. Explicit `mechanisms.restore.prewarm: eta` uses a fresh
response forecast within `prewarm_lead_seconds`; default `off` keeps restore reactive.
The forecast combines the recorded current output length with online token speed,
so this experiment uses an explicit length oracle. It works with either wait or
GPU reclaim and either scope. A valid ETA within the lead requests
Runtime then Tool restoration through existing memory admission, skipping resident VMs. Tool bridge readiness is checked, but command prediction, growth
admission and SSH identity checks still occur at the actual command boundary.

Original templates retain their existing file mappings and Linux page-cache
sharing. Only private checkpoint increments enter the snapshot store. Each
increment is immutable, uses independent checksummed 64 KiB blocks, and preserves
the existing lineage so newer dirty pages override older versions.

Idle snapshot storage uses shared raw memory for an imminent return when it fits;
otherwise Zstd-1 compressed shared memory, bounded compressed local memory, or
SSD. Unknown return times go to SSD. Under pressure, farthest-returning eligible
objects move down the tiers when estimated transfer plus restore time fits the
remaining wait. High/low watermarks are 90%/75%. Running readers pin their source
version until VM destruction; the controller never reclaims running VM pages.
If pinned data prevents borrowing, ordinary admission waits or fails rather than
invalidating live pages. A controller permits four independent codec/storage
operations and reserves their worst-case transient memory; operations on the same
snapshot object remain mutually exclusive.

Checkpoint returns after Cube has durably published the native incremental
lineage. Private-layer checksum, compression and managed-object publication then
run on one bounded background worker so this optional compaction cannot sustain
four competing SSD writers during a checkpoint wave. While a native checkpoint
is writing, the encoder yields at 64 KiB block boundaries and resumes after the
foreground wave. Restore and owner cleanup fence on that VM's publication
future. If encoding is skipped, or restore arrives while its encoder is still
queued, the store opens the durable raw private increment with direct I/O and
restores it through the same userfaultfd pager. Only encoding that has already
started can add restore waiting. The raw
native layer remains authoritative until the managed object and its source tag
are complete.

On restore, the native VMM resolves the authoritative generation for each range.
Selected hot ranges decode before execution; a per-VM native userfaultfd worker
fills other missing ranges on demand. Decoded pages are private anonymous memory
charged to the VM's compute-node budget. Existing pages are never overwritten by
a repeated fault. Different VMs have independent workers; Python handles no page
requests. Template pages retain their existing sharing and CoW behavior.

Shared snapshot storage, codec workspace (up to 16 MiB per operation and 64 MiB
per controller), external pool occupancy and borrowed VM memory share one capacity
reservation. Compressed local capacity
is deducted from local admission budgets. Managed publication completes before
raw staging pages are released. Stable source leases protect restore, relocation
and cleanup; cleanup removes only experiment-owned data after VMs stop.

Encoded private COLD objects use aligned `O_DIRECT` reads, writes and copies;
unencoded private COLD increments use aligned `O_DIRECT` reads. Their bytes
therefore remain on SSD instead of becoming an unbudgeted local DRAM tier.
Explicit WARM tmpfs objects and original template mappings retain
ordinary memory-file/page-cache behavior. There is no additional decoded shared
cache, global page-cache limit, or `drop_caches`.

Tool observation runs in bounded background tasks (one by default), tracking at
most 4096 resident addresses per sample. Busy, late or stale samples are discarded
and recorded; tools do not wait for scans. The last three valid samples select
up to 64 MiB of private restore prefetch. This partial, conservative physical-page
signal is not a complete working-set measurement. Runtime restores on demand.
See [the guide](guide.md#managed-snapshot-placement-and-hot-pages) and
[option reference](reference.md) for prerequisites and editable limits.

Qualification checks original-template creation, multi-generation RAM witnesses,
all snapshot tiers, zero COLD file residency before and after restore, live source
pinning, private writes, and borrowing/return.
Small qualification alone does not establish Full1280 throughput or superiority
to Linux page cache.

## PMU measurements

The Tool collector records cycles, instructions, LLC read accesses, and LLC read
misses. Collection begins before command execution is released. An LLC profile
is usable only when its execution ID matches, all four events are supported,
kernel coverage is present, and each counter ran for 100% of enabled time.

On ARM64, Linux LLC read events are distinct from generic cache misses and
HiSilicon `hisi_l3c` uncore events. Missing or multiplexed PMU data can leave CPU
and memory observations usable, but cannot support LLC-model training.
