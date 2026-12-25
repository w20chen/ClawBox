"""Native vLLM0.31 scheduling under a virtual clock. Worker stand-ins complete token sampling and connector transfers at calibrated deadlines; native scheduler/cache decisions remain unchanged."""
from __future__ import annotations

import heapq
import random
import time as _time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field

from serving_sim.engine import stepmodel
from serving_sim.engine.cluster import Card
from serving_sim.engine.connectors import STANDINS
from serving_sim.engine.connectors import NixlPull
from serving_sim.routers.view import RouterView
from serving_sim.engine.vllm031 import VERSION as V031
from serving_sim.engine.vllm031 import VLLM031

VERSIONS = {V031: VLLM031}     # vLLM version -> its adapter
# The stacks a layout of these engines runs (stack.load_stack): a descriptor of a version with a layout adapter (the
# are the scheduler's own configuration (None: any).
SUPPORTED = dict(engine="vllm", engine_versions={"0.28.0", V031}, block_size=None, kv_bytes_per_token=None, dense=None)


class _Publisher:
    """The scheduler's KV event publisher: each batch goes to the engine's RouterView, then to the subscribers."""

    def __init__(self, engine):
        self.engine = engine

    def publish(self, batch) -> None:
        self.engine.view.publish(batch)
        for fn in self.engine.kv_subscribers:
            fn(batch)

    def shutdown(self) -> None:
        pass


from serving_sim.core.steplog import StepLog, StepSpill

SWITCHES = {
    'decode_time_scale': 'Non-physical, for host-load tests at other GPU speeds: multiply the decode part of each step '
                         '(hybrid_stepmodel.scheduled_step_ms) by this factor > 0; the prefill part and block '
                         'copy/zero work are unchanged (default None)',
    'tpot_ms': 'Non-physical, for host-load tests at other GPU speeds: replace the decode part of each step by '
               'tpot_ms x the mean tokens a decode row emits per step, so a decode emits one token per tpot_ms '
               '(default None; excludes decode_time_scale)',
}
DECODE_TIME_SWITCHES = ('decode_time_scale', 'tpot_ms')

# RealEngine's step log, one row per batch (results frame real_steps after the card index)
STEP_COLUMNS = ["t_sched", "t_end", "n_dec", "n_pf", "pt", "running", "waiting", "wait_remote", "kv_usage",
                "preempted", "resumed", "tokens", "sched_cpu_s", "t_start", "dctx", "attn", "update_cpu_s"]


def release_steps(sim, spill: StepSpill | None = None) -> None:
    """Count the new step rows into the fit coverage, then release the rows no event still reads or updates: appended
    to `spill` on disk (an offline run exports its whole step log at the end) or dropped (the online service never
    exports it). A step log otherwise grows ~20-40 KB per call."""
    from serving_sim.engine.validity import fit_coverage
    fit_coverage(sim)
    for e in sim.engines:
        keep = [sim._fit_coverage_offsets[e.idx][0], *(b.log for b in e.gpu if b.log >= 0)]
        span = e.decode_span
        if span.active or span.anchor is not None:    # running, or suspended and able to resume
            keep += [span.log_base, *(b.log for b in [*span.old, *(span.anchor or [])] if b.log >= 0)]
        if spill is None:
            e.steps_log.forget_before(min(keep))
        else:
            spill.take(e.idx, e.steps_log, min(keep))


@dataclass
class Batch:
    out: object                       # SchedulerOutput
    sample: list                      # request ids that sample a token at the end of this batch
    t_sched: float
    t_start: float
    t_end: float
    ntok: int
    report: object                    # the worker's KVConnectorOutput for this batch (polled at launch)
    reported: bool                    # the poll reported a completion
    log: int = -1                     # the batch's row in the card's step log
    parts: list = field(default_factory=list)     # (connector stand-in, its metadata) of this batch
    noise: float = 1.0                # the batch's noise factor


