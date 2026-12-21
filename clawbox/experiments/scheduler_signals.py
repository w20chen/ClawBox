"""Publish one session's Runtime and Tool signals to the GPU scheduler."""
from __future__ import annotations

import concurrent.futures
import math
import time
import weakref
from threading import Lock
from typing import Any

from .exec_eta import CHECK_SECONDS, SILENT_REMAINING, ExecEtaPolicy, remaining_at_p50, revision


def live_tool_bridge_enabled(*, requested: bool, backend: str, collaboration: str) -> bool:
    """Select the authoritative Tool progress path for supported GPU policies."""
    return requested and backend == 'serving_sim' and collaboration in {'joint-kv', 'cpu-kv'}


def _clawtune_tool_progress_update(
    message: dict[str, Any], *, received_at: float, finishing_lead_s: float,
) -> dict[str, Any] | None:
    """Age one fresh launcher ETA exactly once and classify finishing."""
    if message.get('type') != 'execution.progress':
        return None
    payload = message.get('payload') or {}
    execution_id = str((message.get('identity') or {}).get('execution_id') or '')
    remaining_ms = payload.get('remaining_duration_ms')
    observed_at = message.get('observed_at')
    if (not execution_id or not isinstance(remaining_ms, (int, float))
            or isinstance(remaining_ms, bool) or not math.isfinite(float(remaining_ms))
            or remaining_ms <= 0 or not isinstance(observed_at, (int, float))
            or isinstance(observed_at, bool) or not math.isfinite(float(observed_at))):
        return None
    source_age = max(0., received_at - float(observed_at))
    remaining = max(.001, float(remaining_ms) / 1000. - source_age)
    expires_at = message.get('expires_at')
    if expires_at is not None and (not isinstance(expires_at, (int, float))
                                   or isinstance(expires_at, bool) or not math.isfinite(expires_at)
                                   or expires_at <= received_at):
        return None
    valid_for = max(.05, expires_at - received_at) if expires_at is not None else 2.
    return {
        'execution_id': execution_id,
        'observed_at': float(observed_at),
        'remaining_s': remaining,
        'valid_for_s': valid_for,
        'finishing': remaining <= finishing_lead_s,
    }


def _scheduler_signal_required(collaboration_policy: str, event: str) -> bool:
    """Every router needs actual session teardown, even without coordination."""
    if event in {'program.finished', 'program.cancelled'}:
        return True
    return collaboration_policy in {'joint-kv', 'cpu-kv'} and event not in {'turn.started', 'tool.started'}


