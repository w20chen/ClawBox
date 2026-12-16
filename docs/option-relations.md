# Configuration ownership and option relationships

Every run has one baseline and one workload. A baseline selects one policy;
workload cases, concurrency levels and repetitions expand it into trials. A
comparison uses several baselines with the same workload. Fields have one owner
and are resolved directly from these two files.

```mermaid
flowchart TD
  B[baseline: system, policy, inference, evidence] --> V[Validate and resolve]
  W[workload: tasks, submission, validation] --> V
  V --> F[Frozen run snapshot]
  F --> Q[Host checks and qualification]
  Q --> R[Existing experiment worker]
```

## Ownership

| File/section | Responsibility |
| --- | --- |
| baseline `environment` | Runtime and default Tool templates/shapes; CPU/NUMA pools; physical and admission budgets; storage/cache/native settings |
| baseline `mechanisms` | Admission, runtime control, placement, idle reclaim, shared memory, checkpoint, prewarm, deployment and action selection |
| baseline `conditions`, `evidence` | Prediction source, trained artifacts and measured cost/sharing evidence |
| baseline `inference`, `agent` | Replay/API/serving simulator, model timing and agent integration |
| baseline `execution`, `measurement` | Creation/installation limits, timeouts, optional probes, sampling and stabilization |
| workload `tasks` | Task source/manifest or explicit cases; repetitions, assignment, rollouts per case, task-specific Tool templates |
| workload `submission` | Offered session levels, arrivals, randomization/seed, active-session bound and observation window |
| workload `validation` | Default final task check; individual cases may provide their own check |
| CLI / machine environment | Service connections, credentials, result root; cannot override baseline target node or case network ownership |

Physical capacities, admission promises, configured guest sizes and measured
consumption are different quantities. Declaring capacity does not prove it is
available. Host preparation plans, credentials and immutable traces/KB files
remain supporting inputs. Baselines reference their verified resources; loading
configuration does not apply host plans, rebuild images or replace template IDs.

## Dependencies, independence and exclusions

?Independent? below means independently selectable, not additive performance.
Shared CPU, DRAM and disk budgets create interactions even between independent
switches. JSON Schemas list every field and default; validation checks cross-field
rules after combining the two files.