class RealEngine:
    """A vLLM scheduler on `sim`'s clock (module docstring). `ecfg` is a resolved layout entry
    (config.resolve_layout); `sm` the step model; `cards` the cluster's card registry, which this engine's card
    joins."""

    def __init__(self, sim, idx: int, role: str, ecfg: dict, sm: dict, noise_seed, cards: dict,
                 async_scheduling: bool = True):
        if ecfg["engine_version"] != "0.31.0":
            raise ValueError("vLLM0.28 execution is retired; select 0.31.0 explicitly for historical cost tables")
        self.sim, self.idx, self.role, self.e, self.sm = sim, idx, role, ecfg, sm
        self.B = ecfg["block"]
        self.kvb = ecfg["kv_bytes_per_token"]
        if ecfg.get("cache_layout") == "hybrid" and (ecfg.get("cpu_tier_bytes") or ecfg.get("nixl")):
            if sm["form"] != "hybrid_op":
                raise NotImplementedError("PROVISIONAL: hybrid transfers require the calibrated hybrid_op form")
        if (role in "PD") != bool(ecfg.get("nixl")):
            raise ValueError(f"RealEngine: role {role} with nixl={ecfg.get('nixl')}: P and D cards run NIXL, A not")
        if (ecfg['tier_blocks'] or ecfg.get('cpu_tier_bytes')) and not {'tier_store_rate', 'tier_load_rate'} <= set(sm):
            from serving_sim.engine.stack import load_stack
            from serving_sim.engine.topology import warn
            sm.update(load_stack('qwen3-32b', SUPPORTED).tier)
            warn(sim.cfg['validity'], f'card {idx}: tier uses nearest qwen3-32b physical-byte rates and latency')
        if sm["form"] == "hybrid_op":
            from serving_sim.engine.hybrid_stepmodel import prepare_model
            self.sm = prepare_model(sm)
        # (switch, value) of the one decode-time switch that is set (topology.configure checks them), else None
        self.decode_time = next(((k, float(sim.cfg[k])) for k in DECODE_TIME_SWITCHES
                                 if sim.cfg.get(k) is not None), None)
        if self.decode_time is not None and sm["form"] != "hybrid_op":
            raise ValueError(f'{self.decode_time[0]}: hybrid_op step model only')
        self.engine_id = f"e{idx}"
        self.card = Card(self.engine_id, self, role, cards)
        self.v = VERSIONS[ecfg["engine_version"]](sim, ecfg, role, self.engine_id, async_scheduling,
                                                  _Publisher(self))
        if ecfg.get("cache_layout") == "hybrid":
            self.B = self.v.B
        # The block a KV router indexes: vLLM's BlockStored events and Dynamo's registration use the scheduler's
        # block; B (the prefix-hash unit, finer with prefix_match_unit) is the token-key unit only.
        self.router_block = ecfg.get("scheduler_block", self.B)
        self.view = RouterView(bool(ecfg["tier_blocks"] or ecfg.get("cpu_tier_bytes")), self.B,
                               hybrid=ecfg.get("cache_layout") == "hybrid")
        self.kv_subscribers: list = []                # consumers of the raw KV event batches (routers/dynamo.py)
        self.qsize = self.v.qsize
        self.cpu_factor = sim.cfg.get("real_cpu_factor")
        if sim.cfg.get("request_signals") and self.cpu_factor is not None:
            raise ValueError("real_cpu_factor cannot include request-signal hook overhead; disable one")
        self.noise = None if noise_seed is None else random.Random(noise_seed)
        self.inbox: list = []
        self.gpu: deque[Batch] = deque()
        self.gpu_free = 0.0
        self.cpu_free = 0.0
        self.engine_busy = self.wake_pending = False  # engine_busy: the engine thread is not asleep (_resume)
        self.stalled = False
        self.flush_wait: set = set()                  # flushed jobs the engine thread still waits for
        self.aborts: list = []                        # aborts in the input queue, not yet read by the engine thread
        self.releases: list = []
        self.collaboration_signals: list[tuple[dict, dict, Callable | None]] = []
        self.reqs: dict = {}                          # vLLM request id -> its call (call.Call)
        self.params: dict = {}                        # D: decode uid -> P's kv_transfer_params, until it is taken
        self.abort_at_first: set = set()              # D: cancelled decodes, aborted after their first token
        self.front = None                             # the frontend that submits to this engine
        self.preemptions = 0
        self.steps_log = StepLog(len(STEP_COLUMNS))
        self.st = Counter()
        self.bins: Counter = Counter()
        self.prev_done = float("-inf")
        # an empty batch's period: the adapter's, or the stack's measured one (KeyError: the stack has none)
        self.empty_step_ms = sm["empty_step_ms"] if self.v.empty_step_ms is None else self.v.empty_step_ms
        self.timed_wake = None                        # the pending wake of a sleeping engine (wake_at): (t, id)
        self.wakes = 0
        for name in self.v.parts:                     # the connector's worker side, in its parts' order
            part = STANDINS[name](self.card, sm, self.v)
            self.card.parts.append(part)
            if isinstance(part, NixlPull):
                self.card.nixl = part
        self.return_cache = None
        return_cache = sim.cfg.get("collaboration", {}).get("return_cache")
        if return_cache:
            from serving_sim.policies.return_cache import ReturnCache
            self.return_cache = self.v.sched._continuum.return_cache = ReturnCache(self, return_cache)
        if sim.cfg.get("request_signals"):
            from serving_sim.signals.request_signals import Emitter
            from serving_sim.signals.request_signals import attach

            def metadata(request):
                call = self.reqs[request.request_id]
                original = call.parent or call
                return dict(request_id=original.request_id,session_id=call.job,
                            reasoning_output_tokens=original.reasoning_output_tokens)

            attach(self.v.sched, Emitter(self.engine_id, role, lambda: sim.t,
                                         sim.on_request_signal, metadata=metadata))
        self.thread = self._thread()                  # the engine thread, started by the first wake
        self.awaiting_result = False
        from serving_sim.engine.decode_span import DecodeSpan
        self.decode_span = DecodeSpan(self)

    @property
    def t(self):
        return self.sim.t

    # -- arrivals and aborts ----------------------------------------------------------------------------------
    def submit(self, call, kind: str = "agg", kv_transfer_params: dict | None = None) -> None:
        """The front hands a call to this engine now (a decode with P's kv_transfer_params): it joins the input
        queue, read by the engine thread before a schedule (_take_inbox); a sleeping engine wakes."""
        call.kind = kind
        call.engine = self
        call.engine_arrival = self.t if call.engine_arrival < self.t else call.engine_arrival
        if self.return_cache is not None and kind == "agg":
            ready_at = self.return_cache.on_demand(call)
            if ready_at is not None:
                # Only the demand control pays the copy delay at the worker entrance.
                call.engine_arrival = max(call.engine_arrival, ready_at)
                self.sim.push(call.engine_arrival, 'call', self.wake)
        if kind == "decode":
            self.params[call.uid] = kv_transfer_params
        heapq.heappush(self.inbox, (call.engine_arrival, call.uid, call))
        if not self.engine_busy:
            self.wake()

    def _take_inbox(self) -> None:
        while self.inbox and self.inbox[0][0] <= self.t + 1e-12:
            _, _, r = heapq.heappop(self.inbox)
            if r.kind == "agg" and r.aborted:
                self._drop(r)                         # cancelled before it reached the engine
                continue
            params = self.params.pop(r.uid) if r.kind == "decode" else None
            rid = str(r.uid)
            self.reqs[rid] = r
            self.v.add(r, params)
            if params is not None:                    # D's heartbeats renew P's lease while D holds the request
                self.card.registry[params["remote_engine_id"]].nixl.renew(params["remote_request_id"])
            if r.kind == "decode" and r.aborted:      # cancelled before D had it: aborted after its first token
                self.abort_at_first.add(rid)
            self.stalled = False

    def abort(self, r) -> None:
        """The client's stream closed (read or pool timeout): Dynamo cancels the request on this engine (one still
        in the inbox is dropped when it is taken, a decode admitted then aborted after its first token: _take_inbox).
        The abort joins the input queue, which the engine thread reads before a schedule and after future.result()
        (_thread)."""
        r.aborted = True
        rid = str(r.uid)
        if rid in self.reqs and rid not in self.aborts:
            self.front.on_finish(self, r, None)
            self.aborts.append(rid)
            self.wake()

    def _read_releases(self) -> None:
        for job, completed, last_step in self.releases:
            self.v.release(job, completed, last_step)
        self.releases = []

    def collaboration_signal(self, event: dict, config: dict, *, on_applied=None) -> bool:
        if not any(hasattr(overlay, "collaboration_signal") for overlay in self.v.overlays):
            return False
        self.collaboration_signals.append((event, config, on_applied))
        self.stalled = False
        if not self.engine_busy:
            self.wake()
        return True

    def _read_collaboration_signals(self) -> None:
        pending, self.collaboration_signals = self.collaboration_signals, []
        for event, config, on_applied in pending:
            applied = self.v.collaboration_signal(event, config)
            if applied and on_applied is not None:
                on_applied(self, event)

    def _read_aborts(self) -> None:
        for rid in self.aborts:
            self._abort(rid)
        self.aborts = []

    def _abort(self, rid: str) -> None:
        self.st["client_aborts"] += 1
        self.v.abort(rid)
        del self.reqs[rid]
        self.stalled = False

    def _drop(self, r) -> None:
        """A cancelled aggregated call reaching this engine: never admitted; the router's booking is released. A
        prefill leg is not cancelled (routers.Frontend.cancel). A decode is not dropped: Dynamo 1.5.0 routes it to D even when the client has gone
        (prefill_router/mod.rs:548-558, "Do NOT abort decode routing when context is killed": the KV transfer would
        be orphaned), and D's handler defers the abort of a decode-only request until its first output
        (components/src/dynamo/vllm/handlers.py:176-188 _DeferredAbort, :3640-3660), so D reads P's blocks, P frees
        them, and the request is aborted after its first token."""
        r.aborted = True
        self.st["client_aborts"] += 1
        self.front.on_finish(self, r, None)

    # -- the engine loop ----------------------------------------------------------------------------------------
    def wake(self) -> None:
        if not self.engine_busy and not self.wake_pending:
            self.wake_pending = True
            self.sim.push(self.t, "engine_wake", (self, None))

    def on_wake(self) -> None:
        self.v.on_wake()
        self.wake_pending = False
        if not self.engine_busy:
            self.engine_busy = True
            self._resume()

    def _resume(self) -> None:
        """Run the engine thread from its wait to its next one. Its waits: ("until", t) resumes at max(t, now) by an
        event pushed now (future.result() on the oldest batch, the NIXL posts, the scheduler's CPU time); ("flush",
        jobs) inside the completion of the last of these copy jobs (copy_done); ("sleep", None) at a wake."""
        kind, arg = next(self.thread)
        if kind == "until":
            self.sim.push(max(arg, self.t), "call", self._resume)
        elif kind == "flush":
            self.flush_wait = arg
        else:
            self.engine_busy = False

    def _thread(self):
        """The engine thread: EngineCore.run_busy_loop (vllm/v1/engine/core.py:1375-1385) with
        step_with_batch_queue (core.py:624-738); its waits are yielded to _resume."""
        v = self.v
        while True:
            self._read_aborts()                       # _process_input_queue (core.py:1401-1430): aborts,
            self._read_releases()                     # program releases (utility calls) and
            self._read_collaboration_signals()         # CPU-to-GPU policy updates, then
            self._take_inbox()                        # new requests
            can = v.has_requests() and len(self.gpu) < self.qsize                     # core.py:647-651
            if can and self.stalled and not any(b.ntok for b in self.gpu):
                can = False                           # only empty batches would follow: sleep (docstring)
            if can:
                c0 = _time.thread_time()
                out = v.schedule()                    # core.py:652
                yield from self._execute_model(out, _time.thread_time() - c0)             # core.py:654-656
                if self.gpu and len(self.gpu) < self.qsize and (self.gpu[-1].ntok > 0 or v.has_requests()):
                    continue                          # core.py:679-686
            if not self.gpu:
                w = v.wake_at()                       # a spinning engine's next action (the adapter's), if any
                if w is not None and (self.timed_wake is None or w < self.timed_wake[0]):
                    self.wakes += 1                   # the earliest deadline always has a wake; a later one
                    self.timed_wake = (w, self.wakes)  # still pending is superseded (_timed_wake)
                    self.sim.push(w, "call", lambda n=self.wakes: self._timed_wake(n))
                yield "sleep", None                   # woken by an arrival, abort or completion
                continue
            self.awaiting_result = True
            yield "until", self.gpu[0].t_end          # future.result() on the oldest batch (core.py:695-700)
            self.awaiting_result = False
            b = self.gpu[0]                           # the worker's calls after the forward (wait_for_save)
            extra = sum(part.forward_end(meta, self.t, b.noise) for part, meta in b.parts if meta is not None)
            if extra:
                b.t_end = self.gpu_free = self.t + extra
                self.steps_log.set(b.log, 1, b.t_end)
                yield "until", b.t_end
            if v.aborts_at_result:
                self._read_aborts()                   # _process_aborts_queue (core.py:709)
            self._update(self.gpu.popleft())          # update_from_output (core.py:710)
            if self.cpu_factor is not None:           # its CPU time holds the engine thread too
                yield "until", self.cpu_free

    # -- the launch ---------------------------------------------------------------------------------------------
    def _execute_model(self, out, cpu_s: float):
        """execute_model at the batch's launch, in the engine thread (one GPU: UniProcExecutor,
        uniproc_executor.py:107-111): the connector parts' pre_forward (the offloading worker's stores and flush
        wait), their start_load_kv in order (NIXL's posts block the thread; multi_connector.py:299-301), then the GPU
        work and the poll (module docstring)."""
        t_sched = self.t
        at_sched = self._at_schedule(out, t_sched)
        if self.cpu_factor is not None:               # the CPU of this schedule (+ the update before it)
            self.cpu_free = max(t_sched, self.cpu_free) + cpu_s * self.cpu_factor
            yield "until", self.cpu_free
        parts = list(zip(self.card.parts, self.v.metas(out)))
        t = self.t
        wait: set = set()
        for part, meta in parts:
            if meta is not None:
                wait |= part.handle_preemptions(meta, t)
        if wait:
            yield "flush", wait
        for part, meta in parts:
            if meta is None:
                continue
            t = self.t
            end = part.start_load_kv(meta, t)
            if end != t:
                if self.cpu_factor is not None:
                    self.cpu_free = max(self.cpu_free, end)
                yield "until", end
        self._forward(out, parts, cpu_s, t_sched, at_sched, self.t)

    def _at_schedule(self, out, t_sched: float):
        """Bookkeeping of the scheduler's state at the schedule: (the request ids that sample at the end of this
        batch, the step log's running, waiting, wait_remote, kv_usage, preempted, resumed)."""
        v = self.v
        sample = v.sample(out)
        preempted = v.preempted(out)
        self.preemptions += len(preempted)
        for rid in preempted:
            r = self.reqs.get(rid)
            if r is not None:
                r.n_preempt += 1
                r.preempt_t = t_sched
        resumed = 0
        for rid in v.composition(out)[0]:
            r = self.reqs[rid]
            if r.first_sched is None:
                r.first_sched = t_sched
                # the admission's prefill stats (usage cached_tokens): the local hit and the cached tokens
                r.local_hit, r.num_cached = v.prefill_stats(rid)
                if self.role == 'A' and self.e.get('cache_layout') == 'hybrid' and self.e.get('cpu_tier_bytes'):
                    # Aggregated cards have no NIXL reads: external cached tokens
                    # are exactly the native CPU-tier hit, once at first admission.
                    r.tier_tokens = r.num_cached - r.local_hit
                if self.sim.census is not None:       # the KV census's prefill decomposition (kvcensus.py)
                    self.sim.census.on_schedule(self, r, rid)
            if r.preempt_t is not None:
                r.preempt_wait += t_sched - r.preempt_t
                r.preempt_t = None
                resumed += 1
        return sample, [*v.counts(), len(preempted), resumed]

    def _forward(self, out, parts: list, cpu_s: float, t_sched: float, at_sched, t: float) -> Batch:
        """The rest of execute_model at `t` (the launch, or the end of its flush wait or of its NIXL posts): the
        poll of completions (post_forward) and the GPU time."""
        report, reported = self.v.connector_output(self.card, out, parts)
        # the GPU time
        n_dec = dctx = npf = pt = dmax = 0
        attn = attn_self = 0.0
        ctxs = []
        nst, pairs, ntok = self.v.composition(out)
        spec = out.scheduled_spec_decode_tokens
        for rid, computed in pairs:
            n = nst[rid]
            if n == 1 + len(spec.get(rid, ())):     # a decode schedules one token plus its MTP drafts
                n_dec += 1
                dctx += computed + 1
                dmax = max(dmax, computed + 1)
                ctxs.append(computed + 1)
            else:
                npf += 1
                pt += n
                attn += n * (computed + n / 2.0)
                attn_self += n * n / 2.0
        idle = not self.gpu and self.gpu_free <= t
        f = 1.0                                       # the batch's noise factor
        if ntok:
            if self.sm["form"] == "hybrid_op":
                from serving_sim.engine.hybrid_stepmodel import scheduled_step_ms
                ms = scheduled_step_ms(self.sm, self.v.sched, out, pairs, decode_time=self.decode_time)
            else:
                ms = stepmodel.step_ms(self.sm, n_dec, dctx, pt, attn, npf, dmax, attn_self,
                                       ctxs if (not npf and self.sm.get("kv_combine") == "fluid") else None,
                                       context_max=max((computed+nst[rid] for rid,computed in pairs), default=0))
            if self.noise is not None:
                f = stepmodel.noise_factor(self.noise, self.sm, npf)
                ms *= f
            if idle and "idle_start_ms" in self.sm:     # a term of the step model; one fitted without it has none
                ms += self.sm["idle_start_ms"] + self.sm["idle_start_per_request_ms"] * len(nst)
            self.stalled = False
        else:
            self.stalled = True
            if not self.empty_step_ms:
                outputs, _ = self.v.update(out, [], report)
                assert not outputs
                return None
            ms = self.empty_step_ms
        sample, counts = at_sched
        t0 = max(t, self.gpu_free)
        b = Batch(out, sample, t_sched, t0, t0 + ms / 1000.0, ntok, report, reported, parts=parts, noise=f)
        for part, meta in parts:
            if meta is not None:
                part.after_forward(meta, b.t_end)
        self.gpu_free = b.t_end
        self.gpu.append(b)
        # STEP_COLUMNS; update_cpu_s is set at the update
        b.log = self.steps_log.append([t_sched, b.t_end, n_dec, npf, pt, *counts, ntok, cpu_s, b.t_start, dctx, attn])
        self.st["steps"] += 1
        self.st["prefill_tokens"] += pt
        self.st["decode_seq_steps"] += n_dec
        self.st["mixed_steps"] += 1 if (npf and n_dec) else 0
        return b

    # -- completions ----------------------------------------------------------------------------------------------
    def _timed_wake(self, n: int) -> None:
        if self.timed_wake is None or self.timed_wake[1] != n:
            return                                    # superseded by an earlier deadline, or already taken
        self.timed_wake = None
        self.completed()

    def completed(self) -> None:
        """A connector stand-in finished a transfer: the engine may have work again."""
        self.stalled = False
        if not self.engine_busy:
            self.wake()

    def copy_done(self, jid: int) -> None:
        """An offloading copy job is done; the engine thread's flush wait ends with the last one (worker.wait)."""
        if jid in self.flush_wait:
            self.flush_wait.discard(jid)
            if not self.flush_wait:
                self._resume()

    def _update(self, b: Batch) -> None:
        """The oldest batch's GPU work is done: the fake worker's output, then update_from_output."""
        outputs, cpu_u = self.v.update(b.out, b.sample, b.report)
        self.steps_log.set(b.log, STEP_COLUMNS.index('update_cpu_s'), cpu_u)
        if self.cpu_factor is not None:
            self.cpu_free = max(self.t, self.cpu_free) + cpu_u * self.cpu_factor
        if b.ntok or b.reported:
            self.stalled = False
        if b.ntok:
            self.st["busy_s"] += b.t_end - max(self.prev_done, b.t_sched)
        self.prev_done = b.t_end
        t = self.t
        for rid, new, finish_reason, params in outputs:
            r = self.reqs.get(rid)
            if r is None:
                continue
            if new:
                previous_out = r.n_out
                r.n_out += len(new)
                r.last_out = t
                if r.kind != 'prefill' and hasattr(self.sim, 'on_output_token'):
                    self.sim.on_output_token(r, len(new))
                if r.first_token is None:
                    r.first_token = t
                    self.front.on_first_token(self, r)
                if (r.kind != "prefill" and r.reasoning_output_tokens is not None
                        and previous_out <= r.reasoning_output_tokens < r.n_out and not r.aborted):
                    self.sim.on_first_visible(r)
                if r.kind != "prefill":
                    self.bins[int(t // 10)] += len(new)
            if finish_reason is not None:
                if rid in self.abort_at_first:            # aborted: its client had gone, it does not complete
                    self.abort_at_first.discard(rid)
                    self.st["client_aborts"] += 1
                    del self.reqs[rid]
                    self.front.on_finish(self, r, None)
                else:
                    self._finish(r, params if r.kind == "prefill" else None)
            elif new and rid in self.abort_at_first:     # the deferred abort (_drop's docstring)
                self.abort_at_first.discard(rid)
                self.abort(r)

    def _finish(self, r, params) -> None:
        r.finish = self.t
        del self.reqs[str(r.uid)]
        if params is not None and self.v.delays_free(params):
            self.card.nixl.lease(str(r.uid))          # P holds the blocks for a D (connectors.NixlPull)
        self.front.on_finish(self, r, params)

    # -- client contract ------------------------------------------------------------------------------------------
    def release_program(self, job: str, completed: bool, last_step: int) -> None:
        """release program."""
        if self.v.takes_releases:
            self.releases.append((job, completed, last_step))
            self.stalled = False
            if not self.engine_busy:
                self.wake()

    def metrics(self) -> dict:
        """What a router reads from the engine's /metrics and registration (routers/__init__.py)."""
        return dict(block_size=self.router_block, num_gpu_blocks=self.e["hbm_blocks"],
                    max_num_batched_tokens=self.e["max_num_batched_tokens"], **self.v.metrics())

    def stats(self, makespan: float) -> dict:
        return dict(idx=self.idx, role=self.role, preemptions=self.preemptions, **self.st, **self.v.stats())
