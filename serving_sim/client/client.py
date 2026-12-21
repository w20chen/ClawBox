"""Offline replay client and shared event dispatcher. Session slots use FIFO admission, trace tool gaps, and seeded exponential background replacements."""
from __future__ import annotations

import ctypes
import gc
import random
import sys
import time
import zlib
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from serving_sim.native import lib
from serving_sim.engine import cluster
from serving_sim.engine import kvcensus
from serving_sim.workload.call import Call
from serving_sim.core.tables import from_records
from serving_sim.core.tables import from_rows
from serving_sim.workload.workload import TaskSpec
from serving_sim.workload.workload import Workload
from serving_sim.workload.workload import PromptState
from serving_sim.workload.workload import prefix_keys

PROGRESS_EVERY_S = 900.                       # virtual seconds between progress lines on stderr
FINAL_PROMPT_TOKENS = 8


@dataclass
class Session:
    rid: str
    task: TaskSpec
    measured: bool
    arrival: float
    cycle: int = 0
    salt: int | None = None
    admitted: float | None = None
    terminal: float | None = None
    step: int = 0
    calls: list = field(default_factory=list)
    failed: bool = False
    prompt_state: PromptState | None = None


class Sim:
    """One run: `Sim(cfg, params, workload).run()`, then `results()`."""

    def __init__(self, cfg: dict, params: dict, workload: Workload):
        if params["step_model"] != cfg["step_form"]:
            raise ValueError(f"step_form {cfg['step_form']} with params of step model {params['step_model']}")
        self.cfg = cfg
        self.p = params
        self.wl = workload
        self.has_reasoning = any(st.reasoning_output_tokens is not None for task in workload.tasks for st in task.steps)
        self.events = lib.EventHeap()
        self._decode_horizon: float | None = None
        self._decode_pool_tick = None
        self.timers = 0                             # pending "timer" events: a front's periodic work only
        self.t = 0.0
        self.uid = 0
        self.calls_log: list = []
        self.policy_abort_noops = 0
        self.policy = None
        path = cfg.get('agent_policy')
        if path and path != 'serving_sim.client.agent_policy:DefaultPolicy':
            from serving_sim.client.agent_policy import Controller
            cfg['request_signals'] = True
            self.policy = Controller(self, path, cfg.get('agent_policy_kwargs', {}))
        if cfg.get("request_signals"):
            self.request_signal_log: list[dict] = []
        self.sessions: list[Session] = []
        self.done_measured = 0
        self.drained = False
        self.slot_free = cfg["concurrency"]
        self.slot_waiters: list[Session] = []
        self.rngs = {i: random.Random(cfg.get("seed", 42) + i * 1_000_003) for i in range(len(self.wl.tasks))}
        self.phase_left = Counter(t.phase for t in self.wl.tasks)   # phase -> its sessions not yet ended
        if sorted(self.phase_left) != list(range(len(self.phase_left))):
            raise ValueError(f"phases must be 0..K, each with a session: {sorted(self.phase_left)}")
        if cfg["replacements"] and any(t.marker_tokens <= 0 for t in self.wl.tasks):
            raise ValueError("replacements need every task's replacement-marker length (a from_sessions workload "
                             "has none)")
        # the KV census (kvcensus.py): on by default on a layout of real vLLM cards, kv_census_s 0 turns it off
        census_cls = (kvcensus.HybridCensus if any(e.get("cache_layout") == "hybrid" for e in cfg.get("layout") or [])
                      else kvcensus.Census)
        self.census = census_cls(self) if kvcensus.period(cfg) else None
        self.engines, self.front = cluster.build(self, cfg, params)
        if hasattr(self, 'kv_pool'):
            # The master-only eviction timer reads no card/request state. It
            # still executes on its original heap event while spans are active.
            self._decode_pool_tick = self.kv_pool._tick
        self.decode_spans = [e.decode_span for e in self.engines if e.decode_span.mode != 'off']
        from serving_sim.engine.kv_pool.history import check
        check(self, any(st.history_tokens for t in self.wl.tasks for st in t.steps))
        # Configuring the engines loaded vLLM's cached tokenizer and processor (to decide multimodal support with
        # image/video limits zero); the simulator never uses them again (prompts are token ids). Online and offline.
        from vllm.tokenizers.registry import cached_get_tokenizer
        from vllm.transformers_utils.processor import cached_get_processor
        cached_get_tokenizer.cache_clear()
        cached_get_processor.cache_clear()
        gc.collect()
        ctypes.CDLL('libc.so.6').malloc_trim(0)
        self.step_spill = None                     # offline runs set a StepSpill (runner.run_config)
        # cfg["client_timeout"]: the replay client's per-read stream timeout, cfg["client_timeout_s"] per run
        self.timeout_s = float(cfg["client_timeout_s"]) if cfg.get("client_timeout") else None
        self.stop_s = cfg.get("stop_s")
        self.stopped = False
        self.rejected = 0                           # calls the frontend refused (on_rejected)
        self.frontend_rejects = cfg.get("dynamo_stack") == "session"
        self.session_final = cfg.get("scheduling_policy") == "thunderagent"
        self.final_calls: list[Call] = []

    # -- event plumbing ---------------------------------------------------------------------------------
    def on_request_signal(self, event: dict) -> None:
        """Demo client consumer: log the shared record; no admission/routing/scheduling policy reads it."""
        self.request_signal_log.append(event)
        if self.policy is not None:
            self.policy.policy.on_signal(dict(event), self.policy.ctx)

    def push(self, t: float, kind: str, obj=None) -> None:
        lib.push(self, t, kind, obj)

    def _observes_decode(self, kind: str, obj) -> bool:
        """Whether an event may read card or request state that decode spans defer: all events except an
        engine's own resume, the pool's master-only eviction tick and token deliveries (they read no engine)."""
        return lib.observes_decode(self, kind, obj)

    def decode_horizon(self) -> float:
        """Next decode observer, cached across pushes of events that observe no decode state."""
        return lib.decode_horizon(self)

    # -- client ----------------------------------------------------------------------------------------
    def offer(self, s: Session) -> None:
        if self.drained:
            return
        if self.slot_free > 0 and not self.slot_waiters:
            self.slot_free -= 1
            self.start_session(s)
        else:
            self.slot_waiters.append(s)

    def release_slot(self) -> None:
        if self.slot_waiters:
            s = self.slot_waiters.pop(0)
            if self.drained:
                self.release_slot()
                return
            self.start_session(s)
        else:
            self.slot_free += 1

    def start_session(self, s: Session) -> None:
        s.admitted = self.t
        delay = self.cfg.get("session_start_s", 0.0)
        if delay > 0:
            self.push(self.t + delay, "session_start", s)
        else:
            self.send_call(s)

    def frontend_s(self, P: int) -> float:
        return self.p["frontend_s"] + self.p["frontend_s_per_ktok"] * P / 1000.0 + self.cfg.get("client_pre_s", 0.0)

    def send_call(self, s: Session) -> None:
        if self.policy is not None:
            self.policy.ready(s)
            return
        self._send_call_now(s, s.step)

    def _send_call_now(self, s: Session, step: int) -> Call:
        task = s.task
        st = task.steps[step]
        if s.prompt_state is None:
            s.prompt_state = PromptState()
        pkeys, whole, P = self.wl.prompt(task, step, s.salt, s.prompt_state)
        self.uid += 1
        chars = None
        req = Call(self.uid, s.rid, s, step, pkeys, whole, P, st.output_tokens, st.func, self.t,
                   self.t + self.frontend_s(P), chars, reasoning_output_tokens=st.reasoning_output_tokens)
        req.history_tokens = st.history_tokens
        if any(any((name.startswith('continuum') or name == 'cpu-kv') for name in card.get('overlays', ()))
               for card in self.cfg['layout']):
            # The current response's tool identity is attached at admission for transport, but Continuum consumes it
            # only from its finish hook. It therefore cannot affect this turn before the response is complete.
            tools = [st.func] if isinstance(st.func, str) and st.func else []
            req.continuum = dict(job_id=s.rid, is_last_step=step + 1 >= len(task.steps),
                                 this_func_calls=tools, step_index=step + 1)
        s.calls.append(req)
        self._dispatch(req)
        return req

    def _dispatch(self, req) -> None:
        """The call leaves the client for the front at self.t."""
        if req.history_tokens:
            from serving_sim.engine.kv_pool.history import seed
            seed(self, req)
        if self.timeout_s is not None:
            # httpcore 1.0.9: the read timeout applies to each socket read once the request is written on its
            # connection (http11.py _receive_event), so the clock starts here, not at the pool wait's start
            req.last_out = self.t
            self.push(self.t + self.timeout_s, "call", lambda r=req: self._read_timeout(r))
        self.front.submit(req)

    def client_return_s(self, r: Call | None = None) -> float:
        from serving_sim.client.timing import return_delay
        return return_delay(self.p, self.cfg, r.P if r is not None else 0,
                            echo_prompt=self.cfg.get('echo_prompt_ids', True))

    def token_return_s(self, r: Call, *, first_token: bool = False) -> float:
        from serving_sim.client.timing import return_delay
        return return_delay(self.p, self.cfg, r.P, stream=True, terminal=(r.O == 1 if first_token else r.n_out >= r.O),
                            echo_prompt=self.cfg.get('echo_prompt_ids', True))

    def on_engine_finish(self, r: Call) -> None:
        """The front reports the call's stream finished: the client has the response client_return_s later."""
        self.push(self.t + self.client_return_s(r), "response", r)

    def on_first_visible(self, r: Call) -> None:
        """Deliver the first non-reasoning token through the stream's return leg.

        The event is censored by the normal stop/abort handling; an emitted but not yet delivered token
        must not become a visible-token observation after the client has stopped.
        """
        def delivered() -> None:
            if not r.aborted:
                r.first_visible_token = self.t
        self.push(self.t + self.token_return_s(r, first_token=r.reasoning_output_tokens == 0), "call", delivered)

    def on_response(self, req: Call) -> None:
        if req.final:
            self._end_tail(req.session)
            return
        if self.policy is not None:
            self.policy.done(req)
        else:
            s = req.session
            st = s.task.steps[s.step]
            gap = st.gap_s / self.cfg["tool_speed"]
            s.step += 1
            self.push(self.t + gap + self.cfg.get("client_call_overhead_s", self.p["client_call_overhead_s"]),
                      "tool_done", s)
        # Native routing and both PD admissions have consumed these keys before
        # a successful client response. Keep scalar history and the source for
        # explicit later reconstruction, not each call's large Python key list.
        self.wl.release_prompt(req.session.task, req.step, req.session.salt)
        req.pkeys = req.pk = None
        if req.p_req is not None:
            req.p_req.pkeys = req.p_req.pk = None

    def on_tool_done(self, s: Session) -> None:
        if self.drained and not s.measured:
            return
        if s.step < len(s.task.steps):
            self.send_call(s)
            return
        self.end_session(s)

    def _read_timeout(self, req: Call) -> None:
        """httpx.AsyncClient(timeout=T): the per-read timeout on the SSE stream
        fires when T seconds pass with nothing received -- before the first token (held by a router, queued) or
        between tokens (a preempted wait). Checked lazily: re-armed at last_out + T while the call progresses."""
        if req.finish is not None or req.aborted:
            return
        due = req.last_out + self.timeout_s
        if self.t < due - 1e-9:
            self.push(due, "call", lambda r=req: self._read_timeout(r))
            return
        s = req.session
        if self.drained and not s.measured:
            return                           # the run is over; background sessions are cancelled, not timed
        req.aborted = True
        self.front.cancel(req)              # the frontend disconnects the call wherever it is
        if req.final:
            s.failed = True
            self._end_tail(s)
            return
        # replay.py _run_session (:268-282): the call raises, the session ends there (the next step would replay a
        # reply that was never produced), counted failed; `guarded` (:470-494) stamps terminal, releases the slot,
        # and a replacement is scheduled as after any session end.
        s.failed = True
        self.end_session(s)

    def on_rejected(self, req: Call) -> None:
        """Replay client state transition."""
        s = req.session
        if self.drained and not s.measured:
            return
        req.aborted = req.rejected = True
        self.rejected += 1
        s.failed = True
        self.end_session(s)

    def end_session(self, s: Session) -> None:
        s.terminal = self.t
        if self.session_final and s.calls:
            self._send_final(s)
            return
        self._end_tail(s)

    def _send_final(self, s: Session) -> None:
        """Send Dynamo's explicit final-session request without adding it to the measured trace calls."""
        s.prompt_state = None
        self.uid += 1
        keys, whole = prefix_keys(np.zeros(FINAL_PROMPT_TOKENS, dtype=np.uint64))
        req = Call(self.uid, s.rid, s, len(s.calls), keys, whole, FINAL_PROMPT_TOKENS, 1, None, self.t,
                   self.t + self.frontend_s(FINAL_PROMPT_TOKENS))
        req.final = True
        self.final_calls.append(req)
        self._dispatch(req)

    def _end_tail(self, s: Session) -> None:
        """The session's end once its end_session hook has returned (replay.py guarded, :451-478)."""
        # whether the session completed and its calls (shadow.py: completed=session.success, last_step=llm_calls)
        self.front.release(s.rid, not s.failed, len(s.calls))
        s.prompt_state = None
        if s.measured:
            self.done_measured += 1
            if self.done_measured == sum(1 for x in self.sessions if x.measured):
                self.drained = True
        self.release_slot()
        if self.cfg["replacements"] and not self.drained:
            base = self.wl.tasks[s.task.manifest_index]
            cycle = s.cycle + 1
            rid = f"{base.task}__replacement-{cycle:04d}"
            delay = self.rngs[base.manifest_index].expovariate(1.0 / self.cfg["replacement_delay_mean_s"])
            ns = Session(rid, base, False, s.terminal + delay, cycle=cycle, salt=zlib.crc32(rid.encode()))
            self.sessions.append(ns)
            self.push(max(ns.arrival, self.t), "offer", ns)
        if s.measured:
            k = s.task.phase
            self.phase_left[k] -= 1
            if self.phase_left[k] == 0 and k + 1 in self.phase_left:
                self.offer_phase(k + 1)

    # -- main loop --------------------------------------------------------------------------------------
    def _offer_times(self, tasks: list[TaskSpec]) -> dict:
        # Offers at t=0 run in manifest order (sleep(0) resumes in creation order; observed in every run).
        # Offers woken by a timer at the same later instant reach the frontend in no stable order (observed in the
        # diagnosis.
        order = {}
        how = self.cfg.get("arrival_order", "random")
        for at in sorted({t.arrival_s for t in tasks}):
            group = [t for t in tasks if t.arrival_s == at]
            if at > 0 and how == "random":
                random.Random(f"{self.cfg.get('noise_seed')}-{at}").shuffle(group)
            elif at > 0 and how == "given":
                rank = self.cfg["given_order"]
                group.sort(key=lambda t: rank[t.task])
            for k, t in enumerate(group):
                order[t.task] = k
        return {t.task: t.arrival_s + 1e-5 * order[t.task] for t in tasks}

    def offer_phase(self, k: int) -> None:
        """Offer phase k's sessions at their arrival times counted from now."""
        tasks = [t for t in self.wl.tasks if t.phase == k]
        when = self._offer_times(tasks)
        t0 = self.t
        for s in self.sessions[:len(self.wl.tasks)]:      # the workload's own sessions, in task order
            if s.task.phase == k:
                s.arrival = t0 + s.task.arrival_s
                self.push(t0 + when[s.task.task], "offer", s)

    def run(self) -> None:
        # A replay retains millions of tracked containers; default thresholds spent 9.5% of late-window CPU in the
        # collector (diagnosis 2026-11-13). Freeze the built state and collect the young generation rarely.
        gc.collect()
        gc.freeze()
        gc.set_threshold(50_000, 20, 10)
        for task in self.wl.tasks:     # a task's copy is marked from its first call (Workload.load `copies`)
            self.sessions.append(Session(task.task, task, True, task.arrival_s,
                                         salt=zlib.crc32(task.task.encode()) if task.copy else None,
                                         step=task.start_call))
        self.offer_phase(0)
        wall0, shown = time.monotonic(), 0.
        while self.events:
            t, _, kind, obj = self.events.pop()
            if t >= shown + PROGRESS_EVERY_S:      # so a slow run can be told from a stuck one
                shown = t - t % PROGRESS_EVERY_S
                print(f"progress: virtual {t:.0f} s, wall {time.monotonic() - wall0:.0f} s", file=sys.stderr,
                      flush=True)
                if self.step_spill is not None:   # batch-append released step rows to disk
                    from serving_sim.engine.engine_real import release_steps
                    release_steps(self, self.step_spill)
            if self.stop_s is not None and t > self.stop_s:
                self.t = self.stop_s
                self.stopped = True
                break
            self.process_event(t, kind, obj)
            if self.drained and all(s.terminal is not None for s in self.sessions if s.measured):
                break
            if self.timers and self.timers == len(self.events) and not self.front.holds_calls():
                # nothing but a front's timers left and no call held there: no session can progress again
                unfinished = [s.rid for s in self.sessions if s.measured and s.terminal is None]
                raise RuntimeError(f"{len(unfinished)} measured sessions never finished (only the front's timers "
                                   f"are left at t = {self.t:.1f} s): {unfinished[:5]}")
        for span in self.decode_spans:
            span.flush()
        self.makespan = self.t
        unfinished = [s.rid for s in self.sessions if s.measured and s.terminal is None]
        if unfinished and not self.stopped:
            raise RuntimeError(f"{len(unfinished)} measured sessions never finished (event queue ran dry): "
                               f"{unfinished[:5]}")

    def process_event(self, t: float, kind: str, obj) -> None:
        """Process a single heap event; both clock drivers call this exact dispatcher."""
        lib.process_event(self, t, kind, obj)

    # -- results ----------------------------------------------------------------------------------------

    def _call_row(self, s: Session, r: Call) -> dict:
        row = dict(run_instance_id=s.rid, base_task=s.task.task, measured=s.measured,
                    iteration=r.step, t_send=r.t_send, prompt_tokens=r.P,
                    cached_prompt_tokens=max(r.num_cached, 0), completion_tokens=r.n_out,
                    first_sched=r.first_sched, first_token=r.first_token, finish=r.finish,
                    client_latency_s=(None if r.finish is None else r.finish + self.client_return_s(r) - r.t_send),
                    eng_queue_s=(None if r.first_sched is None else r.first_sched - r.engine_arrival),
                    preemptions=r.n_preempt, preempted_wait_s=r.preempt_wait)
        if self.has_reasoning:
            row.update(reasoning_output_tokens=r.reasoning_output_tokens,
                       first_visible_token=float("nan") if r.first_visible_token is None else r.first_visible_token)
        return row

    def _client_stats(self, stats: dict) -> None:
        from serving_sim.engine.validity import fit_coverage
        fit_coverage(self)
        if self.policy is not None:
            stats["policy_abort_noops"] = self.policy_abort_noops
        if self.stop_s is not None:
            calls = [r for s in self.sessions for r in s.calls]
            stats.update(stop_s=self.stop_s, stopped=self.stopped,
                         unfinished_calls=sum(1 for r in calls if r.finish is None),
                         unfinished_measured_sessions=sum(1 for s in self.sessions
                                                          if s.measured and s.terminal is None))

    def _task_row(self, s: Session) -> dict:
        row = dict(run_instance_id=s.rid, base_task=s.task.task, measured=s.measured,
                   manifest_index=s.task.manifest_index, arrival_s=s.arrival, admitted_s=s.admitted,
                   terminal_s=s.terminal, jct_s=None if s.terminal is None else s.terminal - s.arrival,
                   n_calls=len(s.calls), failed=s.failed)
        if len(self.phase_left) > 1:
            row["phase"] = s.task.phase
        return row

    def results(self) -> dict:
        """Calls/tasks plus native engine, transfer and cache-observation frames."""
        calls, tasks = [], []
        for s in self.sessions:
            for r in s.calls:
                q = r.p_req
                row = self._call_row(s, r)
                row.update(output_tokens=r.O, engine=None if r.engine is None else r.engine.idx, kind=r.kind,
                           bypass=r.bypass,
                           local_hit=max(r.local_hit, 0), nixl_tokens=r.nixl_tokens, tier_tokens=r.tier_tokens,
                           p_engine=None if q is None else q.engine.idx,
                           p_local_hit=None if q is None else max(q.local_hit, 0),
                           p_tier_tokens=None if q is None else q.tier_tokens,
                           p_first_sched=None if q is None else q.first_sched,
                           p_finish=None if q is None else q.finish,
                           p_preempt=None if q is None else q.n_preempt, d_wait=r.d_wait)
                if self.timeout_s is not None or self.policy is not None:
                    row['aborted'] = r.aborted
                if self.policy is not None:
                    row['before_prior_done'] = r.before_prior_done
                    row['request_id'] = r.request_id
                if self.cfg.get("dynamo_stack") == "session":
                    row["router_hold_s"] = r.router_hold
                if self.frontend_rejects:
                    row["rejected"] = r.rejected
                if self.census is not None:
                    row.update(self.census.call_columns(r))
                calls.append(row)
            tasks.append(self._task_row(s))
        bins = from_rows([(e.idx, b, n) for e in self.engines for b, n in e.bins.items()],
                         ["engine", "bin10s", "tokens"])
        frames = dict(pd_bins=bins)
        # RealEngine's step log (engine_real.RealEngine._forward)
        from serving_sim.core.steplog import table
        from serving_sim.engine.engine_real import STEP_COLUMNS
        frames["real_steps"] = table([(e.idx, e.steps_log) for e in self.engines], ["engine", *STEP_COLUMNS],
                                     self.step_spill)
        stats = dict(engines=[e.stats(self.makespan) for e in self.engines], makespan=self.makespan,
                     preemptions=sum(e.preemptions for e in self.engines))
        if not self.cfg.get("layout"):
            stats.update({k: v for k, v in stats["engines"][0].items() if k not in stats})
        self._client_stats(stats)
        if self.frontend_rejects:
            stats["rejected_calls"] = self.rejected
        if self.session_final:
            frames["session_final"] = from_records([dict(
                uid=r.uid, run_instance_id=r.job, measured=r.session.measured, t_send=r.t_send,
                engine=None if r.engine is None else r.engine.idx, router_hold_s=r.router_hold,
                first_token=r.first_token, finish=r.finish, aborted=r.aborted) for r in self.final_calls])
            stats["session_final_requests"] = len(self.final_calls)
        if self.census is not None:
            frames.update(self.census.frames())
        kv_pool = getattr(self, "kv_pool", None)
        if kv_pool is not None:
            stats["kv_pool"] = kv_pool.stats()
            frames.update(kv_pool.frames())
        layout_results = getattr(self.front, "layout_results", None)
        if layout_results is not None:
            extra_frames, extra_stats = layout_results()
            frames.update(extra_frames)
            stats.update(extra_stats)
        result = dict(calls=from_records(calls), tasks=from_records(tasks), stats=stats, frames=frames)
        if self.cfg.get("request_signals"):
            result["request_signals"] = self.request_signal_log
        return result
