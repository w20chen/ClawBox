"""Native routing policies and cache observations.
Owns frontend dispatch and prefill/decode handoff.
"""
from __future__ import annotations


class Frontend:
    """The client's side of a front (module docstring); `engines` are the engines behind it."""

    def __init__(self, sim, engines: list):
        self.sim = sim
        self.engines = engines
        for e in engines:
            e.front = self

    def submit(self, call) -> None:
        raise NotImplementedError

    def cancel(self, call) -> None:
        """The client closed the call's stream: cancel it on its engine; an aggregated call not yet at its engine is
        dropped when it reaches it. A PD call's prefill leg is not cancelled: in Dynamo 1.5.0 the prefill runs as its
        own request with a fresh context (lib/llm/src/kv_router/prefill_router/mod.rs:443-445,
        Context::with_id_and_metadata; no link to the request's context), while the chat request runs in a spawned
        task (lib/llm/src/http/service/openai.rs:2095) whose disconnect only kills the request's context
        (http/service/disconnect.rs:269-278). The prefill completes on P, the decode is still routed
        (prefill_router/mod.rs:548-558), and D aborts it after its first token (engine_real.RealEngine._drop)."""
        if call.engine is not None:
            call.engine.abort(call)

    def release(self, program: str, completed: bool, last_step: int) -> None:
        """The program (session) ended, `completed` or not, after `last_step` calls: every engine drops its state
        for it (release_continuum_program), then the front does."""
        for e in self.engines:
            e.release_program(program, completed, last_step)
        self.on_release(program)

    def on_release(self, program: str) -> None:
        pass

    def holds_calls(self) -> bool:
        """Whether the front holds a call that a "timer" event will release (client.Sim's hang check)."""
        return False

    def release_booking(self, engine, call) -> None:
        """A PD router's booking of a call routed to D after its client had gone (disagg.on_p_done)."""

    def on_first_token(self, engine, call) -> None:
        pass

    def on_finish(self, engine, call, kv_transfer_params) -> None:
        if not call.aborted:
            self.sim.on_engine_finish(call)


class Direct(Frontend):
    """No router: a call reaches the one engine at its engine arrival (after the frontend delay)."""

    def __init__(self, sim, engines: list):
        if len(engines) != 1:
            raise ValueError(f"a front without a router serves one engine, not {len(engines)}")
        super().__init__(sim, engines)

    def submit(self, call) -> None:
        e = call.engine = self.engines[0]
        self.sim.push(call.engine_arrival, "call", lambda: e.submit(call, "agg"))
