"""Pinned Dynamo d66ae1a KV routing: native selection, conditional bypass and session affinity.

Worker KV events and token progress are delivered to the native router on the virtual clock.
The shim implements the selector in Dynamo lib/kv-router and its builtin policy plugin.

``router_policy=thunderagent`` runs the pinned Dynamo native ThunderAgent
request classifier and worker selector.  It is deliberately a separate arm:
the same arrivals, engine model and cache observations are retained, while the
classifier may pause/resume whole programs and hold their requests.

"""
from __future__ import annotations
import importlib.machinery
import importlib.util
import json
from collections import Counter
from pathlib import Path
import numpy as np
from serving_sim.workload.call import KEY_LO
from serving_sim.workload.call import OUT_BASE
from serving_sim.workload.call import TAIL_BASE
from serving_sim.routers.disagg import on_leg_finish
from serving_sim.routers.disagg import start_prefill
from serving_sim.core.tables import from_rows
from serving_sim.routers import Frontend
_LIBS = {'session': ('dynamo_shim_d66', Path(__file__).parent / 'dynamo_shim_d66' / 'target' / 'release' / 'libdynamo_shim_d66.so')}
_TA_POLICY = Path(__file__).resolve().parent / 'dynamo_thunderagent.yaml'
_TA_AFFINITY_S = 1800
SWITCHES = {
    'router_scores': 'Record native KV selector scores',
    'session_affinity_ttl_s': 'Native soft affinity duration in whole seconds',
    'router_policy': "'kv' (default) or 'thunderagent' (the pinned Dynamo native plugin)",
}

