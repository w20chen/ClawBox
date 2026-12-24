# MPAM selection for Kunpeng

The [MPAM preset](kunpeng/baseline.yaml) with `--llc-policy mpam` selects **clawtune-predictive-v1**.
C0 remains the control and default. C2 and B are unchanged. The new policy
requires real-VM qualification and has no measured throughput result.

## Decision

Reuse the host-live ClawTune receipt for the whole invocation. ToolKB supplies
LLC read intensity and miss fractions. LatticeKB supplies P50 duration with
ToolKB fallback. MPAM does no command parsing, extra KB query or online A-B-A trial.
Only repository-local exact matches and depth 3 or 4 prefix matches with
consistent contexts and at least two samples per PMU target qualify.

All calls start at full width. High predicted read miss traffic suggests that
new lines might displace useful data. A peer with higher predicted hit traffic
and a lower miss fraction may benefit from less interference. Neither signal
measures marginal cache utility. Calls can change phase and prefix matches
can mix different workloads. For this reason the preset limits only one VM
per LLC and checks continued support at each placement poll.

The first poll after one second makes a single decision. Require four active
Tool VMs, at least 4 million predicted read misses per CPU second, and a
full-width peer in that LLC active for at least one second. The peer must have
more predicted hits per CPU second and a P90 miss fraction at least 0.10 below
the candidate's P50. Choose the eligible peer with the longest remaining P50.
Both must have at least five predicted seconds left. Limit the candidate to
16 of 28 ways while that peer remains eligible. Permissions overlap. There is
no private reservation, CPU placement change, bandwidth limit or admission wait.

Use the [walkthrough](kunpeng/README.md) and [option reference](../../../docs/reference.md#tool-call-cpu-placement).
Measure completed work, matched latency and switching cost against C0. Verify
peer CPI and misses, cost to restricted calls, and CPU runqueue wait separately.

## Historical evidence

| Existing evidence | Result | Disposition |
| --- | --- | --- |
| Feedback, 32 sessions | Batch tools/s +1.435%; matched successful exec mean +0.02485% slower; 18 decisions, zero holds | Superseded feedback-v1, no attributable or repeatable speedup |
| Static SQLGlot 12-way restriction, 64 sessions | Tools/s -0.666%; matched successful exec mean +1.187% slower; donor and peer CPI worsened | Failed mechanism test; historical calibration only |
| Interference-v1, 16 sessions | Zero containment entries; harmful replay divergence; no valid gain comparison | Superseded candidate |
| Duration/class, equal-width and exact-command variants | No established stable joint throughput and latency improvement | Historical references, not current selections |
| Reverse Dask 12-way pilot | Cancelled by user before completion | Incomplete; exclude from performance comparisons |

Detailed evidence remains in `.artifacts/mpam-feedback-20261216/RESULTS.md`,
`.artifacts/mpam-pressure-scope-20261216/RESULTS.md`, and
`.artifacts/mpam-reverse-utility-20261217/PROGRESS.md`.
The diagnostic pairs use resident replay with zero LLM wait; they are not
Full1280 native GPU16 performance evidence.
