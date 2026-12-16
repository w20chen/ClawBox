# Deprecated LLC/MPAM variants

As of 2026-12-17, only C0 (default), original C2, original B and MPAM
feedback-v1 are retained project choices. All other LLC/MPAM policy variants
are **deprecated**: class-duration/nested and short-isolated allocation,
pressure-duration, interference-v1, P1/exact-command mappings, MPAM24equal,
H70/T12, B75/B87.5, cross-LLC B/spillover, early background limits and B+MPAM
hybrids, and B locality v1. Fixed SQLGlot/Dask 12-way assignments are deprecated calibration
inputs, not selectable final policies.

Deprecated means historical reproduction only, not a maintained or recommended
new-experiment preset. Existing shared implementation and low-level fields
remain available to read old configurations; no compatibility layer is added.
Do not infer that their presence makes them supported strategy selections.
Frozen input bytes, results and original selection labels remain evidence of
their original date. This status record supersedes those historical labels.

Current choices and commands: [Kunpeng presets](kunpeng/README.md).
The [B locality variant](candidates/b-locality-v1/README.md) is also deprecated.
Its evaluation was stopped after qualification, before any performance run;
it has no measured throughput gain. Default C0 and original B remain unchanged.
MPAM mechanism/evidence: [selection record](MPAM_SELECTION.md).
Archived results: [history](history/README.md). No results or VM assets are deleted.
