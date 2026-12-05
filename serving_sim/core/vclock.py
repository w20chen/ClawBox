"""Virtual-time helpers for real code run under the simulator's clock (client.Sim: `t`, `push`).

VirtualTime: a stand-in for the `time` module, patched into the modules whose clock reads must be the simulation's:
`time()`, `perf_counter()` and `monotonic()` read sim.t, everything else is the real module.

AsyncBridge: an asyncio event loop whose clock is sim.t, for native asynchronous components. Code
enters it as tasks (`spawn`); `drain()` calls the `before` hook, runs every callback due at sim.t, then puts the
loop's next timer on the event heap, which drains again when it is reached. Nothing in the loop waits on I/O:
futures are resolved from sim events (`resolve`). It reads the loop's internals (`_ready`, `_scheduled`: CPython
3.12 base_events). An exception in a task, or one the loop's handler is given, is raised from drain(): failures stay
loud.
"""
from __future__ import annotations

import asyncio
import time as _time


class VirtualTime:
    def __init__(self, sim):
        self.sim = sim

    def time(self) -> float:
        return self.sim.t

    def perf_counter(self) -> float:
        return self.sim.t

    def monotonic(self) -> float:
        return self.sim.t

    def __getattr__(self, name):
        return getattr(_time, name)


class AsyncBridge:
    def __init__(self, sim):
        self.sim = sim
        self.loop = asyncio.new_event_loop()
        self.offset = 0.0                          # the loop's clock is sim.t + offset (start_before only)
        self.loop.time = lambda: self.sim.t + self.offset
        self.loop.set_exception_handler(self._failed)
        self.errors: list = []
        self.pushed: set = set()                   # loop times of the timers already on the event heap
        self.before = None                         # called at every drain, before the loop runs

    def _failed(self, loop, context) -> None:
        self.errors.append(context.get("exception") or RuntimeError(context["message"]))

    def spawn(self, coro) -> asyncio.Task:
        task = self.loop.create_task(coro)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.errors.append(task.exception())

    def future(self) -> asyncio.Future:
        return self.loop.create_future()

    def resolve(self, fut: asyncio.Future, value=None) -> None:
        fut.set_result(value)
        self.drain()

    def start_before(self, lead_s: float, coro) -> None:
        """Run `coro` (a start-up) as if it ran lead_s before sim.t: its timers fall due lead_s earlier."""
        self.offset = -lead_s
        self.spawn(coro)
        loop = self.loop
        while True:
            loop.call_soon(loop.stop)
            loop.run_forever()
            if not loop._ready:
                break
        self.offset = 0.0
        self.drain()

    def drain(self) -> None:
        if self.before is not None:
            self.before()
        loop, now = self.loop, self.loop.time()
        while True:
            loop.call_soon(loop.stop)
            loop.run_forever()
            if self.errors:
                raise self.errors[0]
            if not loop._ready and not (loop._scheduled and loop._scheduled[0].when() <= now):
                break
        if loop._scheduled:
            w = loop._scheduled[0].when()
            if w not in self.pushed:
                self.pushed.add(w)
                self.sim.push(max(w, self.sim.t), "timer", lambda: self._timer(w))

    def _timer(self, w: float) -> None:
        self.pushed.discard(w)
        self.drain()
