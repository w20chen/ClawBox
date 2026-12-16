# Provisional MPAM selection — 2026-12-17

Retain **feedback-v1** as the single current opt-in MPAM research candidate:
[configuration](kunpeng/baseline-mpam.yaml),
[implementation and usage](candidates/feedback-v1/README.md).
Research is paused at the user's request. No further experiments are queued.
Stable throughput improvement remains unachieved; this is not a default promotion.
C0 is the default; C2 and B remain explicit retained options. All other LLC/MPAM
variants are [deprecated](DEPRECATED.md). Frozen evidence remains unchanged.

The policy keeps C0 CPU placement and unrestricted dependency-install concurrency.
All tools start with permission to allocate across the full 28-way LLC. In each
LLC, four single-call VMs whose admission age is at least five seconds form a
measurement cohort. The two highest-miss-rate members are trial donors sharing
eight ways; peers retain all 28. Four/two-way trials are allowed only after the
preceding trial passes the donor-loss guard. High miss rate proposes a trial;
it does not establish low marginal cache utility. Masks overlap and do not
reserve exclusive capacity or limit memory bandwidth.

Full/restricted/full PMU windows test normalized instruction-rate gain, peer
CPI and misses per instruction, with phase/drift checks. Aggregate and peer
rate gain must reach 2%, peer misses must fall at least 1%, peer CPI must improve,
and no sampled VM may lose more than 5% instruction rate. Two accepted trials
permit a 30-second provisional hold before retesting. Invalid evidence,
completion or conflicting calls restores full width. These are sampled proxy
gates, not guarantees about whole-system throughput or unobserved tools.

Duration-only allocation does not measure cache sensitivity. Fixed tool roles
and exact-command calibration do not establish a general allocation rule.
Feedback-v1 is retained because it measures the effect before holding a limit,
not because its current donor heuristic or short windows have proved effective.
Its limitation is substantive: the completed screen accepted no holds.

| Existing evidence | Result | Disposition |
| --- | --- | --- |
| Feedback, 32 sessions | Batch tools/s +1.435%; matched successful exec mean +0.02485% slower; 18 decisions, zero holds | Selected research candidate; no attributable or repeatable speedup |
| Static SQLGlot 12-way restriction, 64 sessions | Tools/s -0.666%; matched successful exec mean +1.187% slower; donor and peer CPI worsened | Failed mechanism test; historical calibration only |
| Interference-v1, 16 sessions | Zero containment entries; harmful replay divergence; no valid gain comparison | Superseded candidate |
| Duration/class, equal-width and exact-command variants | No established stable joint throughput and latency improvement | Historical references, not current selections |
| Reverse Dask 12-way pilot | Cancelled by user before completion | Incomplete; exclude from performance comparisons |

Detailed evidence remains in `.artifacts/mpam-feedback-20261216/RESULTS.md`,
`.artifacts/mpam-pressure-scope-20261216/RESULTS.md`, and
`.artifacts/mpam-reverse-utility-20261217/PROGRESS.md`.
The diagnostic pairs use resident replay with zero LLM wait; they are not
Full1280 native GPU16 performance evidence. No new benchmark or policy change
was made to finalize this selection.
