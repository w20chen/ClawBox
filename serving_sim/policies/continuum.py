"""Continuum as a per-card overlay of the native vLLM 0.31 scheduler."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

from serving_sim.core.vclock import VirtualTime
from serving_sim.policies import continuum_overlay as overlay


class Continuum:
    """Install the paper policy on one card while keeping the simulator clock and engine model."""

    clock_modules: tuple = ()

    def __init__(self, sim, ecfg: dict):
        self.vt = VirtualTime(sim)
        self.model = ecfg["model"]
        self.version = "0.31.0"
        self.profile = Path(ecfg["continuum_profile"]).expanduser().resolve()
        if not self.profile.is_file():
            raise FileNotFoundError(f"Continuum profile does not exist: {self.profile}")
        actual = hashlib.sha256(self.profile.read_bytes()).hexdigest()
        expected = ecfg.get("continuum_profile_sha256")
        if expected is not None and actual != expected:
            raise ValueError(f"Continuum profile digest changed: expected {expected}, got {actual}")

    def _estimator(self, scheduler):
        rep = overlay.reproduction()
        config = scheduler.vllm_config
        model = config.model_config
        profile = rep.CacheMissProfile.from_json(self.profile, "prefill")
        binding = profile.runtime_binding
        rep.validate_runtime_binding(
            profile, model=self.model, model_dtype=str(model.dtype).removeprefix("torch."),
            kv_cache_dtype=config.cache_config.cache_dtype,
            tensor_parallel_size=config.parallel_config.tensor_parallel_size,
            gpu_rows=[(binding.gpu_name, binding.gpu_memory_mib)],
            model_config=model.hf_text_config)
        if profile.max_context_tokens < model.max_model_len:
            raise ValueError("Continuum profile does not cover the served context length")
        return rep.ToolCallEstimator(cache_miss_profile=profile, clock=self.vt.monotonic)

    def install(self, scheduler_cls) -> None:
        from vllm.v1.request import RequestStatus
        overlay._runtime_estimator = self._estimator
        overlay._patch_scheduler(SimpleNamespace(Scheduler=scheduler_cls, RequestStatus=RequestStatus),
                                 version=self.version)
        original, vt = scheduler_cls.__init__, self.vt

        def init_on_sim_clock(scheduler, *args, **kwargs):
            original(scheduler, *args, **kwargs)
            scheduler._continuum.clock = vt.monotonic

        scheduler_cls.__init__ = init_on_sim_clock

    def extra_args(self, call) -> dict:
        if call.continuum is None:
            raise ValueError("Continuum requires causal program/turn/tool metadata")
        return {overlay.SAMPLING_KEY: call.continuum}

    def release(self, scheduler, program: str, completed: bool, last_step: int) -> None:
        getattr(scheduler._continuum, "_collaboration_deadlines", {}).pop(program, None)
        scheduler._continuum.release_program(program, completed, last_step)

    def collaboration_signal(self, scheduler, event: dict, config: dict) -> bool:
        state = scheduler._continuum
        program = event["program_id"]
        pin = state.pins.get(program)
        if pin is None:
            state.counts["collaboration_pin_missing"] += 1
            return False
        kind = event["event"]
        now = state.clock()
        if kind in {"handoff.forecast", "tool.progress", "tool.finishing", "runtime.restore_eta"}:
            remaining = event.get("remaining_s")
            if remaining is None:
                return False
            if remaining > config["forecast_horizon_s"]:
                getattr(state, "_collaboration_deadlines", {}).pop(program, None)
                state.release_pin(program, "collaboration_long_released")
            else:
                deadlines = getattr(state, "_collaboration_deadlines", None)
                if deadlines is None:
                    deadlines = state._collaboration_deadlines = {}
                program_deadlines = deadlines.setdefault(program, {})
                key = event.get("tool_call_id", kind)
                # remaining_s is measured at observed_at. Re-adding delivery
                # age at scheduler receipt systematically retains stale pins.
                program_deadlines[key] = (
                    event["observed_at"] + remaining + config["late_grace_s"]
                )
                previous = pin.deadline
                pin.deadline = max(now, *program_deadlines.values())
                if pin.deadline < previous:
                    state._count("collaboration_ttl_shortened")
                elif pin.deadline > previous:
                    state._count("collaboration_ttl_extended")
                state._count("collaboration_ttl_updated")
            return True
        if kind in {"tool.finished", "runtime.ready"}:
            deadlines = getattr(state, "_collaboration_deadlines", None)
            if deadlines is None:
                deadlines = state._collaboration_deadlines = {}
            program_deadlines = deadlines.setdefault(program, {})
            key = event.get("tool_call_id", kind)
            program_deadlines[key] = now + config["event_grace_s"]
            pin.deadline = max(now, *program_deadlines.values())
            state._count("collaboration_ready_extended")
            return True
        return False

    @staticmethod
    def stats(scheduler) -> dict:
        state = scheduler._continuum
        return dict(continuum=dict(counts=dict(state.counts), live_pins=len(state.pins),
                                   released_programs=len(state.released_programs),
                                   collaboration_programs=len(getattr(
                                       state, "_collaboration_deadlines", {},
                                   ))))

    @staticmethod
    def wake_at(scheduler, now: float) -> float | None:
        state = scheduler._continuum
        held = scheduler.kv_holding_waiting
        waiting = {request.job_id for queue in (scheduler.waiting, held) for request in queue}
        if not waiting:
            return None
        deadlines = [pin.deadline for job, pin in state.pins.items() if job not in waiting and pin.deadline > now]
        return min(deadlines) if deadlines else None


class ContinuumRetention(Continuum):
    """Continuum KV lifetime management without its queue or victim policy.

    ThunderAgent already chooses the worker and vLLM's native FCFS scheduler
    already controls card-local admission.  The joint policy must therefore
    consume CPU signals only through KV pin lifetime, rather than silently
    replacing either of those mature scheduling decisions.
    """

    def install(self, scheduler_cls) -> None:
        from vllm.v1.request import RequestStatus

        original_init = scheduler_cls.__init__
        original_add = scheduler_cls.add_request
        original_finish = scheduler_cls._free_request
        original_free = scheduler_cls._free_blocks
        original_schedule = scheduler_cls.schedule
        make_estimator = self._estimator
        vt = self.vt

        def init(scheduler, *args, **kwargs):
            original_init(scheduler, *args, **kwargs)
            if scheduler.scheduler_config.policy != "fcfs":
                raise ValueError("KV retention overlay requires native FCFS")
            if not scheduler.cache_config.enable_prefix_caching:
                raise ValueError("KV retention overlay requires prefix caching")
            scheduler._continuum = state = overlay.ContinuumState(
                scheduler, make_estimator(scheduler), clock=vt.monotonic,
            )
            original_allocate = scheduler.kv_cache_manager.allocate_slots

            def allocate(request, *a, **kw):
                blocks = original_allocate(request, *a, **kw)
                if blocks is None and state.pins:
                    running = request.status.name == "RUNNING"
                    if (running and len(scheduler.running) <= 1) or not scheduler.running:
                        job = max(state.pins, key=lambda j: state.pins[j].deadline)
                        state.release_pin(job, "pressure")
                        if running:
                            while blocks is None:
                                blocks = original_allocate(request, *a, **kw)
                                if blocks is not None or not state.pins:
                                    break
                                job = max(state.pins, key=lambda j: state.pins[j].deadline)
                                state.release_pin(job, "pressure")
                if blocks is not None and request.status.name != "RUNNING":
                    state.estimator.request_admitted(
                        request, retained=request.job_id in state.pins,
                    )
                return blocks

            scheduler.kv_cache_manager.allocate_slots = allocate
            if scheduler.connector is not None:
                lookup = scheduler.connector.get_num_new_matched_tokens

                def matched(request, *a, **kw):
                    result = lookup(request, *a, **kw)
                    if result[0] is None:
                        state.estimator.request_queue_resumed(request)
                    return result

                scheduler.connector.get_num_new_matched_tokens = matched
            print("[continuum-retention] KV retention enabled; native queue preserved",
                  file=overlay.sys.stderr, flush=True)

        def add(scheduler, request):
            active = scheduler._continuum.arrive(request)
            original_add(scheduler, request)
            if not active:
                scheduler.finish_requests(request.request_id, RequestStatus.FINISHED_ABORTED)

        def finish(scheduler, request, *a, **kw):
            scheduler._continuum.finished(request)
            return original_finish(scheduler, request, *a, **kw)

        def free(scheduler, request):
            if scheduler._continuum.retain(request):
                del scheduler.requests[request.request_id]
            else:
                original_free(scheduler, request)

        def schedule(scheduler, *args, **kwargs):
            scheduler._continuum.expire()
            return original_schedule(scheduler, *args, **kwargs)

        scheduler_cls.__init__ = init
        scheduler_cls.add_request = add
        scheduler_cls._free_request = finish
        scheduler_cls._free_blocks = free
        scheduler_cls.schedule = schedule