def _shim(stack: str='session'):
    if stack != 'session':
        raise ValueError('only the pinned Dynamo router is available')
    name, lib = _LIBS[stack]
    loader = importlib.machinery.ExtensionFileLoader(name, str(lib))
    spec = importlib.util.spec_from_file_location(name, str(lib), loader=loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod

def router_ids(tokens, B: int) -> np.ndarray:
    """The engines' synthesized token ids (call.prompt_tokens, outputs OUT_BASE + uid) as u32 ids, which
    Dynamo's wire format and block hash take (zmq_wire/types.rs token_ids: Vec<u32>). Per B-token block,
    injectively: a key block [lo, hi, 0, ...] becomes [lo, hi mod 2^31, hi div 2^31, 0, ...]; a block of tail or
    output tokens maps each TAIL_BASE + uid to 2^31 + 2 uid and OUT_BASE + uid to 2^31 + 2 uid + 1. So two blocks
    are equal after the map exactly when they were before, which is all Dynamo's hashes read."""
    b = np.asarray(tokens, dtype=np.uint64).reshape(-1, B).copy()
    key = b[:, 0] < KEY_LO
    hi = b[key, 1]
    assert not b[key, 2:].any()
    b[key, 1] = hi & np.uint64(KEY_LO - 1)
    b[key, 2] = hi >> np.uint64(31)
    v = b[~key]
    assert (v >= TAIL_BASE).all()
    out = v >= OUT_BASE
    b[~key] = np.where(out, KEY_LO + 2 * (v - np.uint64(OUT_BASE)) + 1, KEY_LO + 2 * (v - np.uint64(TAIL_BASE)))
    assert (b < 1 << 32).all()
    return b.astype(np.uint32)

def router_prompt(r, B: int) -> bytes:
    """router_ids of the call's prompt (call.prompt_tokens(r.keys(B), r.P, B, r.uid)), as little-endian u32."""
    nk = r.P // B
    pk = r.keys(B)
    assert len(pk) >= nk
    k = np.asarray(pk[:nk], dtype=np.uint64)
    b = np.zeros((nk, B), dtype=np.uint64)
    b[:, 0] = k & np.uint64(KEY_LO - 1)
    hi = k >> np.uint64(31)
    b[:, 1] = hi & np.uint64(KEY_LO - 1)
    b[:, 2] = hi >> np.uint64(31)
    tail = np.full(r.P - nk * B, KEY_LO + 2 * r.uid, dtype=np.uint64)
    return np.concatenate([b.ravel(), tail]).astype('<u4').tobytes()

class _Wire:
    """A card's raw KV event batches to the router's worker-side publisher, as vLLM's ZmqEventPublisher encodes
    them (token ids through router_ids)."""

    def __init__(self, router, worker: int, B: int):
        import msgspec
        from vllm.distributed.kv_events import BlockStored
        self.router, self.worker, self.B = (router, worker, B)
        self.enc, self.replace, self.stored = (msgspec.msgpack.Encoder(), msgspec.structs.replace, BlockStored)

    def publish(self, batch) -> None:
        evs = [self.replace(ev, token_ids=router_ids(ev.token_ids, self.B).ravel().tolist()) if type(ev) is self.stored and ev.token_ids else ev for ev in batch.events]
        self.router.publish(self.worker, self.enc.encode(self.replace(batch, events=evs)))

class DynamoRouter(Frontend):

    def __init__(self, sim, engines: list, Bk: int, rng, cfg: dict):
        super().__init__(sim, engines)
        self.session = True
        shim = _shim()
        self.B = Bk                                # token-key unit of the synthesized prompts (router_ids)
        blocks = {e.router_block for e in engines}
        if len(blocks) != 1:
            raise ValueError(f'one router block size per cluster, got {sorted(blocks)}')
        self.R = blocks.pop()                      # the block Dynamo indexes and the policies count in
        self.arm = cfg['pd_arm']
        if self.arm not in ('agg', 'load', 'prefix', 'local'):
            raise ValueError(f"pd_arm {self.arm!r}: Dynamo's arms are agg, load, prefix and local")
        self.pool = {r: [e for e in engines if e.role == r] for r in ('A', 'P', 'D')}
        cd = self.arm in ('prefix', 'local')
        seed = rng.getrandbits(63)
        policy = cfg.get('router_policy', 'kv')
        if policy not in ('kv', 'thunderagent'):
            raise ValueError("router_policy must be 'kv' or 'thunderagent'")
        self.ta = policy == 'thunderagent'
        if self.ta:
            if self.arm != 'agg' or cfg.get('router_scores'):
                raise ValueError('ThunderAgent requires aggregated cards and excludes router_scores')
            if cfg.get('session_affinity_ttl_s') != _TA_AFFINITY_S:
                raise ValueError(f'ThunderAgent requires soft session affinity of {_TA_AFFINITY_S} s')
        if cfg.get('cd_ratio', 0.7) != 0.7:
            raise ValueError('cd_ratio: the pinned native shim implements only 0.7')
        self.scores = bool(cfg.get('router_scores'))
        self.score_log: list = []

        def router(role, engines, k):
            metrics = [e.metrics() for e in engines]
            workers = [(e.idx, x['num_gpu_blocks'], x['max_num_batched_tokens']) for e, x in zip(engines, metrics)]
            ttl = cfg.get('session_affinity_ttl_s')
            affinity = (int(ttl), 'soft') if ttl else None
            return shim.Router(role, workers, self.R, seed + k, cd, int(cfg['cd_threshold']),
                               str(_TA_POLICY) if self.ta else None, affinity,
                               self.scores)
        if self.pool['A']:
            self.agg = router('aggregated', self.pool['A'], 0)
            self.routers = [(self.agg, self.pool['A'])]
        else:
            self.prefill = router('prefill', self.pool['P'], 1)
            self.decode = router('decode', self.pool['D'], 2)
            self.routers = [(self.prefill, self.pool['P']), (self.decode, self.pool['D'])]
        for rt, engines in self.routers:
            for e in engines:
                e.kv_subscribers.append(_Wire(rt, e.idx, Bk).publish)
        self.engine = {e.idx: e for e in self.engines}
        self.book: dict = {}
        self.released: set = set()
        self.scan_s = shim.Router.lease_scan_s()
        self.next_scan = self.scan_s
        self.delivered: dict = {}
        self.program_worker: dict[str, int] = {}
        self.config_repr = [rt.config_repr() for rt, _ in self.routers]
        sim.push(self.scan_s, 'call', self._lease_scan)
        if self.ta and not self.agg.classifies():
            raise RuntimeError('the ThunderAgent policy installed no request classifier')
        self.held: dict[int, object] = {}
        self.tick_ms: int | None = None

    def _tokens(self, r) -> bytes:
        return router_prompt(r, self.B)

    def _now(self) -> float:
        """The sim time for a router call; a call that will move the routers' clocks onto a lease scan first
        delivers the touches due before it (always)."""
        t = self.sim.t
        self._deliver()
        return t

    def _deliver(self) -> None:
        """Touch every booking that emitted tokens since its last delivery (Router.touch says why late is exact);
        the session stack's router takes the token counts (Router.tokens)."""
        touched: dict = {}
        for uid, (rt, rid, r) in self.book.items():
            if r.n_out and self.delivered.get(uid, 0) != r.n_out:
                n = r.n_out - self.delivered.get(uid, 0)
                self.delivered[uid] = r.n_out
                touched.setdefault(id(rt), (rt, []))[1].append((rid, n))
        for rt, rids in touched.values():
            rt.tokens(rids)

    def _session(self, r):
        """The call's session headers (X-Dynamo-Session-ID, X-Dynamo-Session-Final), session stack only."""
        return (r.job, r.final)

    def _route(self, rt, r, rid: str, phase: str, decode_override: bool=False,
               pinned: int | None=None, bypass_classifier: bool=False):
        # A prefill lifecycle uses the same aggregated router selection and
        # booking but does not enter ThunderAgent's request classifier.
        wire_phase = 'prefill' if bypass_classifier and phase == 'aggregated' else phase
        res = rt.route(self._now(), rid, self._tokens(r), wire_phase,
                       decode_override, pinned, self._session(r))
        if self.ta and self.tick_ms is None:
            origin = rt.classifier_origin()
            if origin is None:
                raise RuntimeError('ThunderAgent classifier did not start')
            interval_ms = round(rt.classifier_interval_s() * 1000)
            self.tick_ms = round(origin * 1000) + interval_ms
            self.sim.push(self.tick_ms / 1000, 'timer', self._tick)
        if res is None:
            if not self.ta:
                raise RuntimeError('native KV selector unexpectedly held a request')
            return None
        if self.scores:
            role = 'decode' if decode_override else 'prefill' if rid.startswith('p') else 'bypass' if pinned is not None else 'agg'
            self._take_scores(rt, r, role, res[0])
        return res

    def _take_scores(self, rt, r, role: str, chosen: int) -> None:
        """The scorer rows of rt's last decision (router_scores)."""
        self.score_log += [(self.sim.t, r.uid, r.job, role, chosen, *row) for row in rt.take_scores()]

    def _lease_scan(self) -> None:
        """The lease scans due now: deliver the interval's touches, then let the routers' reapers run them."""
        t = self.sim.t
        self._deliver()
        for rt, _ in self.routers:
            rt.advance(t)
        self.next_scan = t + self.scan_s
        if self.sim.events:
            self.sim.push(self.next_scan, 'call', self._lease_scan)

    def _tick(self) -> None:
        """Advance ThunderAgent's native reconciliation loop on virtual time."""
        self._deliver()
        self.agg.advance(self.sim.t)
        self._release_held()
        self.tick_ms += round(self.agg.classifier_interval_s() * 1000)
        self.sim.push(self.tick_ms / 1000, 'timer', self._tick)

    def _release_held(self) -> None:
        """Dispatch requests released by the native classifier in its order."""
        for rid, worker, _, _ in self.agg.take_released():
            call = self.held.pop(int(rid))
            call.router_hold = self.sim.t - call.engine_arrival
            call.engine_arrival = self.sim.t
            self.book[call.uid] = (self.agg, rid, call)
            self._collaboration_routed(call, worker)
            self.engine[worker].submit(call, 'agg')

    def _collaboration_plan(self, rt, call) -> tuple[int | None, int | None]:
        policy = getattr(self.sim, 'collaboration', None)
        if policy is None:
            return None, None
        causal_returned = policy.causal_return(call.job, self.sim.t) if policy.sjf else False
        planned = None if policy.sjf else policy.planned_worker(call.job, self.sim.t)
        counterfactual = None
        if planned is not None and self.scores and not self.ta:
            counterfactual, _ = rt.placement_preview(
                self._now(), str(call.uid), self._tokens(call), self._session(call))
        call.collaboration_planned = planned
        call.collaboration_counterfactual = counterfactual
        call.collaboration_returned = causal_returned
        return planned, counterfactual

    def _collaboration_routed(self, call, worker: int) -> None:
        self.program_worker[call.job] = worker
        policy = getattr(self.sim, 'collaboration', None)
        if policy is not None:
            policy.routed(program=call.job,
                          planned=getattr(call, 'collaboration_planned', None),
                          chosen=worker,
                          counterfactual=getattr(call, 'collaboration_counterfactual', None),
                          causal_returned=getattr(call, 'collaboration_returned', False))

    def _admit(self, rt, r, pool, decode_override: bool=False,
               pinned: int | None=None, bypass_classifier: bool=False):
        """Admit r on rt: (its engine, cached tokens), the selected engine and cached token count."""
        phase = 'aggregated' if pool is self.pool['A'] else 'decode'
        res = self._route(rt, r, str(r.uid), phase, decode_override, pinned,
                          bypass_classifier)
        if res is None:
            self.held[r.uid] = r
            return (None, None)
        w, cached, _ = res
        e = self.engine[w]
        self.book[r.uid] = (rt, str(r.uid), r)
        return (e, cached)

    def submit(self, call) -> None:
        self.sim.push(call.engine_arrival, 'call', lambda r=call: self.route(r))

    def _over_budget(self, r) -> bool:
        """d66ae1a's frontend check, before any routing: the preprocessor's validate_requested_token_budget
        (lib/llm/src/preprocessor.rs:1877-1925, called at :3074, :3095) against the TokenBudget the vLLM worker
        publishes (components/src/dynamo/vllm/capacity.py:15-26, main.py:877-880): combined_limit = max_model_len,
        reject_prompt_overflow and reject_total_overflow both on. A prompt of combined_limit tokens or more, or a
        prompt plus max_tokens (the replay's max_tokens: the step's recorded output length, shadow.py:269) above it,
        is answered with an InvalidArgument error and reaches no worker. It is checked when the call would be routed
        (its engine arrival: the frontend's share of that delay is not measured apart). vLLM's own checks
        (v1/engine/input_processor.py:508-553, renderers/params.py:487-507) are no stricter, so nothing they
        reject gets past this one."""
        limit = self.engines[0].e['max_model_len']
        return r.P >= limit or r.P + r.O > limit

    def route(self, r) -> None:
        if self._over_budget(r):
            self.sim.on_rejected(r)
            return
        t = self._now()
        if self.pool['A']:
            planned, _ = self._collaboration_plan(self.agg, r)
            e = self._admit(self.agg, r, self.pool['A'], pinned=planned)[0]
            policy = getattr(self.sim, 'collaboration', None)
            rescue = bool(
                e is None and self.ta and policy is not None
                and policy.thunderagent_rescue(r, self.sim.t)
            )
            if rescue:
                self.agg.finish(self._now(), str(r.uid), None)
                self.held.pop(r.uid, None)
                e = self._admit(self.agg, r, self.pool['A'], pinned=planned,
                                bypass_classifier=True)[0]
                if e is None:
                    raise RuntimeError('ThunderAgent rescue remained classified')
            if e is not None:
                self._collaboration_routed(r, e.idx)
                e.submit(r, 'agg')
            return
        if self.arm in ('prefix', 'local'):
            w, _, bypass = self.decode.conditional_bypass(t, str(r.uid), self._tokens(r), self._session(r))
            if self.scores:
                self._take_scores(self.decode, r, 'preview', w)
            if bypass:
                r.bypass = True
                e, _ = self._admit(self.decode, r, self.pool['D'], pinned=w)
                if e is None:
                    return
                e.submit(r, 'agg')
                return
        w, _, _ = self._route(self.prefill, r, f'p{r.uid}', 'prefill')
        p = self.engine[w]
        start_prefill(self, p, r)
        q = r.p_req
        self.book[q.uid] = (self.prefill, f'p{r.uid}', q)

    def decode_engine(self, r, q, kv_transfer_params):
        d, _ = self._admit(self.decode, r, self.pool['D'], decode_override=True)
        return (d, kv_transfer_params)

    def release_booking(self, engine, call) -> None:
        """The client had gone when its decode was routed: the booking ends right after dispatch (Dynamo 1.5.0
        prefill_router/mod.rs:548-558 routes the decode so the KV transfer is not orphaned; its response stream ends
        at once on the stopped context, which finishes the booking)."""
        self._end(engine, call)
        self.released.add(call.uid)

    def on_release(self, program: str) -> None:
        self.program_worker.pop(program, None)


    def layout_results(self) -> tuple[dict, dict]:
        if self.ta:
            transitions, waits, lines = self.agg.ta_records()
            kinds = Counter(kind for _, kind, _ in transitions)
            forced = sum(dict(fields).get('forced_resumes', 0)
                         for _, message, fields in lines if 'forced program resumes' in message)
            frames = dict(
                ta_transitions=from_rows(transitions, ['t_s', 'kind', 'session']),
                ta_waits=from_rows([(int(rid), start, end) for rid, start, end in waits],
                                   ['uid', 'since_s', 'until_s']),
                ta_log=from_rows([(t, message, json.dumps(dict(fields)))
                                  for t, message, fields in lines],
                                 ['t_s', 'message', 'fields']),
            )
            return frames, dict(ta=dict(
                pauses=kinds['pause'], resumes=kinds['resume'], forced_resumes=forced,
                held_calls=len(waits), held_at_end=len(self.held),
                config=self.config_repr,
            ))
        if not self.scores:
            return ({}, {})
        cols = ['t_s', 'uid', 'session', 'role', 'chosen', 'worker', 'cost', 'device_overlap_blocks', 'host_overlap_blocks', 'credit_blocks', 'active_prefill_tokens', 'decode_cost_blocks']
        return (dict(router_scores=from_rows(self.score_log, cols)), {})

    def _end(self, engine, call) -> None:
        rt, rid, _ = self.book.pop(call.uid)
        rt.finish(self._now(), rid, None if call.aborted else call.P + call.n_out)
        self.delivered.pop(call.uid, None)
        if self.ta:
            self._release_held()

    def holds_calls(self) -> bool:
        return bool(self.held)

    def cancel(self, call) -> None:
        if self.ta and call.uid in self.held:
            call.router_hold = self.sim.t - call.engine_arrival
            del self.held[call.uid]
            self.agg.finish(self._now(), str(call.uid))
            self._release_held()
            return
        super().cancel(call)

    def on_first_token(self, engine, call) -> None:
        if call.uid in self.released:
            return
        rt, rid, _ = self.book[call.uid]
        rt.first_token(self._now(), rid)

    def on_finish(self, engine, call, kv_transfer_params) -> None:
        if call.uid in self.released:
            self.released.discard(call.uid)
        else:
            self._end(engine, call)
        if call.aborted:
            return
        if call.parent is not None:
            on_leg_finish(self, call, kv_transfer_params)
        else:
            super().on_finish(engine, call, kv_transfer_params)
