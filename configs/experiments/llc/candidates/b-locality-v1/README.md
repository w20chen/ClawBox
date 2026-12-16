# B locality v1 (deprecated)

**DEPRECATED (2026-12-17):** retained for historical inspection only; not a
maintained or recommended experiment preset. The user stopped this direction.
Original B, C0/C2/MPAM presets and frozen results are unchanged; C0 remains default.
This variant differs from original B only in name and
`mechanisms.placement.tool_call_cpu_locality`. No dependency-install concurrency cap.

ToolKB p50 >1 second still triggers an initial binding attempt. The host reads
each vCPU thread's last-processor field once at that attempt. If all observed
processors belong to one cluster, choose that cluster when the ordinary B
slot/load checks permit it. Do not move to a different, emptier cluster; missing
or dispersed observations fall back to full NUMA CPUs without waiting.
This is a last-processor snapshot, not measured residence time or cache location.
It cannot guarantee that no migration occurs between observation and enforcement.

After the last eligible long call completes, keep its affinity for at most
`idle_hold_seconds: 1.0` (seconds, positive, maximum 5; expiry checked at admission
and every existing 0.25-second poll). A short/unknown next call can inherit that
binding but cannot extend the deadline. A new predicted-long call cancels the
idle deadline and starts a new lease only on completion. Expiry can widen the
mask during an inherited short call. Concurrent calls share VM-level affinity.
The existing 10% CPU PSI / two-sample / two-second pressure exit remains active
during held affinity. Pressure or unavailable-pressure exit adds
`cooldown_seconds: 2.0`; calls run on full NUMA CPUs during cooldown, without a queue.
VM creation/restore clears old locality state. Idle bindings still count toward
the existing two-VM optimization-group limit; they reserve no physical core.

The hypothesis is reduced unnecessary movement, with possible reuse of the same
physical pages (guest file cache, shared libraries or kernel state) across nearby
calls. Equal filenames, Python imports, or command strings do not prove physical
page reuse. New processes create new private objects; long LLM gaps and contention
can evict cache lines. Neither a one-second lease nor stable affinity guarantees
cache warmth. LLC slice locality and throughput benefit remain unproven.

Validation reached 126 passing host unit tests and a successful 16-session
real-VM qualification with verified cleanup. Qualification calls did not trigger
binding. Full1280 preflight was initially blocked by disk headroom; design review
then stopped the evaluation before either candidate or original-B performance
run started. There is no measured performance result for this variant.

The review found no established advantage over C0: choosing the observed cluster
does not guard against CPU contention, last-processor snapshots do not measure
cache residency, and the one-second inter-call lease has no demonstrated reuse
benefit. These are limitations of the hypothesis, not a measured negative result.
The baseline and implementation remain available for historical inspection.
Setting `tool_call_cpu_locality: null` restores original B behavior.

Verification evidence is separate in `.artifacts/b-locality-20261217/`.
Qualification and stopped-evaluation evidence is in
`.artifacts/b-locality-eval-20261217/` and its matching `/data/` directory on Kunpeng.
No clean-machine installation or Full1280 performance was validated.