class SchedulerSignals:
    """Keep turn and Tool identities stable even when the CPU pair migrates."""

    __slots__ = (
        'client', 'binding', 'session_id', 'events', 'collaboration', 'settings',
        'coordinated', 'live_bridge', 'progress_event', 'lock', 'turn', 'sequence', 'tools',
        'forecasts', 'sent', 'progress_updates', 'handoff_update', 'terminal',
        'exec_eta', 'exec_pending', '__weakref__',
    )

    def __init__(self, *, client, binding, session_id, events, collaboration,
                 settings, live_bridge, progress_event, exec_eta=ExecEtaPolicy()):
        self.client = client
        self.binding = binding
        self.session_id = session_id
        self.events = events
        self.collaboration = collaboration
        self.coordinated = client is not None and collaboration in {'joint-kv', 'cpu-kv'}
        self.settings = settings
        self.live_bridge = live_bridge
        self.progress_event = progress_event
        self.lock = Lock()
        self.turn = 0
        self.sequence = 0
        self.tools: dict[str, tuple[int, int, str]] = {}
        self.forecasts: dict[str, float] = {}
        self.exec_eta = exec_eta
        self.exec_pending = {} if exec_eta.enabled else None
        self.sent: set[tuple[str, str]] = set()
        # Last observation, raw deadline, smoothed pytest ETA and first forwarding time.
        self.progress_updates: dict[str, tuple[float, float, float | None, float]] = {}
        self.handoff_update: tuple[float, float] | None = None
        self.terminal = False

    def publish(
        self, event: str, *, wait: bool = False, **fields: Any,
    ) -> dict[str, Any] | concurrent.futures.Future | None:
        with self.lock:
            return self._publish_locked(event, wait=wait, **fields)

    def _publish_locked(
        self, event: str, *, wait: bool = False, **fields: Any,
    ) -> dict[str, Any] | concurrent.futures.Future | None:
        if self.client is None:
            return None
        if not _scheduler_signal_required(self.collaboration, event):
            return None
        information = self.settings.gpu_scheduler_information
        forecasts = {'handoff.forecast', 'runtime.restore_eta'}
        progress = {'tool.progress', 'tool.finishing'}
        if ((information == 'completion' and event in forecasts | progress)
                or (information == 'duration' and event in progress)):
            self.events.write({
                'event': 'gpu_scheduler_information_filtered',
                'session_id': self.session_id, 'signal': event,
                'information': information,
            })
            return None
        # A late SSH completion can arrive after the simulator acknowledged
        # cancellation. Preserve local accounting without reopening the program.
        if self.terminal:
            self.events.write({
                'event': 'gpu_scheduler_signal_dropped', 'session_id': self.session_id,
                'signal': event, 'reason': 'program_already_terminal',
            })
            return None
        method = (self.client.scheduler_signal if wait
                  else self.client.submit_scheduler_signal)
        queued_at = time.monotonic()
        result = method(
            trace_id=self.binding['trace_id'], program_id=self.session_id,
            event=event, **fields,
        )
        def record(delivery: dict[str, Any]) -> None:
            accepted = delivery.get('accepted') is True
            self.events.write({
                'event': ('gpu_scheduler_signal' if accepted
                          else 'gpu_scheduler_signal_dropped'),
                'session_id': self.session_id, 'signal': event,
                'revision': delivery.get('revision'),
                'delivery_seconds': time.monotonic() - queued_at,
                **({'client_timing': delivery['client_timing']}
                   if isinstance(delivery.get('client_timing'), dict) else {}),
                **({'reason': delivery.get('reason')} if not accepted else {}),
                **{name: value for name, value in fields.items()
                   if name in {'turn_id', 'tool_call_id', 'tool_names',
                               'remaining_s', 'valid_for_s', 'max_delivery_s', 'completed'}},
            })
        if wait:
            record(result)
        else:
            def completed(future: concurrent.futures.Future) -> None:
                try:
                    record(future.result())
                except Exception as exc:
                    self.events.write({
                        'event': 'gpu_scheduler_signal_failed',
                        'session_id': self.session_id, 'signal': event,
                        'delivery_seconds': time.monotonic() - queued_at,
                        'error_type': type(exc).__name__, 'error': str(exc),
                    })
            result.add_done_callback(completed)
        return result

    def start_turn(self, turn_id: int) -> None:
        with self.lock:
            self.turn = max(self.turn, turn_id)

    def tool_identity(self, execution_id: str, tool_name: str) -> tuple[int, int, str]:
        with self.lock:
            identity = self.tools.get(execution_id)
            if identity is None:
                self.sequence += 1
                identity = (max(1, self.turn), self.sequence, tool_name)
                self.tools[execution_id] = identity
            return identity

    def forecast_tool(self, execution_id: str, identity: tuple[int, int, str],
                      duration: float, *, p90_ms: float | None = None,
                      public_tail: float | None = None, has_adapter: bool = False) -> None:
        # With live progress, anchor the historical estimate at actual start.
        # Admission can precede execution by seconds under load.
        if self.live_bridge:
            self.forecasts[execution_id] = duration
            if has_adapter:
                if self.exec_eta.silent and SILENT_REMAINING > self.exec_eta.horizon:
                    self.exec_pending[execution_id] = (
                        max(CHECK_SECONDS, duration), SILENT_REMAINING, 'silent_exec_eta')
            elif self.exec_eta.conditional and duration <= CHECK_SECONDS and public_tail is not None:
                if public_tail > self.exec_eta.horizon:
                    self.exec_pending[execution_id] = (CHECK_SECONDS, public_tail, 'conditional_exec_eta')
            elif self.exec_eta.p90 and p90_ms is not None:
                tail = remaining_at_p50(duration, p90_ms, self.exec_eta.horizon)
                if tail is not None:
                    self.exec_pending[execution_id] = (duration, tail, 'p90_exec_eta')
        else:
            self._publish_forecast(identity, duration)

    def _publish_forecast(self, identity: tuple[int, int, str], remaining: float) -> None:
        turn_id, tool_call_id, tool_name = identity
        self.publish(
            'handoff.forecast', turn_id=turn_id, tool_call_id=tool_call_id,
            tool_names=[tool_name], remaining_s=remaining, valid_for_s=max(1., remaining),
        )

    @staticmethod
    def _revise_exec(owner, execution_id, tail, deadline, event):
        # Long timers must not keep a terminated session and its VM resources alive.
        self = owner()
        if self is None:
            return
        with self.lock:
            turn, call, name = self.tools[execution_id]
            if (self.terminal or turn != self.turn or execution_id in self.progress_updates
                    or (execution_id, 'tool.finished') in self.sent):
                return
            update = revision(tail, max(0., self.client.loop.time() - deadline), self.exec_eta.horizon,
                              extend=self.settings.extend_exec_eta and event != 'silent_exec_eta')
            if update:
                self._publish_locked('handoff.forecast', turn_id=turn, tool_call_id=call,
                                     tool_names=[name], **update)
                self.events.write(dict(event=event, session_id=self.session_id,
                                       execution_id=execution_id, turn_id=turn, tool_call_id=call,
                                       **update))

    def tool_event(
        self, execution_id: str, event: str, *, remaining_s: float | None = None,
        valid_for_s: float | None = None,
    ) -> None:
        if not self.coordinated:
            return
        with self.lock:
            self._tool_event_locked(execution_id, event, remaining_s, valid_for_s)

    def _tool_event_locked(self, execution_id: str, event: str,
                           remaining_s: float | None, valid_for_s: float | None,
                           *, max_delivery_s: float | None = None) -> None:
        marker = (execution_id, event)
        repeatable = event == 'tool.progress'
        if not repeatable and marker in self.sent:
            return
        if event == 'tool.finished':
            self.progress_updates.pop(execution_id, None)
            if self.exec_pending:
                self.exec_pending.pop(execution_id, None)
        identity = self.tools.get(execution_id)
        if identity is None:
            self.sequence += 1
            identity = (max(1, self.turn), self.sequence, 'exec')
            self.tools[execution_id] = identity
        turn_id, tool_call_id, tool_name = identity
        fields: dict[str, Any] = dict(
            turn_id=turn_id, tool_call_id=tool_call_id,
            tool_names=[tool_name],
        )
        if remaining_s is not None:
            fields.update(remaining_s=max(0., float(remaining_s)),
                          valid_for_s=max(.05, float(
                              remaining_s if valid_for_s is None else valid_for_s
                          )))
        if max_delivery_s is not None:
            fields['max_delivery_s'] = max_delivery_s
        self._publish_locked(event, **fields)
        if not repeatable:
            self.sent.add(marker)

    def clawtune_signal(self, message: dict[str, Any]) -> None:
        """Translate fresh ClawTune evidence into scheduler protocol 1."""
        kind = message.get('type')
        payload = message.get('payload') or {}
        observed_at = float(message.get('observed_at', time.time()))
        received_at = time.time()
        source_age = max(0., received_at - observed_at)
        expires_at = message.get('expires_at')
        valid_for = (max(.05, float(expires_at) - received_at)
                     if isinstance(expires_at, (int, float)) else 2.)
        if self.coordinated and kind == 'session.handoff_forecast':
            remaining_ms = payload.get('remaining_ms')
            if (isinstance(remaining_ms, (int, float))
                    and not isinstance(remaining_ms, bool)
                    and math.isfinite(float(remaining_ms)) and remaining_ms > 0):
                remaining = max(.001, float(remaining_ms) / 1000. - source_age)
                due = received_at + remaining
                with self.lock:
                    previous = self.handoff_update
                    publish = (
                        previous is None
                        or abs(due - previous[1]) >= self.settings.progress_min_delta_seconds
                        or observed_at - previous[0] >= self.settings.progress_min_interval_seconds
                    )
                    if publish:
                        self.handoff_update = (observed_at, due)
                if publish:
                    self.publish(
                        'handoff.forecast', turn_id=max(1, self.turn),
                        remaining_s=remaining, valid_for_s=valid_for,
                    )
        elif kind == 'execution.progress':
            update = _clawtune_tool_progress_update(
                message, received_at=received_at,
                finishing_lead_s=self.settings.finishing_lead_seconds,
            )
            if update is None:
                return
            if self.coordinated:
                smooth = (payload.get('remaining_kind') == 'estimated'
                          and payload.get('remaining_source') in (
                              'pytest.completed_percent', 'pytest.completed_tests')
                          and self.settings.pytest_eta_smoothing)
                self._publish_progress(update, received_at, smooth=smooth, expires_at=expires_at)
        self.events.write({
            'event': 'clawtune_scheduler_signal', 'session_id': self.session_id,
            'signal_type': kind, 'observed_at': observed_at,
            **({'execution_id': (message.get('identity') or {}).get('execution_id')}
               if kind and kind.startswith('execution.') else {}),
        })

    def _publish_progress(self, update: dict[str, Any], received_at: float, *, smooth: bool,
                          expires_at: float | None) -> None:
        execution_id = update['execution_id']
        observed_at = update['observed_at']
        remaining = update['remaining_s']
        # Throttle on raw deadlines so smoothing cannot trigger extra revisions.
        due = received_at + remaining
        with self.lock:
            if self.terminal or (execution_id, 'tool.finished') in self.sent:
                return
            previous = self.progress_updates.get(execution_id)
            if previous and observed_at < previous[0]:
                return
            publish = (previous is None
                       or abs(due - previous[1]) >= self.settings.progress_min_delta_seconds
                       or observed_at - previous[0] >= self.settings.progress_min_interval_seconds)
            finishing = update['finishing']
            if smooth and previous and previous[2] is not None:
                # Smooth successive ETA samples, not absolute deadlines. Each sample
                # has already been aged once from the launcher to this bridge.
                remaining = math.sqrt(previous[2] * remaining)
                finishing = remaining <= self.settings.finishing_lead_seconds
            if publish:
                first = previous[3] if previous else received_at
                self.progress_updates[execution_id] = (observed_at, due, remaining if smooth else None, first)
                validity = update['valid_for_s']
                delivery = None
                if (smooth and self.settings.extend_pytest_eta and not finishing
                        and expires_at is not None
                        and min(remaining, update['remaining_s']) >= max(
                            15., 10. + self.exec_eta.horizon, received_at - first)):
                    # Only a fresh sample can support a longer downstream estimate.
                    # Keep the original delivery deadline and charge launcher latency.
                    fresh = expires_at - received_at
                    extended = min(fresh + 8., 10. - max(0., received_at - observed_at))
                    if extended > validity:
                        delivery, validity = fresh, extended
                self._tool_event_locked(execution_id, 'tool.progress', remaining, validity,
                                        max_delivery_s=delivery)
            if finishing:
                self._tool_event_locked(execution_id, 'tool.finishing', remaining, update['valid_for_s'])

    def finish(self, cancelled: bool, *, completed: bool) -> None:
        with self.lock:
            if self.terminal or self.client is None:
                return
            fields: dict[str, Any] = {'completed': completed}
            if self.turn > 0:
                fields['turn_id'] = self.turn
            self._publish_locked(
                'program.cancelled' if cancelled else 'program.finished',
                wait=True, **fields,
            )
            self.terminal = True
            self.progress_updates.clear()

    def tool_progress(self, request):
        phase = request.get('phase')
        execution_id = str(request['execution_id'])
        if self.coordinated:
            if phase == 'end':
                self.tool_event(execution_id, 'tool.finished')
                self.forecasts.pop(execution_id, None)
            elif self.live_bridge:
                remaining = self.forecasts.get(execution_id)
                if remaining is not None:
                    self._publish_forecast(self.tools[execution_id], remaining)
                    pending = self.exec_pending.pop(execution_id, None) if self.exec_pending else None
                    if pending is not None:
                        delay, tail, event = pending
                        # Use the existing client loop, separate from terminal delivery.
                        loop = self.client.loop
                        deadline = loop.time() + delay
                        loop.call_soon_threadsafe(loop.call_at, deadline, self._revise_exec,
                                                  weakref.ref(self), execution_id, tail, deadline, event)
        self.progress_event('complete' if phase == 'end' else 'start', execution_id)
