"""Continuum scheduling on pinned vLLM 0.28/0.31 engines, selected only by opt-in.

The queue and pressure policy come from vllm-continuum 316a587, scheduler.py
194-259, 454-470, 627-638, 1349-1372 and request_queue.py 234-275. TTL comes
unchanged from our paper estimator. Worker-local observations stay worker-local;
the router and the CPU-tier policy are not replaced.

Retain the finished request's existing block ownership at _free_blocks, after
the connector's finish hook. Release through _free_request_blocks so the 0.28
GPU-write fence still applies. Never remove block hashes or emit fake KV events:
the normal block pool reports eviction only when a block is actually reused.
"""
from __future__ import annotations

import functools
import importlib.util
import inspect
import json
import os
import sys
import textwrap
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


ANNOTATION_PREFIX = "asb.continuum.v1:"
SAMPLING_KEY = "asb_continuum"
BANNER = "[continuum] program FCFS and estimated KV retention enabled"


@functools.cache
def reproduction() -> Any:
    """Load the existing estimator without adding an engine dependency."""
    path = Path(__file__).with_name("continuum_reproduction.py")
    spec = importlib.util.spec_from_file_location("asb_continuum_reproduction", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def metadata(value: Any) -> dict[str, Any]:
    """Validate causal per-turn identity; never replace absent facts with defaults."""
    if not isinstance(value, dict) or set(value) != {
        "job_id", "is_last_step", "this_func_calls", "step_index"
    }:
        raise ValueError("Continuum requires job_id, is_last_step, this_func_calls, step_index")
    if not isinstance(value["job_id"], str) or not value["job_id"]:
        raise ValueError("Continuum requires a nonempty job_id")
    if not isinstance(value["is_last_step"], bool):
        raise TypeError("Continuum requires boolean is_last_step")
    if (not isinstance(value["this_func_calls"], list)
            or any(not isinstance(tool, str) or not tool for tool in value["this_func_calls"])):
        raise TypeError("Continuum requires a list of nonempty tool names")
    if type(value["step_index"]) is not int or value["step_index"] < 1:
        raise ValueError("Continuum requires a positive integer step_index")
    return dict(value)


def annotation_metadata(request: dict[str, Any]) -> dict[str, Any]:
    """Read PreprocessedRequest.annotations, forwarded by Dynamo's preprocessor."""
    values = [value for value in request.get("annotations", ())
              if isinstance(value, str) and value.startswith(ANNOTATION_PREFIX)]
    if len(values) != 1:
        raise ValueError("Continuum needs exactly one asb.continuum.v1 annotation")
    return metadata(json.loads(values[0][len(ANNOTATION_PREFIX):]))


@dataclass
class Pin:
    request: Any
    deadline: float
    base_deadline: float = field(init=False)
    record: dict = field(default_factory=dict)

    def __post_init__(self):
        self.base_deadline = self.deadline


@dataclass
class CollaborationDeadline:
    observed: float
    deadline: float
    expires: float
    expected_return: float


class ContinuumState:
    """Per-engine policy state; all mutations run on the scheduler thread."""

    def __init__(self, scheduler: Any, estimator: Any,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.scheduler = scheduler
        self.estimator = estimator
        self.clock = clock
        self.first_entry: dict[str, float] = {}
        self.pins: dict[str, Pin] = {}
        self.return_cache = None
        self.pin_history: list[dict] = []
        self.latest_finished: dict[str, int] = {}
        self.released_programs: set[str] = set()
        self.collaboration_turns: dict[str, int] = {}
        self._collaboration_deadlines: dict[str, dict[Any, CollaborationDeadline]] = {}
        self._collaboration_completed: dict[str, dict[Any, float]] = {}
        # returns: later turns that arrived; returned_pinned: of those, the ones whose pin was still
        # alive at arrival. "expired" also counts pins outlived by a turn that came back in time.
        self.counts = {"pinned": 0, "expired": 0, "pressure": 0, "replaced": 0, "released": 0,
                       "returns": 0, "returned_pinned": 0,
                       "collaboration_ttl_updated": 0, "collaboration_long_released": 0,
                       "collaboration_ready_extended": 0, "collaboration_pin_missing": 0,
                       "collaboration_ttl_shortened": 0, "collaboration_ttl_extended": 0,
                       "collaboration_forecast_expired": 0, "collaboration_old_turn": 0,
                       "collaboration_completed_ignored": 0, "collaboration_forecast_replaced": 0,
                       "collaboration_turn_cleared": 0, "collaboration_saved_expired": 0,
                       "collaboration_old_observation": 0}

    def collaboration_turn(self, program: str, turn: int) -> bool:
        current = self.collaboration_turns.get(program, 0)
        if turn < current or program in self.released_programs:
            self._count("collaboration_old_turn")
            return False
        if turn > current:
            if self._collaboration_deadlines.pop(program, None):
                self._count("collaboration_turn_cleared")
            self._collaboration_completed.pop(program, None)
            self.collaboration_turns[program] = turn
            if program in self.pins:
                self.pins[program].deadline = self.pins[program].base_deadline
        return True

    def refresh_collaboration_pin(self, program: str, now: float) -> None:
        records = self._collaboration_deadlines.get(program)
        if records is None:
            return
        for key, record in list(records.items()):
            if now >= record.expires:
                del records[key]
                self._count("collaboration_saved_expired")
        pin = self.pins.get(program)
        if pin is not None:
            pin.deadline = max(r.deadline for r in records.values()) if records else pin.base_deadline
        if not records:
            self._collaboration_deadlines.pop(program, None)

    def rank(self, request: Any) -> tuple[bool, float]:
        return request.job_id not in self.pins, self.first_entry[request.job_id]

    def pressure_victim(self) -> str:
        """A grace period protects against delivery jitter, not a long absence."""
        now = self.clock()
        def next_use(program):
            records = self._collaboration_deadlines.get(program, {})
            return max((r.expected_return for r in records.values()
                        if now < min(r.expires, r.deadline)), default=self.pins[program].deadline)
        return max(self.pins, key=next_use)

    def victim_rank(self, request: Any) -> tuple[bool, float]:
        # max(): non-final turns first, then youngest program; stable ties.
        return not request.is_last_step, self.first_entry[request.job_id]

    def arrive(self, request: Any) -> bool:
        self.expire()
        values = metadata((request.sampling_params.extra_args or {}).get(SAMPLING_KEY))
        request.job_id = values["job_id"]
        request.is_last_step = values["is_last_step"]
        request.this_func_calls = values["this_func_calls"]
        request.continuum_step_index = values["step_index"]
        request.continuum_released = request.job_id in self.released_programs
        request.continuum_finished = False
        if request.continuum_released:
            return False  # cancellation RPC can overtake a frontend request
        if self.return_cache is not None:
            self.return_cache.arrive(request)
        if any(r.job_id == request.job_id and not r.is_finished()
               for r in self.scheduler.requests.values()):
            raise ValueError("Continuum expects sequential turns within each program")
        if request.continuum_step_index > 1:
            self._count("returns")
            if request.job_id in self.pins:
                self._count("returned_pinned")
                pin = self.pins[request.job_id]
                pin.record.update(returned=self.clock(), return_deadline=pin.deadline,
                                  return_step=request.continuum_step_index)
        self.collaboration_turn(request.job_id, request.continuum_step_index)
        self.first_entry.setdefault(request.job_id, request.arrival_time)
        self.estimator.request_arrives(request, turn_index=request.continuum_step_index)
        return True

    def _count(self, reason: str) -> None:
        self.counts[reason] += 1
        count = self.counts[reason]
        if count in (1, 10) or count % 100 == 0:  # every line carries all counters: a run's last one is its totals
            print(f"[continuum] {reason}={count} live_pins={len(self.pins)} counts={self.counts}",
                  file=sys.stderr, flush=True)

    def release_pin(self, job_id: str, reason: str) -> None:
        pin = self.pins.pop(job_id)
        pin.record.update(released=self.clock(), reason=reason, deadline=pin.deadline)
        self._collaboration_deadlines.pop(job_id, None)
        # Keeps the engine's in-flight GPU-write fence and reverse-order freeing.
        self.scheduler._free_request_blocks(pin.request)
        self._count(reason)

    def expire(self) -> None:
        now = self.clock()
        queues = ((self.scheduler.waiting, self.scheduler.kv_holding_waiting)
                  if hasattr(self.scheduler, "kv_holding_waiting") else
                  (self.scheduler.waiting, self.scheduler.skipped_waiting))
        waiting = {r.job_id for q in queues for r in q}
        for job_id, pin in list(self.pins.items()):
            self.refresh_collaboration_pin(job_id, now)
            # A return already in the queue keeps its retained priority until
            # admission. arrive() expires idle pins before enqueuing a new turn.
            if now >= pin.deadline and job_id not in waiting:
                self.release_pin(job_id, "expired")

    def finished(self, request: Any) -> None:
        if request.continuum_finished:
            raise RuntimeError("Continuum received a duplicate request finish")
        request.continuum_finished = True
        if request.continuum_released:
            return
        self.latest_finished[request.job_id] = request.continuum_step_index
        if request.status.name in {"FINISHED_STOPPED", "FINISHED_LENGTH_CAPPED"}:
            self.estimator.request_finished(request, defer_program_finish=True)
            if self.return_cache is not None:
                self.return_cache.finished(request)

    def retain(self, request: Any) -> bool:
        job_id = request.job_id
        if request.continuum_released or self.latest_finished.get(job_id) != request.continuum_step_index:
            return False  # an older connector completion must not resurrect a pin
        if job_id in self.pins:
            self.release_pin(job_id, "replaced")
        if request.status.name not in {"FINISHED_STOPPED", "FINISHED_LENGTH_CAPPED"}:
            return False
        if request.num_computed_tokens <= 0:
            return False  # preempted while its last token was in flight: no KV left to retain
        ttl = self.estimator.set_up_pin(request)
        if ttl <= 0:
            return False
        now = self.clock()
        record = dict(program_id=job_id, turn_id=request.continuum_step_index,
                      pinned=now, tokens=int(request.num_computed_tokens),
                      base_deadline=now + ttl, updates=[])
        self.pin_history.append(record)
        self.pins[job_id] = Pin(request, now + ttl, record)
        self._count("pinned")
        return True

    def release_program(self, job_id: str, completed: bool, last_step: int) -> dict[str, Any]:
        """Retire a program on every worker, including delayed connector frees."""
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("job_id is required")
        if type(completed) is not bool or type(last_step) is not int or last_step < 0:
            raise ValueError("release requires completed and the observed last_step")
        from vllm.v1.request import RequestStatus

        self.released_programs.add(job_id)
        if self.return_cache is not None:
            self.return_cache.discard(job_id)
        self._collaboration_deadlines.pop(job_id, None)
        self._collaboration_completed.pop(job_id, None)
        self.collaboration_turns.pop(job_id, None)
        active = []
        for request in self.scheduler.requests.values():
            if request.job_id == job_id:
                request.continuum_released = True
                if not request.is_finished():
                    active.append(request.request_id)
        self.scheduler.finish_requests(active, RequestStatus.FINISHED_ABORTED)
        if job_id in self.pins:
            self.release_pin(job_id, "released")
        # Only the worker that served the actual final turn learns N. Other
        # workers drop partial history; cancellation does not teach a false N.
        if completed and last_step > 0 and self.latest_finished.get(job_id) == last_step:
            self.estimator.program_finished(job_id)
        else:
            self.estimator.discard_program(job_id)
        self.first_entry.pop(job_id, None)
        self.latest_finished.pop(job_id, None)
        # Idempotent broadcast: a worker that never saw this job also acknowledges.
        return {"released": True, "job_id": job_id,
                "pin_counts": dict(self.counts), "live_pins": len(self.pins)}


def _queue_type(base: type) -> type:
    class ProgramQueue(base):
        def __init__(self, state: ContinuumState) -> None:
            super().__init__()
            self.state = state
            self.last_peeked = None

        def peek_request(self) -> Any:
            if not self:
                raise IndexError("peek from empty Continuum queue")
            request = min(self, key=self.state.rank)
            self.last_peeked = request
            if request.status.name in {"WAITING", "PREEMPTED"}:
                self.state.estimator.request_queue_resumed(request)
            return request

        def pop_request(self) -> Any:
            # Admission can alter policy state; remove exactly what was peeked.
            request = self.last_peeked
            if request is None:
                request = self.peek_request()
            self.remove_request(request)
            self.state.estimator.request_queue_paused(request)
            return request

        def remove_request(self, request: Any) -> None:
            super().remove_request(request)
            self.last_peeked = None

    return ProgramQueue


def _schedule_with_victim_policy(original: Callable[..., Any], *, priority_branches: int = 1) -> Callable[..., Any]:
    # Keep vLLM's budget restoration, async placeholder and loop-index handling.
    # Only choose a different victim; fail on source drift instead of guessing.
    source = textwrap.dedent(inspect.getsource(original))
    for old, new in (
        ("if self.policy == SchedulingPolicy.PRIORITY:", "if True:  # Continuum victim policy"),
        ("key=lambda r: (r.priority, r.arrival_time),", "key=self._continuum.victim_rank,"),
    ):
        expected = priority_branches if old.startswith("if self.policy") else 1
        if source.count(old) != expected:
            raise RuntimeError(f"vLLM 0.28 schedule source drift: {old}")
        source = source.replace(old, new)
    namespace: dict[str, Any] = {}
    exec(compile(source, inspect.getsourcefile(original), "exec"), original.__globals__, namespace)  # noqa: S102 - pinned local engine source only
    return namespace[original.__name__]


def _runtime_estimator(scheduler: Any) -> Any:
    import torch  # the engine process has it initialized; tests need not

    rep = reproduction()
    config = scheduler.vllm_config
    model = config.model_config
    profile = rep.CacheMissProfile.from_json(os.environ["CONTINUUM_REPRODUCTION_PROFILE"],
                                             os.environ["CONTINUUM_REPRODUCTION_MODE"])
    rep.validate_runtime_binding(
        profile, model=model.model, model_dtype=str(model.dtype).removeprefix("torch."),
        kv_cache_dtype=config.cache_config.cache_dtype,
        tensor_parallel_size=config.parallel_config.tensor_parallel_size,
        # torch's total memory, as the calibration records it (nvidia-smi reports more).
        gpu_rows=[(torch.cuda.get_device_name(i), torch.cuda.get_device_properties(i).total_memory // 2**20)
                  for i in range(config.parallel_config.tensor_parallel_size)],
        model_config=model.hf_text_config,
    )
    if profile.max_context_tokens < model.max_model_len:
        raise ValueError("Continuum profile does not cover the served context length")
    return rep.ToolCallEstimator(cache_miss_profile=profile, clock=time.monotonic)


def _patch_scheduler(module: Any, *, version: str = "0.31.0") -> None:
    from vllm.v1.core.sched.request_queue import FCFSRequestQueue

    cls = module.Scheduler
    original_init = cls.__init__
    original_add = cls.add_request
    original_finish = cls._free_request
    original_free = cls._free_blocks
    schedule_policy = _schedule_with_victim_policy(cls.schedule, priority_branches=2 if version == "0.31.0" else 1)
    queue = _queue_type(FCFSRequestQueue)

    @functools.wraps(original_init)
    def init(self: Any, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        if self.scheduler_config.policy != "fcfs" or not self.cache_config.enable_prefix_caching:
            raise ValueError("Continuum overlay requires FCFS and prefix caching")
        if self.parallel_config.tensor_parallel_size != 1 or self.parallel_config.pipeline_parallel_size != 1:
            raise ValueError("This Continuum arm requires one GPU per aggregated worker")
        self._continuum = state = ContinuumState(self, _runtime_estimator(self))
        self.waiting = queue(state)
        if version == "0.31.0":
            # 0.31 drains KV-block holders first to prevent allocation deadlock.
            # Keep that native safety rule; apply program FCFS within each queue.
            self.kv_holding_waiting = queue(state)
        else:
            self.skipped_waiting = queue(state)
        original_allocate = self.kv_cache_manager.allocate_slots

        def allocate(request: Any, *a: Any, **kw: Any) -> Any:
            blocks = original_allocate(request, *a, **kw)
            if blocks is None and state.pins:
                running = request.status.name == "RUNNING"
                if (running and len(self.running) <= 1) or not self.running:
                    job = state.pressure_victim()
                    state.release_pin(job, "pressure")
                    # The running loop retries allocation before preempting its
                    # last request. Waiting admission retries next scheduler step.
                    if running:
                        while blocks is None:
                            blocks = original_allocate(request, *a, **kw)
                            if blocks is not None or not state.pins:
                                break
                            job = state.pressure_victim()
                            state.release_pin(job, "pressure")
            if blocks is not None and request.status.name != "RUNNING":
                state.estimator.request_admitted(request, retained=request.job_id in state.pins)
            return blocks

        self.kv_cache_manager.allocate_slots = allocate
        if self.connector is not None:
            lookup = self.connector.get_num_new_matched_tokens

            def matched(request: Any, *a: Any, **kw: Any) -> Any:
                result = lookup(request, *a, **kw)
                if result[0] is None:
                    state.estimator.request_queue_paused(request)
                return result

            self.connector.get_num_new_matched_tokens = matched
        print(f"{BANNER} (vLLM {version})", file=sys.stderr, flush=True)

    def add(self: Any, request: Any) -> None:
        active = self._continuum.arrive(request)
        original_add(self, request)
        if not active:
            self.finish_requests(request.request_id, module.RequestStatus.FINISHED_ABORTED)

    def finish(self: Any, request: Any, *a: Any, **kw: Any) -> Any:
        self._continuum.finished(request)
        return original_finish(self, request, *a, **kw)

    def free(self: Any, request: Any) -> None:
        if self._continuum.retain(request):
            del self.requests[request.request_id]
        else:
            original_free(self, request)

    def schedule(self: Any, throttle_prefills: bool = False) -> Any:
        self._continuum.expire()
        return schedule_policy(self, throttle_prefills)

    def select_queue(self: Any) -> Any:
        queues = [q for q in (self.skipped_waiting, self.waiting) if q]
        return min(queues, key=lambda q: self._continuum.rank(q.peek_request())) if queues else None

    cls.__init__ = init
    cls.add_request = add
    cls._free_request = finish
    cls._free_blocks = free
    cls.schedule = schedule
    if version == "0.28.0":
        cls._select_waiting_queue_for_scheduling = select_queue


def _patch_handlers(module: Any) -> None:
    original = module.build_sampling_params

    @functools.wraps(original)
    def build(request: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        values = annotation_metadata(request)
        params = original(request, *args, **kwargs)
        params.extra_args = {**(params.extra_args or {}), SAMPLING_KEY: values}
        return params

    module.build_sampling_params = build


def _patch_core(module: Any) -> None:
    def release(self: Any, job_id: str, completed: bool, last_step: int) -> dict[str, Any]:
        return self.scheduler._continuum.release_program(job_id, completed, last_step)

    module.EngineCore.release_continuum_program = release


def _patch_factory(module: Any) -> None:
    original = module.WorkerFactory.register_engine_routes

    @functools.wraps(original)
    def register(self: Any, runtime: Any, generate_endpoint: Any, handler: Any,
                 *args: Any, **kwargs: Any) -> None:
        original(self, runtime, generate_endpoint, handler, *args, **kwargs)

        async def release(body: dict[str, Any]) -> dict[str, Any]:
            return await handler.engine_client.engine_core.call_utility_async(
                "release_continuum_program", body["job_id"], body["completed"], body["last_step"])

        runtime.register_engine_route("continuum/programs/release", release)

    module.WorkerFactory.register_engine_routes = register


def install() -> None:
    raise RuntimeError("use serving_sim.policies.continuum.Continuum; real-service import hooks are not shipped")