| Options | Relationship and reason |
| --- | --- |
| Selected LLC policies | [Four independent baselines](../configs/experiments/llc/kunpeng/README.md): **C0 (default)**, original C2, original B, and **MPAM feedback-v1**. Share workload and non-placement settings; host SMT stays enabled. The maintained Full1280 baseline also uses C0. All other LLC/MPAM variants are [deprecated](../configs/experiments/llc/DEPRECATED.md); historical fields below do not make them current choices. Selection does not imply measured benefit. |
| Admission `off/fixed/predicted` | Mutually exclusive strategies for Tool growth admission. Fixed needs a calibrated static MiB budget; predicted needs a matching prediction artifact. VM lifecycle admission remains separate. |
| Runtime memory protection / CPU release boost / proactive memory reclaim | Separate switches. CPU boost requires managed, fixed LOCAL placement. Their effects interact through CPU and memory pressure. |
| C0/C2/B/MPAM | Select one CPU policy; default C0. C2/B narrow CPU affinity. MPAM feedback-v1 preserves the selected CPU pool and needs guest PMU counters plus MPAM/resctrl. B+MPAM command masks are deprecated. All three optimization policies require managed placement, explicit pools, a VM cgroup and suitable cache topology. |
| MPAM feedback-v1 | `mpam_class_policy.layout: feedback_shared` and `feedback` settings; no tool classes or predicted-duration gating. Default full width; online guest-PMU trials precede bounded holds. Requalify and use a new run ID after changes; no image rebuild, retraining or host apply on an already enabled host. |
| MPAM class-duration (deprecated) | `mpam_class_policy` requires policy `mpam` and a prediction artifact; cannot mix with legacy masks, priority tuning, deferral or arrival gating. Overrides background/protected-head rules. Reuses duration prediction independently of memory admission. `layout: short_isolated` requires identical `[S,L,L]` widths in all classes with S+L equal to hardware ways; unknown or mixed concurrent classes use full width. It isolates known short/long allocation masks, not memory bandwidth. Prefixes and bands are editable; new qualification and run ID required, no image rebuild, host apply or retraining on a prepared host. |
| MPAM historical command classes (deprecated) | A nonempty `mpam_tool_masks` replaces the two-group rule for `mpam` or adds L3 control to `b`. Both require MPAM and mounted resctrl. Allow one group per distinct mask (including the optional `'*'` default) plus one full-width group. Requalify the baseline and use a new run ID. |
| MPAM profiling (deprecated) | Lists in `mpam_tool_masks` assign cohorts by session index and command. Keep session order fixed across comparisons. Change lists to single integers for deployment. Requalify and use a fresh run ID. No image build, host apply or retraining is needed on a prepared host. |
| MPAM pressure-duration (deprecated) | `mpam_class_policy.layout: pressure_shared` requires `pressure` thresholds and full-width medium/long class bands. Reuses ToolKB duration; `classes[].protect_long` marks protection priors. Local CPU load plus distinct active/protected VM counts gate short limits, with hysteresis and stale-load fallback. Unknown or mixed full-width requests take precedence. Idle reuse affects background Tool vCPU execution until expiry, but never Runtime or VMM/I/O threads. Deprecated; not a retained strategy. |
| MPAM history rules (deprecated) | A `sha256:` command key in `mpam_tool_masks` takes precedence over a tool-name key. Quoting, paths and whitespace must match the historical command. Changing rules requires qualification and a new run ID. Keep the profile evidence separate from evaluation results. |
| MPAM L3 priority (deprecated) | `mpam_mask_priorities` requires L3PRI support and an explicit mask for every configured priority. Commands using the same mask share one priority. Requalify and use a fresh run ID. |
| MPAM for long calls (deprecated) | `mpam_defer_seconds` requires `mpam_tool_masks`. Positive `mpam_min_recent_calls` also requires a positive delay. Both default to zero. Requalify and use a new run ID. A prepared MPAM host needs no host apply, image rebuild or retraining. |
| B and memory admission | Independent choices in every prediction mode. Off/fixed does not require a memory estimate; fixed still reserves its configured MiB budget. Predicted admission still requires valid memory evidence. Missing provider is an error; a valid prediction without an eligible duration leaves that call unbound. |
| Control polling and measurement | C2/B use `tool_call_cpu_poll_interval_seconds` (0.25 s). Set 1 s explicitly for historical Full C2. With MPAM, `mpam_occupancy_interval_seconds` can reduce occupancy sampling independently. Requalify changed settings and use a new run ID. |
| Placement `affinity/snapshot_aware` | Retired branching policies; rejected with the managed store. Use ordinary managed session placement. |
| `template_affinity` | A separate placement preference requiring physical template-sharing evidence. It is not the specialized branching `affinity` enum. |
| Idle reclaim `off/wait/gpu` | Mutually exclusive victim-selection strategies. `gpu` requires online serving_sim signals. |
| Idle reclaim scope `tool/agent_and_tool` | Selects which VMs can be parked. Both scopes work with wait or GPU selection. Pair scope adds Runtime checkpoint/restore cost. |
| GPU signals and reclaim | Signal consumption also serves next-use residency, page preparation or explicit prewarm. Those uses do not force the GPU victim-selection strategy. |
| `restore.prewarm` | Independent mode: off (default) or eta, with positive `prewarm_lead_seconds` (default 2 s). Uses fresh response forecasts. Requires snapshots and serving_sim. It works with wait/GPU reclaim and either scope; resident VMs are skipped. |
| Checkpoint incremental-cow / block-zstd | The single supported backend uses immutable incremental layers and independently compressed blocks. Idle reclaim off disables checkpoint creation; original templates retain native file mappings. |
| Storage disk/warm-only/tiered | Mutually exclusive destinations. WARM requires a configured DRAM pool; disk requires COLD storage. Resident runs retain declared settings but perform no idle checkpoints. |
| Residency lru/value/next-use | Mutually exclusive replacement policies. Value and next-use require reclaim and tiered storage when active; value needs its measured cost model. Next-use additionally needs serving_sim, but not GPU reclaim or pair scope. |
| Hot-page preparation | Bounded background sampling selects private hot ranges for native restore. Active VMs pin their snapshot backing; running pages are never reclaimed. Private COLD I/O uses `O_DIRECT`; templates retain ordinary page-cache sharing. |
| Shared borrowing off/hard/pressure | Mutually exclusive borrowing policies, independent of whether snapshots exist. Borrowing needs a positive allowance and physical WARM pool. |
| Borrowing + managed snapshot store | Stored shared snapshots, bounded codec workspace, external occupancy and live borrowing share one budget. Restored private pages use running VM budgets. Local compressed capacity is carved out of local admission limits. |
| Action selection context-first | Active Tool admission/progress uses borrow then one safe idle checkpoint fallback. Idle/model-wait pressure uses checkpoint then one live-VM borrow fallback. The actions are not compared with a shared cost score. |
| Deployment os-default | A deliberately bundled uncontrolled baseline: OS placement, no Tool admission/runtime controls/borrowing/affinity, resident VMs. This is not a general switch orthogonal to managed mechanisms. |
| Resident capacity accounting | Managed resident-only ledger; excludes snapshots and shared borrowing. Reservation scale in (0,1] requires this mode. Discounted reservations are promises, not measured RAM. |
| CPU QoS | Managed placement/cgroup required; group-idle requires enabled QoS. Workload case labels determine which sessions get each class. |
| Grouped submission | Offered count must equal number of cases ? rollouts per case. Each group shares an arrival time; each rollout has separate VMs. Other assignments require rollouts_per_case=1. |
| Offered sessions / max active / creation | Offered count specifies work; max active caps live sessions; creation caps VM startup. Dependency-install-specific caps are not supported. No CPU/LLC optimization may wait for an optimization slot. |
| Qualification concurrency | Uses the derived smoke's active-session bound, respecting the formal active cap and fixed slots. No inference key may impose a hidden cap on a formal run. |
| Inference configuration | Closed typed key set. Managed serving_sim requires launch/model/endpoint/catalog settings; replay/API reject simulator keys. ClawTune config owns model/endpoint/credential and conflicts with duplicate inline values. |
| Simulator CPU allocation | `cores` equals CPU-pool length; a single cluster uses that pool. Multiple clusters use one CPU each, cycling through the pool, so excess clusters share CPUs. `describe --json` shows actual assignments. |
| Simulator persistence | `native` and `final` currently have identical native flushing/final-summary behavior; labels are not an independent performance variable. |
| Tool templates / network | Case templates change identity and shape. Tool internet access is exclusively the baseline policy; case network overrides are rejected. |

The remaining restrictions above describe actual implementation requirements or
a named experimental control, rather than accidental coupling. In particular,
OS-default and resident-capacity accounting are intentionally compound modes.
Changing them into arbitrary combinations would change the experiment method.
`evidence.idle_reclaim_costs` and pressure-control `amortization_factor` were
unused by context-first and are no longer accepted. Measured residency/peer
restore costs remain supported where the respective algorithm consumes them.

## Changing a configuration

Any baseline/workload change requires a new run ID. Policy thresholds, arrival
settings, polling and prewarm events do not by themselves require host apply,
image rebuild or retraining. Changed CPU pools/mounts/native services require host
check/apply; changed guest contents or shapes require suitable new templates;
changed predictor training inputs require a new artifact and matching provenance.
Keep task arrivals and replay timing fixed during a policy comparison.

`resolve` and `describe --json` expose effective settings before launch. Saved
limits remain explicit. Unsupported combinations fail before VM creation; they
are not silently replaced by a different algorithm. Historical schema 3/4 runs
are preserved on disk but are not accepted by the new launcher.
