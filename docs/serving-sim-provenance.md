# Bundled serving simulator provenance

ClawBox ships the `serving_sim/` source tree as a first-class package. Runtime,
setup and experiments do not clone or import `agent-sched-bench-gpu`.

- Original repository: `https://github.com/HCAHOI/agent-sched-bench-gpu`
- Original sim-release base: `ab16142d9835052d5966f3c19679ce6d22789004`
- Imported source snapshot: `9303d0acfab68138b6716e6e8fdb4a524b57b4d7`
- Imported scope: all 124 tracked files in the original `serving_sim/` tree
- Current bundled Git tree (`git rev-parse HEAD:serving_sim`) after local changes:
  `e38039ea618727b65e180aaf2fc05aa357b6f420`. Receipts identify this tree separately
  from the upstream base. The joined service and its load client omit final-turn
  hints. The scheduler protocol rejects those hints. The Dynamo router and
  ThunderAgent shim release retained programs on client termination. Rebuild
  the shim before using ThunderAgent.
- ClawBox adds an optional per-worker DRAM partition and CPU-triggered hybrid
  page transfers in `policies/return_cache.py`. This uses native vLLM block
  allocation and simulated FIFO links. Existing matching shims can be reused.
- License file: none was present in the source snapshot; ClawBox does not assign a license to those files

The snapshot contains these ClawBox development commits after the original base:

1. `4286f62c` Add CPU-aware decode-first scheduling
2. `3f329c14` Preserve scheduler engine identity
3. `92446679` Use measured CPU headroom for refill scheduling
4. `18fd748d` Gate CPU refill on an active utilization band
5. `418b1ea7` Prioritize decode admission without throttling
6. `ef3e17ff` Bound decode admission priority by CPU headroom
7. `f7065826` Add Continuum and ThunderAgent policy arms
8. `600cee92` Normalize imported policy sources
9. `444823fc` Add native scheduler policy smoke
10. `4ea71406` Exercise native ThunderAgent shim
11. `49f82d21` Tighten scheduler signal and policy audit
12. `9303d0ac` Document scheduler comparison workflow

Relative to the original base, the runtime additions are `engine/cpu_refill.py`,
`params/continuum/qwen36-r2-sim-prefill.json`, the `policies/` package,
`routers/dynamo_thunderagent.yaml`, and `signals/scheduler_signals.py`. Existing
files changed by those commits are `AGENTS.md`, `README.md`, `__main__.py`,
`client/client.py`, `client/runner.py`, `engine/hybrid.py`,
`engine/scheduler_adapter.py`, `engine/vllm031.py`, `joined/joined.py`,
`joined/many.py`, `joined/tracelab_load.py`, and `routers/dynamo.py`.

ClawBox-specific installation, lifecycle, configuration, CPU-to-GPU signal
publication and experiment receipts remain outside `serving_sim/`, under
`clawbox/integrations/` and `clawbox/experiments/`. This keeps the imported
source recognizable while making ClawBox the only runtime source dependency.
