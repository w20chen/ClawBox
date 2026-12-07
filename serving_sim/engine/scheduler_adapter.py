"""Shared native vLLM request/output protocol; scheduler construction belongs to vllm031."""
from __future__ import annotations

import time as _time
import os
from pathlib import Path
from typing import Any, Callable

from serving_sim.workload.call import OUT_BASE
from serving_sim.workload.call import prompt_tokens
from serving_sim.core.vclock import VirtualTime


HF_DIR = Path(__file__).resolve().parent.parent / "params" / "hf"
KV_DTYPES = {"fp8": "float8_e4m3fn"}            # --kv-cache-dtype -> the torch dtype of the KV cache spec



OVERLAYS: dict = {}

_ENVS_CACHED = False


def _known_prefix_hasher(native: Callable[[Any], list[bytes]],
                         prefix: tuple[bytes, ...]) -> Callable[[Any], list[bytes]]:
    """Seed a proven full-block prefix once; later token appends use native code."""
    def initial(request: Any) -> list[bytes]:
        request.block_hashes.extend(prefix)
        request._block_hasher = native
        return native(request)
    return initial


def pin_simulated_platform() -> None:
    """Require vLLM's device-free UnspecifiedPlatform, as on a host without NVML (serving_sim._hide_nvml)."""
    import vllm.platforms as platforms
    from vllm.platforms.interface import UnspecifiedPlatform
    if platforms._current_platform is None:
        platforms._current_platform = UnspecifiedPlatform()
    elif type(platforms._current_platform) is not UnspecifiedPlatform:
        raise RuntimeError(f"vLLM platform already resolved to {type(platforms._current_platform).__name__}")

def kv_transfer(role: str, tier_blocks: int, B: int, kvb: int, engine_id: str, kv_pool: str | None = None):
    """kv transfer."""
    from vllm.config import KVTransferConfig
    off = dict(kv_connector="OffloadingConnector", kv_role="kv_both",
               kv_connector_extra_config=dict(cpu_bytes_to_use=tier_blocks * B * kvb, self_describing_kv_events=True))
    if kv_pool is not None:
        raise ValueError(f"kv_pool {kv_pool!r}")
    nixl = dict(kv_connector="NixlConnector", kv_role="kv_both")
    if role == "A":
        return KVTransferConfig(**off, engine_id=engine_id) if tier_blocks else None
    if not tier_blocks:
        return KVTransferConfig(**nixl, engine_id=engine_id)
    return KVTransferConfig(kv_connector="MultiConnector", kv_role="kv_both", engine_id=engine_id,
                            kv_connector_extra_config=dict(connectors=[nixl, off]))


def build_scheduler(*args, **kwargs):
    raise RuntimeError("Only the vLLM0.31 adapter is supported")


