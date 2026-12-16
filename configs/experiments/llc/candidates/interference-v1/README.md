> **DEPRECATED (2026-12-17):** historical reproduction only. Use C0 by default
> or the retained MPAM feedback-v1. This notice supersedes earlier selection labels.
> See [deprecation record](../../DEPRECATED.md).

# Historical MPAM interference candidate

Superseded on 2026-12-17 by [feedback-v1](../feedback-v1/README.md) as the current
provisional selection; see the [selection record](../../MPAM_SELECTION.md).
This design and its results remain historical references.

Earlier disposition (2026-12-16): retain this interference-containment
design as an opt-in research candidate and stop experimentation. Do not promote
it to the default or describe it as a measured improvement. The existing
SQLGlot/Dask/PennyLane roles remain unvalidated hypotheses, not established
interferer/beneficiary labels. For evidence-gated use, set
`allow_unvalidated: false`; without paired positive rules this keeps full width.

The completed 16-session diagnostic ran for 384.092 s and recorded zero
containment entries and zero restricted VM seconds. It completed 576 successful
agent-tool calls (1.49964/s), but there was no effective allocation intervention;
the predeclared stop rule skipped the full-width comparison. No gain percentage
can be inferred. All eight SQLGlot sessions also had harmful replay divergence
events. SQLGlot's heavy `PATH=...:$PATH make test` command was unknown to the
classifier; Dask calls lasting about 344 s were predicted at about 1.73 s.
The diagnostic used zero replay LLM wait and resident VMs, so it is not Full1280
performance evidence. Frozen inputs, raw events and cleanup evidence are retained
under `/data/clawbox-mpam-interference-quick-20261216/`; the local report is
`.artifacts/mpam-interference-quick-20261216/RESULTS.md`. No further run is queued.

`baseline.yaml` records that earlier follow-up candidate: C0 CPU placement,
repository-aware test rules, shared eight-way containment of at most one Tool VM
per LLC, and full-width allocation for other VMs. It is implemented, not yet a
demonstrated throughput improvement. The four retained historical presets remain
unchanged. Previous capacity and pressure-duration results are not co-run evidence.

The initial hypothesis restricts a SQLGlot test only while at least two Dask or
PennyLane test VMs run in the same LLC and at least eight Tool VMs are active.
The repository identities and executable/module prefix classes are editable.
`required_classes: [test]` admits test pipelines with `head`/`tail` but excludes
standalone inspection. No exact command hash is used. These roles were chosen
for workload coverage and PMU contrast; neither role has been proven by a paired
interference experiment. The preset therefore explicitly sets
`allow_unvalidated: true` and records every such action as `candidate_containment`.

The library default is `allow_unvalidated: false`. To register genuinely paired
evidence, set a rule's `evidence: paired`, its `evidence_reference` to the retained
experiment, and `net_gain_lower_bound` to its positive fractional lower confidence
bound. Candidate rules cannot declare that measured bound. The configuration
validator checks consistency, not authenticity of the evidence. Disabling unvalidated
rules in this preset leaves all tools full-width until paired rules are supplied.

Duration predicts overlap, not cache sensitivity. Admission requires overlap >=20 s
and two estimated p95 switches costing <=0.5% of it: with 50.37 ms per switch the
actual minimum is 20.148 s. The cost is a conservative prior from the previous
pressure-duration implementation, not a measurement of this new controller.
For paired rules, switch cost must additionally fit within half the lower-bound gain.
One entry and one restore are allowed per call. There is no late entry or retry
after revocation, no waiting for a cache slot, and no tool-type concurrency cap.

Unknown repository/command, missing prediction, unsupported shell syntax, conflicting
calls in one VM, or no matching beneficiaries means full width. A concurrent call
restores full width before it is admitted; finished/expired protection and prediction
overruns revoke existing limits within the placement poll interval (default 0.25 s).
Prediction expiry uses admission age, including launch delay. Restriction budgets
are per LLC. Full-width tools may use all 28 ways, including the restricted region;
this is not an exclusive reservation and does not cap memory bandwidth.

Use the existing workflow, with the retained host and workload files. From the
project root on a configured Kunpeng host:

```bash
bash scripts/clawbox --sudo experiment validate --baseline configs/experiments/llc/candidates/interference-v1/baseline.yaml --workload configs/experiments/llc/kunpeng/workload.yaml
bash scripts/clawbox --sudo experiment qualify --baseline configs/experiments/llc/candidates/interference-v1/baseline.yaml --workload configs/experiments/llc/kunpeng/workload.yaml --host-config configs/experiments/llc/kunpeng/host.yaml --creation-standard /home/weitianc/.config/clawbox/standards/creation-145-20261108/manifest.json --concurrency 16 --receipt /tmp/mpam-interference-qualification.json
bash scripts/clawbox --sudo experiment preflight --baseline configs/experiments/llc/candidates/interference-v1/baseline.yaml --workload configs/experiments/llc/kunpeng/workload.yaml --host-config configs/experiments/llc/kunpeng/host.yaml --creation-standard /home/weitianc/.config/clawbox/standards/creation-145-20261108/manifest.json --qualification /tmp/mpam-interference-qualification.json
```

Run with the same arguments using `experiment run --run-id NEW_ID`; inspect with
`experiment status NEW_ID`, and stop owned resources with `experiment abort NEW_ID`.
Changing a rule/cost threshold requires a new run ID and qualification, not a template
rebuild or KB retraining. Boot-enabled MPAM and mounted resctrl are prerequisites;
there is no new host installation path. Do not replace historical C0 results.
