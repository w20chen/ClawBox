"""Runtime recovery, GPU-triggered pair prewarm and model response delivery."""
from __future__ import annotations

from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from threading import Event, Lock
import time
from typing import Any, Callable

from .admission import cancellable_admission
from .control_timing import timed_lock, trace_scope
from .measurements import _record_time_span
from .policy import PolicyEventExecutor
from .scheduler_signals import SchedulerSignals
from .session_binding import SessionBinding, SessionResources, tool_lifecycle_lock
from .spec import EvictionPolicy, ReclamationPolicy


@dataclass(slots=True, eq=False)
class ModelWait:
    """One session's model callbacks. Keep the Tool gate separate from Runtime delivery."""

    session_id: str
    session: SessionResources
    runtime_lifecycle: Any
    lifecycle: Any
    runtime_snapshot_enabled: bool
    session_binding: SessionBinding | None
    events: Any
    policy_events: PolicyEventExecutor
    signals: SchedulerSignals
    timeline: dict[str, Any]
    wait_lock: Lock
    tool_prewarm_gate: Lock
    prewarm_stopping: Event
    arm_cancel: Event | None
    progress_event: Callable
    restore: Callable
    reconnect_relay: Callable
    observe_openclaw_agent_pid: Callable
    prepare_restored_tool: Callable
    wait_states: dict[str, dict[str, Any]] = field(default_factory=dict)
    agent_pid_before_pause: int | None = None
    generated_model_requests: set[str] = field(default_factory=set)
    generated_model_requests_lock: Lock = field(default_factory=Lock)
    _consumes_gpu_signals: bool = field(init=False)

    def __post_init__(self) -> None:
        # Peer migration changes the memory domain. The arm's policy is frozen.
        self._consumes_gpu_signals = self.session.arm.policy.consumes_gpu_signals

    def pause_for_model_wait(self, event: dict[str, Any]) -> None:
        if self.arm_cancel is not None and self.arm_cancel.is_set():
            return
        try:
            # Recheck live pressure; the queued event may be stale.
            # Candidate selection/claim shares the Tool admission lock.
            pressure = self.session.coordinator.blocked_demand_pressure()
            if pressure:
                self.session.coordinator.relieve_pressure(
                    context='global_reclaim' if pressure == 'global' else 'idle_reclaim')
        except Exception as exc:
            self.events.write({"event": "policy_event_failed", "session_id": self.session_id,
                          "operation": "pause", "error": str(exc),
                          "error_type": type(exc).__name__})
            raise

    def restore_runtime_locked(
        self, event: dict[str, Any], *, phase: str, speculative: bool = False,
        tool_requested: bool = False,
    ) -> None:
        """Restore Runtime while the caller holds ``self.wait_lock``."""
        if not self.runtime_snapshot_enabled or self.runtime_lifecycle.resident:
            if tool_requested:
                self._start_response_tool(str(event["request_id"]))
            return
        started = time.time()
        resume_started_monotonic = time.monotonic()
        runtime_forecast = self.session.coordinator.runtime_restore_forecast(
            self.session_id, speculative=speculative)
        if runtime_forecast is not None:
            eta = runtime_forecast['remaining_s']
            self.events.write({'event': 'runtime_restore_forecast', 'session_id': self.session_id,
                          'request_id': event.get('request_id'),
                          'turn_id': max(1, self.signals.turn), **runtime_forecast})
            self.signals.publish(
                'runtime.restore_eta', turn_id=max(1, self.signals.turn),
                remaining_s=eta, valid_for_s=max(1., eta),
            )
        agent_pid_before = self.agent_pid_before_pause
        self.restore(
            self.session.arm, self.session_id, self.runtime_lifecycle, self.session.coordinator, self.events,
            role="runtime", speculative=speculative,
        )
        ready_started_monotonic = time.monotonic()
        if tool_requested:
            self._start_response_tool(str(event["request_id"]))
        relay_started = time.time()
        relay_result = self.reconnect_relay()
        if relay_result.exit_code:
            raise RuntimeError(
                "Runtime model relay checkpoint notification failed: "
                f"{relay_result.stderr[-1000:]}"
            )
        relay_finished = time.time()
        _record_time_span(
            self.timeline, "model.relay_reconnect",
            relay_started, relay_finished,
            role="runtime", operation="model_relay_reconnect",
            execution_id=str(event.get("request_id") or ""),
        )
        pid_started = time.monotonic()
        agent_pid_after = self.observe_openclaw_agent_pid(
            f"after_runtime_restore_{phase}"
        )
        self.events.write({
            "event": "model_relay_reconnected",
            "session_id": self.session_id,
            "request_id": event.get("request_id"),
            "service_seconds": max(0.0, relay_finished - relay_started),
            "pid_check_seconds": time.monotonic() - pid_started,
        })
        if agent_pid_before is not None and agent_pid_before != agent_pid_after:
            raise RuntimeError(
                "OpenClaw agent PID changed across Runtime pause/restore: "
                f"{agent_pid_before} -> {agent_pid_after}"
            )
        finished = time.time()
        # Runtime restore can commit a peer migration. Charge readiness to the new owner.
        ready_at = time.monotonic()
        self.session.coordinator.observe_restore_ready(
            self.session_id, 'runtime', ready_at - ready_started_monotonic,
            total_seconds=ready_at - resume_started_monotonic,
            speculative=speculative, ready_at=ready_at,
        )
        self.signals.publish('runtime.ready', turn_id=max(1, self.signals.turn))
        if self.session_binding is not None:
            self.events.write(self.session_binding.event('session_runtime_resume_ready',
                role='runtime', request_id=event.get('request_id'),
                service_seconds=time.monotonic()-resume_started_monotonic,
                agent_pid=agent_pid_after))
        self.wait_states.setdefault(str(event["request_id"]), {}).update({
            "runtime_restore_started_at": started,
            "runtime_restore_completed_at": finished,
            "runtime_restore_request_id": event.get("request_id"),
            "runtime_agent_pid_after_restore": agent_pid_after,
            "runtime_agent_pid_before_pause": agent_pid_before,
        })

    def _start_response_tool(self, request_id: str) -> None:
        """Overlap a confirmed Tool restore with Runtime reconnect and dispatch."""
        queue = self.policy_events.preparation
        arm = self.session.arm
        if (queue is None or self.session_binding is not None or self.lifecycle.resident
                or arm.policy.gpu_prewarm != 'eta'
                or arm.policy.snapshot_timing.admission_mode != 'queued'):
            return

        def stopping():
            return (self.prewarm_stopping.is_set()
                    or (self.arm_cancel is not None and self.arm_cancel.is_set()))

        def restore_tool():
            if stopping():
                return
            self.events.write({'event': 'response_tool_restore_started',
                               'session_id': self.session_id, 'request_id': request_id})
            started = time.monotonic()
            with cancellable_admission(stopping):
                self.restore(arm, self.session_id, self.lifecycle, self.session.coordinator,
                             self.events, role='tool', speculative=False)
            # Do not run the SSH check against a Runtime still reconnecting.
            # Tool admission joins the gate before acquiring this lock.
            with self.wait_lock:
                if stopping():
                    return
            self.prepare_restored_tool(request_id=request_id, on_response=True)
            self.events.write({'event': 'response_tool_restore_ready',
                               'session_id': self.session_id, 'request_id': request_id,
                               'elapsed_seconds': time.monotonic() - started})

        # We hold wait_lock. Never wait for a concurrent ETA worker that needs
        # it. A successful submission owns the plain Lock through both probes,
        # even if the executor cancels the future before it can start.
        gate = self.tool_prewarm_gate
        if stopping() or not gate.acquire(blocking=False):
            return
        future = None
        try:
            if self.lifecycle.resident:
                return
            future = queue.try_response((self.session_id, request_id),
                                        arm.sandbox.memory_mib, restore_tool)
        finally:
            if future is None:
                gate.release()
            else:
                future.add_done_callback(lambda _: gate.release())

    def on_model_request_started(self, event: dict[str, Any]) -> None:
        """Register actual waiting synchronously; enqueue only blocking policy work."""
        request_id = str(event.get("request_id"))
        turn_id = int(event.get('replay_index', 0)) + 1
        self.signals.start_turn(turn_id)
        self.progress_event('model_start', request_id)
        with tool_lifecycle_lock(self.tool_prewarm_gate, self.wait_lock), self.generated_model_requests_lock:
            if request_id in self.generated_model_requests:
                return
            self.wait_states.setdefault(request_id, {}).update(request_id=request_id,
                              request_started_at=event.get("request_started_at"))
            if self.session.arm.policy.eviction in {EvictionPolicy.WAIT_AWARE_PRESSURE, EvictionPolicy.GPU_AWARE_PRESSURE}:
                self.session.coordinator.begin_model_wait(self.session_id, request_id)
        self.events.write({
            "event": "model_wait_started",
            "session_id": self.session_id,
            "request_id": request_id,
            "request_started_at": event.get("request_started_at"),
            "oracle_model_wait_seconds": event.get("oracle_model_wait_seconds"),
            "oracle_model_wait_source": event.get("oracle_model_wait_source"),
        })
        if self.session.arm.policy.reclamation is not ReclamationPolicy.RESIDENT:
            self.policy_events.submit_coalesced(
                (self.session.coordinator, "memory-pressure"),
                self.pause_for_model_wait, event,
            )

    def _idle_prewarm_fits(self, plan: dict, checks: dict) -> bool:
        # Runtime and Tool reserve in sequence. Checking the larger request
        # against one observation covers both individual preflight checks.
        arm = self.session.arm
        amount = 0
        for estimate in plan['estimates']:
            if estimate['role'] == 'runtime':
                vm, size = self.runtime_lifecycle, arm.runtime.memory_mib
            else:
                vm, size = self.lifecycle, arm.sandbox.memory_mib
            amount = max(amount, arm.resources.lifecycle_reservation_mib(size, restoring=vm))
        return self.session.coordinator.idle_restore_fits(self.session_id, amount, checks)

    def prewarm_pair_from_gpu(self, event: dict[str, Any], *, runtime_only: bool = False) -> int | None:
        """Report newly resident MiB on deferral, or None on full completion."""
        if self.prewarm_stopping.is_set() or (self.arm_cancel is not None and self.arm_cancel.is_set()):
            return 0
        request_id = str(event["request_id"])
        trigger = str(event["event"])
        operation = f"gpu_{trigger}"
        arm = self.session.arm
        timing = arm.policy.snapshot_timing
        queued_admission = timing is not None and timing.admission_mode == 'queued'
        # Do not hold wait_lock while an already-claimed checkpoint finishes.
        if not self.session.coordinator.wait_for_gpu_prewarm(self.session_id, request_id):
            return 0
        if self.arm_cancel is not None and self.arm_cancel.is_set():
            return 0
        with self.tool_prewarm_gate, ExitStack() as runtime_phase, cancellable_admission(
                (lambda: self.prewarm_stopping.is_set()
                 or (self.arm_cancel is not None and self.arm_cancel.is_set()))
                if queued_admission else None):
            runtime_phase.enter_context(self.wait_lock)
            if self.prewarm_stopping.is_set():
                return 0
            with self.generated_model_requests_lock:
                if request_id not in self.wait_states or request_id in self.generated_model_requests:
                    return 0
            if not self.session.coordinator.wait_for_gpu_prewarm(self.session_id, request_id, claim=True):
                return 0
            self.events.write({"event": "gpu_pair_prewarm_started", "session_id": self.session_id,
                          "request_id": request_id, "source": event.get("source"),
                          "trigger": trigger, "gpu_virtual_time": event.get("t"),
                          "admission_mode": "queued" if queued_admission else "idle_only"})
            # Runtime chooses the pair's resume placement first when
            # peer placement is enabled. Tool then uses that domain.
            restoring_runtime = (self.runtime_snapshot_enabled
                                 and not self.runtime_lifecycle.resident)
            self.restore_runtime_locked(event, phase=operation, speculative=True)
            if runtime_only:
                # A model response needs Runtime first. Release this worker and
                # keep only its configured charge. A later fresh forecast may
                # schedule Tool independently, or the next command restores it.
                self.events.write({
                    "event": "gpu_tool_prewarm_deferred", "session_id": self.session_id,
                    "request_id": request_id, "reason": "runtime_first",
                    "runtime_ready": self.runtime_lifecycle.resident, "tool_ready": False,
                })
                return arm.runtime.memory_mib if restoring_runtime else 0
            if not self.lifecycle.resident:
                # Keep the Tool gate through bridge readiness. Once the
                # Runtime relay is reconnected the HTTP producer can
                # deliver the response independently. Peer moves still
                # need pair-wide serialization for placement changes.
                if self.session_binding is None:
                    runtime_phase.close()
                    self.events.write({"event": "prewarm_runtime_released",
                                  "session_id": self.session_id, "request_id": request_id})
                arm = self.session.arm
                reservation_mib = arm.resources.lifecycle_reservation_mib(
                    arm.sandbox.memory_mib, restoring=self.lifecycle,
                )
                admission = (None if queued_admission else self.session.coordinator.restore_queue_observation(
                    self.session_id, reservation_mib,
                ))
                if admission is not None and admission["blocked"]:
                    self.events.write({
                        "event": "gpu_tool_prewarm_deferred",
                        "session_id": self.session_id,
                        "request_id": request_id,
                        "source": event.get("source"),
                        "trigger": trigger,
                        "reason": "restore_admission_blocked",
                        "runtime_ready": self.runtime_lifecycle.resident,
                        "tool_ready": False,
                        "admission": admission,
                    })
                    # Residency uses configured capacity, even for lazy restore.
                    return arm.runtime.memory_mib if restoring_runtime else 0
                started = time.time()
                self.restore(
                    arm, self.session_id, self.lifecycle, self.session.coordinator, self.events,
                    role="tool", speculative=True,
                )
                self.prepare_restored_tool(request_id=request_id)
                finished = time.time()
                if self.session_binding is None:
                    runtime_phase.enter_context(self.wait_lock)
                self.wait_states.setdefault(request_id, {}).update(restore_request_id=request_id,
                                  restore_started_at=started, restore_completed_at=finished)
                _record_time_span(self.timeline, "model.tool_prewarm", started, finished,
                                  role="tool", operation=operation,
                                  execution_id=request_id)
            self.session.coordinator.complete_gpu_prewarm(self.session_id, request_id)
            self.events.write({"event": "gpu_pair_prewarm_ready", "session_id": self.session_id,
                          "request_id": request_id, "source": event.get("source"),
                          "trigger": trigger, "gpu_virtual_time": event.get("t")})

    def on_model_signal(self, event: dict[str, Any]) -> None:
        if not self._consumes_gpu_signals or (self.arm_cancel is not None and self.arm_cancel.is_set()):
            return
        request_id = str(event["request_id"])
        decision = self.session.coordinator.observe_gpu_signal(self.session_id, request_id, event)
        # The client owns the buffered transport timestamp log. Keep
        # the same phase/edge/summary observations there instead of
        # duplicating every queue-rank refresh on disk.
        should_log = decision.get("should_log", True)
        event["_clawbox_log_signal"] = should_log
        event["_clawbox_queued_observations_suppressed"] = decision.get(
            "queued_observations_suppressed", 0,
        )
        if should_log:
            self.events.write({
                "event": "gpu_policy_observation", "session_id": self.session_id,
                "request_id": event["request_id"], "signal": event["event"],
                "signal_sequence": event.get("signal_sequence"), "decision": decision,
            })
        should_prewarm = decision.get("should_prewarm")
        if self.policy_events.preparation is not None and decision.get('accepted'):
            timing = self.session.arm.policy.snapshot_timing
            # The response can arrive after signal acceptance, even during
            # the log write. Serialize insertion with publication of the
            # response so that cancellation is always the last queue action.
            with self.generated_model_requests_lock:
                if request_id in self.generated_model_requests or self.prewarm_stopping.is_set():
                    return
                self.policy_events.preparation.submit(
                    (self.session_id, request_id),
                    lambda rid=request_id: self.session.coordinator.prewarm_plan(self.session_id, rid),
                    lambda ev=dict(event), runtime_only=False: self.prewarm_pair_from_gpu(
                        ev, runtime_only=runtime_only),
                    idle_check=self._idle_prewarm_fits if timing.admission_mode == 'idle_only' else None,
                    runtime_mib=(self.session.arm.runtime.memory_mib
                                 if self.session_binding is None and self.runtime_snapshot_enabled
                                 and timing.admission_mode == 'queued'
                                 and timing.prewarm_forecast == 'pressure' else 0),
                )
        elif should_prewarm:
            self.policy_events.submit_coalesced(
                (self.session_id, "gpu_prewarm", request_id), self.prewarm_pair_from_gpu, event,
            )
        if not should_prewarm and decision.get("should_recheck_pressure"):
            # Pressure and victim selection belong to the memory domain, not
            # the signaling session. Share the same trailing-edge scan used by
            # model-start notifications instead of enqueueing one global scan
            # for every session whose forecast changes.
            self.policy_events.submit_coalesced(
                (self.session.coordinator, "memory-pressure"), self.pause_for_model_wait, event,
            )

    def before_model_response_ready(self, step: int | None, message: dict[str, Any],
                                    event: dict[str, Any]) -> dict[str, Any]:
        # Restore admission runs outside the Tool HTTP callbacks. Give
        # it its own timing scope so real resource waits do not vanish
        # into the model-return residual when detailed tracing is off.
        with trace_scope('model_response_timing', self.events.write, self.session_id,
                         request_id=event.get('request_id'), model_step=step):
            return self.prepare_model_response(step, message, event)

    def prepare_model_response(self, step: int | None, message: dict[str, Any],
                               event: dict[str, Any]) -> dict[str, Any]:
        request_id = str(event.get("request_id"))
        self.progress_event('model_end', request_id)
        response_ready_monotonic = time.monotonic()
        binding = self.session_binding
        # Publish generation before waiting for the lifecycle lock.
        # A queued eager-pause callback must not start checkpointing a
        # Runtime after its model response already exists.
        with self.generated_model_requests_lock:
            self.generated_model_requests.add(request_id)
        if self.policy_events.preparation is not None:
            self.policy_events.preparation.cancel((self.session_id, request_id))
        publish_started = time.monotonic()
        # Binding.commit may move this wait before SessionResources refreshes.
        # Detach its timing record and publish the response in one lock turn.
        with binding.lock if binding else nullcontext():
            owner = binding.domain.coordinator if binding else self.session.coordinator
            snapshot_outcome = owner.complete_model_wait(
                self.session_id, request_id,
                response_at=response_ready_monotonic if self.session.arm.policy.snapshot_timing is not None else None,
            )
        published = time.monotonic()
        self.events.write({
            "event": "model_response_ready",
            "response_received_monotonic_s": response_ready_monotonic,
            "complete_model_wait_seconds": published - publish_started,
            "session_id": self.session_id,
            "request_id": request_id,
            "model_step": step,
        })
        # A paused Runtime cannot receive the pending HTTP response.
        # Restore it synchronously in the gateway producer before the
        # response becomes visible to OpenClaw. Only a generated Tool call
        # can start late preparation. An ordinary answer leaves Tool paused.
        with timed_lock(self.wait_lock, 'model_response.lifecycle'):
            for vm, prefix in ((self.lifecycle, ""), (self.runtime_lifecycle, "runtime_")):
                timing = vm.checkpoint_since(float(event["request_started_at"]))
                if timing is not None:
                    self.wait_states.setdefault(str(event["request_id"]), {}).update({
                        prefix + "pause_request_id": request_id,
                        prefix + "pause_started_at": timing[0],
                        prefix + "pause_completed_at": timing[1],
                    })
            self.restore_runtime_locked(
                event, phase="response",
                tool_requested=any(
                    isinstance(call, dict) and isinstance(call.get('function'), dict)
                    and call['function'].get('name') in ('exec', 'read', 'write', 'edit', 'apply_patch')
                    for call in message.get('tool_calls') or ()),
            )
            if self.session.arm.policy.snapshot_timing is not None:
                self.events.write({'event': 'snapshot_response_timing', 'session_id': self.session_id,
                              'request_id': request_id, **snapshot_outcome,
                              'response_to_runtime_ready_seconds': time.monotonic() - response_ready_monotonic})
            started = float(event["request_started_at"])
            generated = float(event["model_generated_at"])
            actual_wait = max(0.0, generated - started)
            request_state = self.wait_states.get(request_id, {})
            return {
                "request_id": event.get("request_id"),
                "model_step": step,
                "runtime_snapshot_enabled": self.runtime_snapshot_enabled,
                "tool_snapshot_performed": (
                    str(request_state.get("pause_request_id")) == request_id
                ),
                "runtime_snapshot_performed": (
                    str(request_state.get("runtime_pause_request_id")) == request_id
                ),
                "actual_wait_seconds": actual_wait,
                "tool_pause_started_at": request_state.get("pause_started_at"),
                "tool_pause_completed_at": request_state.get("pause_completed_at"),
                "restore_started_at": request_state.get("restore_started_at"),
                "restore_completed_at": request_state.get("restore_completed_at"),
                "runtime_pause_started_at": request_state.get(
                    "runtime_pause_started_at"
                ),
                "runtime_pause_completed_at": request_state.get(
                    "runtime_pause_completed_at"
                ),
                "runtime_restore_started_at": request_state.get(
                    "runtime_restore_started_at"
                ),
                "runtime_restore_completed_at": request_state.get(
                    "runtime_restore_completed_at"
                ),
                "runtime_agent_pid_before_pause": request_state.get(
                    "runtime_agent_pid_before_pause"
                ),
                "runtime_agent_pid_after_restore": request_state.get(
                    "runtime_agent_pid_after_restore"
                ),
                "tool_call_count": len(message.get("tool_calls") or []),
            }