class SchedulerAdapter:
    """One native scheduler protocol instance; `publisher` takes the scheduler's KV event batches."""
    aborts_at_result = True                       # step_with_batch_queue reads aborts after future.result()
    empty_step_ms = None                          # an empty batch: the stack's engine_loop.empty_step_ms
    build = staticmethod(build_scheduler)         # the version's scheduler construction (vllm031.py has its own)
    overlays_by_name = OVERLAYS

    def __init__(self, sim, ecfg: dict, role: str, engine_id: str, async_scheduling: bool, publisher):
        from vllm.distributed.kv_transfer.kv_connector.v1.nixl import base_scheduler, pull_scheduler
        # Keep the stable cluster identity passed by EngineReal.  The CPU-refill
        # cadence is per engine and must not depend on private vLLM scheduler
        # attributes (which do not expose this identifier).
        self.engine_id = engine_id
        self.overlays = [self.overlays_by_name[name](sim, ecfg) for name in ecfg["overlays"]]
        # per-program state lives only in overlays; one without it says so (takes_releases False)
        self.takes_releases = any(getattr(o, "takes_releases", True) for o in self.overlays)
        self.sim = sim
        vt = VirtualTime(sim)
        base_scheduler.time = pull_scheduler.time = vt
        for o in self.overlays:
            for m in o.clock_modules:
                m.time = vt
        self.B = ecfg["block"]
        self.cpu_refill_mode = str((sim.cfg.get("cpu_refill") or {}).get("mode", "off"))
        collaboration_mode = str((sim.cfg.get("collaboration") or {}).get("mode", "off"))
        if (self.cpu_refill_mode == "decode-admission-first"
                or collaboration_mode in {
                    "events-priority", "prediction-priority", "joint-priority", "joint-sjf",
                }):
            # vLLM owns ordering and preemption. The adapter supplies only the
            # public policy choice and per-request priorities.
            ecfg["scheduling_policy"] = "priority"
        self.vc, self.sched, self.hasher = self.build(ecfg, role, async_scheduling, engine_id, self.overlays)
        self.acceptance = None
        if ecfg.get("mtp_k") is not None:             # MTP: measured accepted drafts per verify step (mtp.py)
            from serving_sim.engine.mtp import Acceptance
            self.acceptance = Acceptance(ecfg["mtp_k"])
            self.mtp_k = ecfg["mtp_k"]
            self.mtp_steps = self.mtp_drafted = self.mtp_accepted = 0
        if ecfg.get("cache_layout") == "hybrid":
            self.B = ecfg["block"]  # native resolved hash unit, not the scheduler alignment
        self.sched.kv_event_publisher = publisher
        self.qsize = self.vc.max_concurrent_batches
        hf = self.vc.model_config.hf_text_config if ecfg.get("cache_layout") == "hybrid" else self.vc.model_config.hf_config
        self.n_layers = hf.num_hidden_layers
        # the configured connector class names of the card's parts, in metadata order (MultiConnector: its
        # sub-connectors)
        kt = self.vc.kv_transfer_config
        if kt is None:
            self.parts = []
        elif kt.kv_connector == "MultiConnector":
            self.parts = [c["kv_connector"] for c in kt.kv_connector_extra_config["connectors"]]
        else:
            self.parts = [kt.kv_connector]
        from serving_sim.engine.decode_fast import DecodeFast
        self.decode_fast = DecodeFast(self, ecfg, role)
        mode = os.environ.get('SERVING_SIM_PROMPT_REUSE', 'on' if self.decode_fast.mode == 'on' else 'off')
        if mode not in ('off', 'on'):
            raise ValueError('SERVING_SIM_PROMPT_REUSE must be off or on')
        # CPU-modeled runs retain native input construction and object lifetime.
        self.reuse_prompt = mode == 'on' and sim.cfg.get('real_cpu_factor') is None
        if self.reuse_prompt or (self.decode_fast.mode == 'on' and self.decode_fast.supported):
            from serving_sim.engine.decode_fast import require_verified_native
            require_verified_native()
        self._prefix_requests = self._prefix_reused = self._prefix_computed = 0

    def on_wake(self) -> None:
        """EngineCore.__init__ ends with envs.enable_envs_cache() (vllm/v1/engine/core.py:250): environment
        variables are read once from then on. Here once every engine is built (a later build still needs the
        uncached flag dance)."""
        global _ENVS_CACHED
        if not _ENVS_CACHED:
            from vllm import envs
            envs.enable_envs_cache()
            _ENVS_CACHED = True

    # -- requests ----------------------------------------------------------------------------------------------
    def add(self, call, kv_transfer_params: dict | None) -> None:
        from vllm.sampling_params import SamplingParams
        from vllm.v1.request import Request
        extra = {k: v for o in self.overlays for k, v in o.extra_args(call).items()} or None
        state = getattr(call.session, 'prompt_state', None)
        previous_keys = None if state is None else state.token_keys
        tokens = prompt_tokens(call.keys(self.B), call.P, self.B, call.uid, state)
        hasher, reused = self.hasher, 0
        seed = None
        scheme = None
        if self.reuse_prompt and state is not None:
            from vllm.v1.core import kv_cache_utils
            seed = kv_cache_utils.NONE_HASH
            native_block = self.sched.kv_cache_manager.block_pool.hash_block_size
            scheme = (self.vc.cache_config.prefix_caching_hash_algo, native_block)
            if (state.native_key_scheme == scheme and state.native_key_seed == seed
                    and state.native_token_keys is previous_keys):
                reused = min(state.token_reused * self.B // native_block, len(state.native_blocks))
                if reused:
                    hasher = _known_prefix_hasher(self.hasher, state.native_blocks[:reused])
        policy = getattr(self.sim, "cpu_refill", None)
        priority = 0 if policy is None else policy.request_priority(call.kind)
        collaboration = getattr(self.sim, "collaboration", None)
        if collaboration is not None:
            priority = min(priority, collaboration.request_priority(call))
        req = Request(str(call.uid), tokens,
                      SamplingParams(max_tokens=call.O, ignore_eos=True, detokenize=False, extra_args=extra), None,
                      arrival_time=call.engine_arrival, priority=priority, block_hasher=hasher)
        if self.reuse_prompt:
            self._prefix_requests += 1
            self._prefix_reused += reused
            self._prefix_computed += len(req.block_hashes) - reused
            if state is not None:
                state.native_key_scheme = scheme
                state.native_key_seed = seed
                state.native_token_keys = state.token_keys
                state.native_blocks = tuple(req.block_hashes)
        if call.kind == "prefill":                    # Dynamo's prefill request (do_remote_decode, max_tokens 1)
            req.kv_transfer_params = dict(do_remote_decode=True)
        elif call.kind == "decode":                   # the P response's params, as the frontend forwards them
            req.kv_transfer_params = dict(kv_transfer_params)
        if self.acceptance is not None:
            self.acceptance.add(req.request_id, call.request_id)
        self.sched.add_request(req)

    def prompt_reuse_stats(self) -> dict[str, int | str]:
        """Execution-only prefix work, separate from scientific run statistics."""
        return dict(mode='on' if self.reuse_prompt else 'off', requests=self._prefix_requests,
                    reused_blocks=self._prefix_reused, computed_blocks=self._prefix_computed)

    def abort(self, rid: str) -> None:
        from vllm.v1.request import RequestStatus
        self.sched.finish_requests(rid, RequestStatus.FINISHED_ABORTED)

    def release(self, program: str, completed: bool, last_step: int) -> None:
        for o in self.overlays:
            o.release(self.sched, program, completed, last_step)

    def collaboration_signal(self, event: dict, config: dict) -> int:
        applied = 0
        for overlay in self.overlays:
            callback = getattr(overlay, "collaboration_signal", None)
            if callback is not None:
                applied += int(bool(callback(self.sched, event, config)))
        return applied

    # -- a step --------------------------------------------------------------------------------------------------
    def schedule(self):
        policy = getattr(self.sim, "cpu_refill", None)
        if policy is None:                           # off mode retains the original call path
            return self.decode_fast.schedule(self.sched.schedule)
        decision = policy.before_schedule(self.sched, self.engine_id)
        if not decision.applied:
            return self.decode_fast.schedule(self.sched.schedule)
        out = self.decode_fast.schedule(
            lambda: self.sched.schedule(throttle_prefills=decision.throttle_prefills)
        )
        policy.after_schedule(decision, out)
        return out

    def has_requests(self) -> bool:
        return self.sched.has_requests()

    def metas(self, out) -> list:
        """The scheduler output's connector metadata, one per part."""
        m = out.kv_connector_metadata
        if m is None:
            return [None] * len(self.parts)
        return list(m.metadata) if len(self.parts) > 1 else [m]

    def sample(self, out) -> list:
        """The request ids that sample a token at the end of this batch: it completes their prefill or decodes them
        (is_prefill_chunk was set by _update_after_schedule inside schedule())."""
        reqs = self.sched.requests
        return [rid for rid in out.num_scheduled_tokens if rid in reqs and not reqs[rid].is_prefill_chunk]

    @staticmethod
    def preempted(out):
        return out.preempted_req_ids or ()

    def prefill_stats(self, rid: str) -> tuple[int, int]:
        """vLLM's prefill stats of the request's admission (scheduler.py:899-905; not reset by a preemption),
        reported with its first output as usage cached_tokens: the local prefix-cache hit, and that plus the
        connector's tokens (tier load, NIXL read)."""
        ps = self.sched.requests[rid].prefill_stats
        return ps.num_local_cached_tokens, ps.num_cached_tokens

    def counts(self) -> list:
        """The step log's running, waiting, wait_remote, kv_usage."""
        running, waiting = self.sched.get_request_counts()
        wait_remote = sum(1 for q in self.sched.skipped_waiting if q.status.name == "WAITING_FOR_REMOTE_KVS")
        return [running, waiting, wait_remote, self.sched.get_kv_cache_usage()]

    @staticmethod
    def composition(out) -> tuple:
        """(scheduled tokens per request id, (request id, computed tokens) of every scheduled request, total)."""
        cached = out.scheduled_cached_reqs
        pairs = [(r.req_id, r.num_computed_tokens) for r in out.scheduled_new_reqs]
        pairs += list(zip(cached.req_ids, cached.num_computed_tokens))
        return out.num_scheduled_tokens, pairs, out.total_num_scheduled_tokens

    def connector_output(self, card, out=None, parts=()):
        """connector output."""
        if self.sched.connector is None:
            return None, False
        from vllm.distributed.kv_transfer.kv_connector.v1.multi_connector import MultiKVConnectorWorkerMetadata
        from vllm.distributed.kv_transfer.kv_connector.v1.offloading.common import OffloadingWorkerMetadata
        from vllm.v1.outputs import KVConnectorOutput
        reports = [p.report(out, m) if hasattr(p, "report") else None for p, m in parts] or [None] * len(self.parts)
        off = OffloadingWorkerMetadata(completed_jobs={j: 1 for j in card.jobs_done}) if card.jobs_done else None
        metas = [r["worker_meta"] if r else (off if p == "OffloadingConnector" else None)
                 for p, r in zip(self.parts, reports)]
        wm = metas[0] if len(self.parts) == 1 else (MultiKVConnectorWorkerMetadata(metadata=tuple(metas))
                                                    if any(m is not None for m in metas) else None)
        recving, sending = set(card.recvd), set(card.sent)
        extra = {}
        for r in filter(None, reports):
            recving |= r["finished_recving"] or set()
            sending |= r["finished_sending"] or set()
            for k in ("failed_recving", "invalid_block_ids"):
                if r[k]:
                    extra[k] = extra.get(k, set()) | r[k]
        report = KVConnectorOutput(finished_recving=recving or None, finished_sending=sending or None,
                                   kv_connector_worker_meta=wm, **extra)
        reported = bool(recving or sending or wm is not None or extra)
        card.recvd, card.sent, card.jobs_done = set(), set(), []
        return report, reported

    def update(self, out, sample: list, report) -> tuple[list, float]:
        """Update the oldest batch through native code or the verified decode transition."""
        return self.decode_fast.update(out, sample, report, self._native_update)

    def _native_update(self, out, sample: list, report) -> tuple[list, float]:
        """The batch's fake worker output, then update_from_output: (request id, new token ids, finish reason, kv
        transfer params) of every output, and the update's thread CPU time."""
        from vllm.v1.outputs import ModelRunnerOutput
        ids = list(out.num_scheduled_tokens)
        sampled = set(sample)
        spec = out.scheduled_spec_decode_tokens
        # A step from the waiting queue (new or resumed; the V2 runner folds resumed requests into new) starts
        # inside the prefill: its drafts are padding, rejected by the runner (gpu/spec_decode/rejection_sampler.py:
        # 106-109). Only running-queue drafts are real proposals.
        padded = {r.req_id for r in out.scheduled_new_reqs}
        tokens = [[OUT_BASE + int(rid)] * (1 + (0 if rid in padded else self._accepted(rid, len(spec.get(rid, ())))))
                  if rid in sampled else [] for rid in ids]
        mro = ModelRunnerOutput(req_ids=ids, req_id_to_index={rid: i for i, rid in enumerate(ids)},
                                sampled_token_ids=tokens, kv_connector_output=report)
        c0 = _time.thread_time()
        result = self.sched.update_from_output(out, mro)
        if self.acceptance is not None and not self.vc.scheduler_config.async_scheduling:
            # Synchronous EngineCore.post_step hands the drafter's proposals to the scheduler (core.py:661-668);
            # under async scheduling the scheduler keeps placeholders itself (async_scheduler.py:25-50).
            from vllm.v1.outputs import DraftTokenIds
            live = [rid for rid in ids if rid in sampled and rid in self.sched.requests]
            self.sched.update_draft_token_ids(DraftTokenIds(live, [[OUT_BASE + int(rid)] * self.mtp_k for rid in live]))
        cpu_s = _time.thread_time() - c0
        outputs = [(o.request_id, o.new_token_ids, o.finish_reason, o.kv_transfer_params)
                   for eco in result.values() for o in eco.outputs]
        if self.acceptance is not None:
            for rid, _, finish, _ in outputs:
                if finish is not None:
                    self.acceptance.drop(rid)
        return outputs, cpu_s

    def _accepted(self, rid: str, drafted: int) -> int:
        """Drafts the verify step accepted: none without drafts, else the call's measured sequence."""
        req = self.sched.requests.get(rid)
        if not drafted or req is None or req.is_finished():
            return 0                                  # finished while in flight: update_from_output skips it
        accepted = self.acceptance.accepted(rid, drafted)
        self.mtp_steps += 1
        self.mtp_drafted += drafted
        self.mtp_accepted += accepted
        return accepted

    # -- NIXL ------------------------------------------------------------------------------------------------------
    def lease_s(self) -> float:
        """The NIXL scheduler side's kv_lease_duration (P holds a finished prefill's blocks that long for a D)."""
        c = self.sched.connector
        return getattr(c, "_connectors", [c])[0].connector_scheduler._kv_lease_duration

    @staticmethod
    def delays_free(params: dict) -> bool:
        """P's request_finished held the blocks for a D (pull_scheduler.py:236 delay_free_blocks)."""
        return any(len(g) > 0 for g in params["remote_block_ids"])

    def wake_at(self) -> float | None:
        """A sleeping engine needs no timed wake (arrivals, aborts and completions start work) but its overlays'."""
        ends = [w for o in self.overlays if (w := o.wake_at(self.sched, self.sim.t)) is not None]
        return min(ends) if ends else None

    def metrics(self) -> dict:
        running, waiting = self.sched.get_request_counts()
        return dict(kv_usage=self.sched.get_kv_cache_usage(), running=running, waiting=waiting)

    def stats(self) -> dict:
        stats = {} if self.acceptance is None else dict(
            mtp_verify_steps=self.mtp_steps, mtp_drafted=self.mtp_drafted, mtp_accepted=self.mtp_accepted)
        for overlay in self.overlays:
            if hasattr(overlay, 'stats'):
                stats.update(overlay.stats(self.sched))
        return stats


from serving_sim.policies.continuum import Continuum, ContinuumRetention
OVERLAYS["continuum"] = Continuum
OVERLAYS["continuum-retention"] = ContinuumRetention
