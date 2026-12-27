"""Lifetime of Tool reservations from admission through completion or lost delivery."""
from __future__ import annotations

import math
from threading import Lock
from typing import Any

from .control_timing import span, timed_lock, trace_callback
from .measurements import _record_time_span


class ToolReservations:
    """One session ledger shared by Tool callbacks and the peer migration check."""

    __slots__ = ('lock', 'active', 'pending', 'routes', 'samplers', 'cpu_placements')

    def __init__(self):
        self.lock = Lock()
        self.active: dict[str, tuple[int, int]] = {}  # Local and total MiB by execution ID.
        self.pending: set[str] = set()
        self.routes = {}
        self.samplers = {}
        self.cpu_placements: set[str] = set()


def bind_tool_completion(*, reservations: ToolReservations, session_id, coordinator,
                         session_binding, wait_lock, events, lifecycle, access_tracker,
                         priority_domain, prediction_buffer, progress_control, timeline,
                         progress_event, publish_scheduler_tool_event, agent_gaps=None):
    """Bind once per session. Resolve the owner again after waiting for migration."""
    reservation_lock = reservations.lock
    active_reservations = reservations.active
    pending_admissions = reservations.pending
    admitted_routes = reservations.routes
    host_rss_samplers = reservations.samplers
    active_cpu_placements = reservations.cpu_placements

    @trace_callback('tool_completion_timing', events.write, session_id)
    def complete_openclaw_tool(request: dict[str, Any]) -> dict[str, Any]:
        execution_id = str(request["execution_id"])
        logical_identity = {name: request.get(name) for name in (
            'logical_session_id', 'session_key', 'agent_id', 'tool_call_id', 'run_id')
            if request.get(name) is not None}
        timestamp_names = (
            "execution_started_at", "ssh_reaped_at", "execution_completed_at",
        )
        timestamps: dict[str, float] = {}
        for name in timestamp_names:
            value = request.get(name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise RuntimeError(f"completion is missing numeric {name}")
            rendered = float(value)
            if not math.isfinite(rendered):
                raise RuntimeError(f"completion has non-finite {name}")
            timestamps[name] = rendered
        if not (
            timestamps["execution_started_at"]
            <= timestamps["ssh_reaped_at"]
            <= timestamps["execution_completed_at"]
        ):
            raise RuntimeError(
                "completion timestamps do not prove SSH reaped before complete"
            )
        # Release the finished command before acquiring wait_lock:
        # concurrent routing/restoration can need this capacity.
        with timed_lock(reservation_lock, 'reservation'):
            reservation = active_reservations.get(execution_id)
            admitted_route = admitted_routes.get(execution_id)
            host_sampler = host_rss_samplers.get(execution_id)
            if reservation is None or admitted_route is None or host_sampler is None:
                raise RuntimeError(f"completion has no active admission for {execution_id}")
            local_amount, total_amount = reservation
            completion_route = (
                request.get("endpoint_sandbox_id"),
                request.get("endpoint_epoch"),
                request.get("endpoint_host"),
                request.get("endpoint_port"),
            )
            expected_route = (
                admitted_route.sandbox_id, admitted_route.epoch,
                admitted_route.host, admitted_route.port,
            )
            if completion_route != expected_route:
                raise RuntimeError(
                    "completion endpoint does not match its admission: "
                    f"expected={expected_route!r} got={completion_route!r}"
                )
            if access_tracker is not None:
                access_tracker.finish(lifecycle, execution_id)
            active_reservations.pop(execution_id)
            admitted_routes.pop(execution_id)
            host_rss_samplers.pop(execution_id)
            with span('sampler.stop'):
                host_observation = host_sampler.stop()
            tool_seconds = timestamps["execution_completed_at"] - timestamps["execution_started_at"]
            succeeded = int(request.get("exit_code", 1)) == 0
            status = "ok" if succeeded else "error"
            with span('lifecycle.complete'):
                report = lifecycle.complete_first_tool_after_restore(
                    execution_id, tool_seconds=tool_seconds, status=status)
            with span('prediction.update'):
                prediction_buffer.complete(execution_id, host_observation)
            with span('admission.release'):
                (session_binding.domain.coordinator if session_binding else coordinator).release(
                    session_id, local_amount, total_mib=total_amount,
                )
            with span('cpu.release'):
                if execution_id in active_cpu_placements:
                    priority_domain.release_tool_call(execution_id)
                    active_cpu_placements.remove(execution_id)
            if progress_control:
                progress_control.event(session_id, 'complete', execution_id)
            _record_time_span(
                timeline, "tool.operation",
                timestamps["execution_started_at"],
                timestamps["execution_completed_at"],
                role="tool", operation=str(request.get("operation") or "exec"),
                execution_id=execution_id,
                execution_scope=str(request.get('execution_scope') or 'agent-tool'),
                service_seconds=tool_seconds, status=status,
            )

        # Another active/pending request retains the existing active
        # mark and owns the eventual idle transition. Do not wait for
        # its routing/restore merely to publish True again.
        with timed_lock(reservation_lock, 'reservation_idle_check'):
            needs_idle_update = not (active_reservations or pending_admissions)
        if needs_idle_update:
            # Recheck after acquiring the lifecycle lock: an admission
            # can arrive since the first check. Never invert these locks.
            with timed_lock(wait_lock, 'lifecycle_idle'), timed_lock(reservation_lock, 'reservation_idle'):
                (session_binding.domain.coordinator if session_binding else coordinator).set_tool_active(
                    session_id,
                    bool(active_reservations or pending_admissions),
                )
        if report is not None:
            events.write({"event": "first_tool_after_restore", "session_id": session_id, **report})
        publish_scheduler_tool_event(execution_id, 'tool.finished')
        if agent_gaps is not None and (request.get('execution_scope') or 'agent-tool') == 'agent-tool':
            agent_gaps.mark('tool_completed')
        events.write({"event": "tool_completed", "session_id": session_id,
                      "execution_id": execution_id,
                      "execution_scope": str(request.get('execution_scope') or 'agent-tool'),
                      **logical_identity,
                      "exit_code": request.get("exit_code"),
                      "execution_started_at": timestamps["execution_started_at"],
                      "execution_completed_at": timestamps["execution_completed_at"],
                      "ssh_reaped_at": timestamps["ssh_reaped_at"],
                      "endpoint_epoch": expected_route[1]})
        return {"status": "COMPLETED"}

    def abandon_openclaw_tool(
        request: dict[str, Any], _admission: dict[str, Any],
    ) -> None:
        """Release an admission whose HTTP response was not delivered."""
        execution_id = str(request["execution_id"])
        progress_event('complete', execution_id)
        with reservation_lock:
            reservation = active_reservations.pop(execution_id, None)
            admitted_routes.pop(execution_id, None)
            host_sampler = host_rss_samplers.pop(execution_id, None)
            if reservation is None or host_sampler is None:
                raise RuntimeError(
                    f"abandoned admission has no active reservation for {execution_id}"
                )
            local_amount, total_amount = reservation
            host_sampler.stop()
            if access_tracker is not None:
                access_tracker.finish(lifecycle, execution_id, cancelled=True)
            report = lifecycle.complete_first_tool_after_restore(
                execution_id, tool_seconds=0.0,
                status="admission_response_lost",
            )
            (session_binding.domain.coordinator if session_binding else coordinator).release(
                session_id, local_amount, total_mib=total_amount,
            )
            if execution_id in active_cpu_placements:
                priority_domain.release_tool_call(execution_id)
                active_cpu_placements.remove(execution_id)
        with wait_lock, reservation_lock:
            (session_binding.domain.coordinator if session_binding else coordinator).set_tool_active_if_registered(
                session_id,
                bool(active_reservations or pending_admissions),
            )
        if report is not None:
            events.write({
                "event": "first_tool_after_restore",
                "session_id": session_id, **report,
            })
        events.write({
            "event": "tool_admission_abandoned",
            "session_id": session_id,
            "execution_id": execution_id,
            "reason": "response_connection_lost",
            "released_memory_mib": total_amount,
        })

    return complete_openclaw_tool, abandon_openclaw_tool
