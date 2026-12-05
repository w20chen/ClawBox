"""Client-only policy hooks. Engine and router objects are deliberately absent from this API."""
from __future__ import annotations

import importlib
import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable


@dataclass(frozen=True)
class CallView:
    session_id: str
    step: int
    request_id: str | None
    prompt_tokens: int
    output_tokens: int
    earliest_s: float | None


class DefaultPolicy:
    def on_signal(self, event: dict, ctx: Context) -> None:
        pass

    def on_call_ready(self, call: CallView, ctx: Context) -> None:
        pass

    def on_call_done(self, call: CallView, ctx: Context) -> None:
        pass


class Context:
    """Read-only client state plus actions queued on the simulation's normal event heap."""
    def __init__(self, owner: Controller):
        self.__owner = owner

    @property
    def now(self) -> float:
        return self.__owner.sim.t

    @property
    def sessions(self) -> tuple:
        return tuple(MappingProxyType(dict(session_id=s.rid, next_step=s.step, failed=s.failed,
                                           terminal_s=s.terminal)) for s in self.__owner.sim.sessions)

    def call(self, session_id: str, step: int) -> CallView:
        return self.__owner.view(self.__owner.session(session_id), step)

    def active_call(self, request_id: str) -> CallView | None:
        for r in self.__owner.active.values():
            if r.request_id == request_id:
                return self.__owner.view(r.session, r.step, r)
        return None

    def abort(self, request_id: str) -> None:
        self.__owner.sim.push(self.now, 'call', lambda: self.__owner.abort(request_id))

    def send_after(self, call: CallView, delay_s: float, *, before_prior_done: bool = False) -> None:
        self.__owner.plan(call, delay_s, before_prior_done)

    def set_timer(self, delay_s: float, fn: Callable[[Context], None]) -> None:
        self.__owner.sim.push(self.now + _delay(delay_s), 'call', lambda: fn(self))


def _delay(value: float) -> float:
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError('policy delay_s must be finite and nonnegative')
    return value


class Controller:
    def __init__(self, sim, path: str, kwargs: dict):
        module, name = path.split(':')
        self.policy = getattr(importlib.import_module(module), name)(**kwargs)
        self.sim = sim
        self.ctx = Context(self)
        self.ready_at: dict[tuple, float] = {}
        self.plans: dict[tuple, int] = {}
        self.active: dict[tuple, object] = {}
        self.completed: dict[tuple, float] = {}
        self.serial = 0
        self.advancing: set[tuple] = set()

    def session(self, sid: str):
        return next(s for s in self.sim.sessions if s.rid == sid)

    def view(self, s, step: int, req=None) -> CallView:
        st = s.task.steps[step]
        prompt_tokens = req.P if req is not None else self.sim.wl.prompt(s.task, step, s.salt)[2]
        return CallView(s.rid, step, req.request_id if req else None, prompt_tokens, st.output_tokens,
                        self.ready_at.get((s.rid, step)))

    def ready(self, s) -> None:
        key = s.rid, s.step
        self.ready_at[key] = self.sim.t
        if key in self.active or key in self.completed:
            return
        call = self.view(s, s.step)
        self.policy.on_call_ready(call, self.ctx)
        if key not in self.plans:
            self.plan(call, 0, False)

    def plan(self, call: CallView, delay_s: float, early: bool) -> None:
        s = self.session(call.session_id)
        if not 0 <= call.step < len(s.task.steps):
            raise ValueError('policy call step outside session trace')
        key = s.rid, call.step
        due = self.sim.t + _delay(delay_s)
        earliest = self.ready_at.get(key)
        if not early and (earliest is None or due < earliest):
            raise ValueError('send_after precedes trace readiness; explicit before_prior_done=True required')
        self.serial += 1
        generation = self.serial
        self.plans[key] = generation
        def send():
            if self.plans.get(key) != generation:
                return
            del self.plans[key]
            if key in self.active or key in self.completed:
                raise ValueError('send_after targets an active or completed call; abort before resending')
            req = self.sim._send_call_now(s, call.step)
            req.request_id = f'{req.job}:{req.step}:attempt-{req.uid}'
            req.before_prior_done = early
            self.active[key] = req
        self.sim.push(due, 'call', send)

    def abort(self, request_id: str) -> None:
        matches = [r for r in self.active.values() if str(r.uid) == request_id or getattr(r, 'request_id', f'{r.job}:{r.step}') == request_id]
        if not matches or matches[0].finish is not None:
            self.sim.policy_abort_noops += 1
            return
        if len(matches) != 1:
            raise ValueError(f'policy abort: ambiguous active request {request_id!r}')
        r = matches[0]
        r.aborted = True
        self.sim.front.cancel(r)
        self.active.pop((r.job, r.step))
        self.policy.on_call_done(self.view(r.session, r.step, r), self.ctx)

    def done(self, r) -> None:
        if r.aborted:
            return
        s = r.session
        key = s.rid, r.step
        self.active.pop(key)
        self.completed[key] = self.sim.t
        self.policy.on_call_done(self.view(s, r.step, r), self.ctx)
        self.advance(s)

    def advance(self, s) -> None:
        key = s.rid, s.step
        if key not in self.completed or key in self.advancing:
            return
        self.advancing.add(key)
        step = s.step
        gap = s.task.steps[step].gap_s / self.sim.cfg['tool_speed']
        due = self.completed[key] + gap + self.sim.cfg.get('client_call_overhead_s', self.sim.p['client_call_overhead_s'])
        def next_call():
            s.step = step + 1
            if s.step == len(s.task.steps):
                self.sim.end_session(s)
            elif (s.rid, s.step) in self.completed:
                self.advance(s)
            else:
                self.ready(s)
        self.sim.push(max(self.sim.t, due), 'call', next_call)


class LoggingPolicy(DefaultPolicy):
    def on_signal(self, event: dict, ctx: Context) -> None:
        print(f'{ctx.now:.6f} {event["session_id"]} {event["request_id"]} {event["event"]}')


class AbortQueuedPolicy(DefaultPolicy):
    """API action example, not a scheduling-method claim; retry each call at most once."""
    def __init__(self, threshold_s: float, retry_delay_s: float = 1):
        self.threshold = threshold_s
        self.delay = retry_delay_s
        self.retried: set[tuple] = set()

    def on_signal(self, event: dict, ctx: Context) -> None:
        wait = event.get('est_wait_s')
        if event['event'] != 'queued' or wait is None or wait <= self.threshold:
            return
        call = ctx.active_call(event['request_id'])
        if call is None:  # signals can outlive a disconnected attempt on a P/D leg
            return
        sid, step = call.session_id, call.step
        key = sid, step
        if key in self.retried:
            return
        self.retried.add(key)
        ctx.abort(event['request_id'])
        ctx.send_after(call, self.delay)
