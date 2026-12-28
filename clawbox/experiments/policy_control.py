"""Session state for the asynchronous native OpenClaw control listener.

Only admission/completion metadata crosses this HTTP boundary.  Commands,
stdin, stdout, stderr, and workspace contents remain on the Runtime -> Tool
SSH data path.
"""
from __future__ import annotations

import json
import math
import zlib
import re
import secrets
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable


_IDENTITY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")


class SessionLifecycle(str, Enum):
    ACTIVE = "active"
    DRAINING = "draining"
    CLOSED = "closed"


@dataclass(slots=True)
class _Execution:
    request_blob: bytes
    command_sha256: str
    forecasted: bool = False
    admission: dict[str, Any] | None = None
    admission_error: dict[str, str] | None = None
    completion: dict[str, Any] | None = None
    admitting: bool = False
    completing: bool = False
    started: bool = False
    guest_finished: bool = False
    admission_started_monotonic_s: float | None = None
    admission_completed_monotonic_s: float | None = None
    completion_started_monotonic_s: float | None = None
    completion_completed_monotonic_s: float | None = None
    signal_sequence: int = 0
    signal_observed_at: float = 0.
    progress_elapsed_ms: float = -1.
    progress_remaining_ms: float | None = None

    @property
    def request(self):
        return json.loads(zlib.decompress(self.request_blob))


@dataclass(slots=True)
class _Session:
    session_id: str
    token: str
    admit: Callable[[dict[str, Any]], dict[str, Any]]
    complete: Callable[[dict[str, Any]], dict[str, Any]]
    abandon: Callable[[dict[str, Any], dict[str, Any]], None] | None = None
    start: Callable[[dict[str, Any]], None] | None = None
    lifecycle: SessionLifecycle = SessionLifecycle.ACTIVE
    executions: dict[str, _Execution] = field(default_factory=dict)
    condition: threading.Condition = field(default_factory=threading.Condition)
    forecaster: Any = None
    logical_sessions: set[str] = field(default_factory=set)
    shared_runtime: Callable[[], None] | None = None
    request_timing: Callable[[dict[str, Any]], None] | None = None
    signal: Callable[[dict[str, Any]], None] | None = None
    signal_sequences: dict[str, int] = field(default_factory=dict)
    runtime_completed: set[str] = field(default_factory=set)
    runtime_notifications: dict[str, threading.Event] = field(
        default_factory=lambda: {phase: threading.Event() for phase in ('agent', 'subagents')})
    startup_gate: Future[None] | None = None

    @staticmethod
    def _finite(value: Any, name: str, *, positive: bool = False) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f'{name} must be a finite number')
        result = float(value)
        if not math.isfinite(result) or (positive and result <= 0) or (not positive and result < 0):
            qualifier = 'positive finite' if positive else 'nonnegative finite'
            raise ValueError(f'{name} must be {qualifier}')
        return result

    def signal_observation(self, request: dict[str, Any]) -> dict[str, Any]:
        """Accept fresh ClawTune progress/session evidence for this physical pair."""
        if not isinstance(request, dict) or request.get('schema_version') != 'clawtune.signal.v1':
            raise ValueError('invalid ClawTune signal envelope')
        kind = request.get('type')
        identity = request.get('identity')
        payload = request.get('payload')
        if not isinstance(identity, dict) or not isinstance(payload, dict):
            raise ValueError('ClawTune signal identity and payload must be objects')
        sequence = request.get('sequence')
        if type(sequence) is not int or sequence < 0:
            raise ValueError('ClawTune signal sequence must be a nonnegative integer')
        observed_at = self._finite(request.get('observed_at'), 'observed_at')
        now = time.time()
        if observed_at > now + 5.:
            raise ValueError('ClawTune signal observed_at is ahead of host time')

        callback = None
        if kind in {'session.state', 'session.handoff_forecast'}:
            publisher = request.get('publisher_id')
            if request.get('source') != 'sidecar' or not isinstance(publisher, str) or not publisher:
                raise ValueError('Session signals require an identified sidecar publisher')
            with self.condition:
                if self.lifecycle is SessionLifecycle.CLOSED:
                    raise RuntimeError('pair is no longer active')
                previous = self.signal_sequences.get(publisher, 0)
                if sequence <= previous:
                    return {'accepted': True, 'duplicate': True, 'type': kind}
                self.signal_sequences[publisher] = sequence
                callback = self.signal if kind == 'session.handoff_forecast' else None
        elif kind in {'execution.started', 'execution.progress'}:
            if request.get('source') != 'launcher' or request.get('publisher_id') is not None:
                raise ValueError('Execution progress requires launcher ingress semantics')
            execution_id = identity.get('execution_id')
            if not isinstance(execution_id, str) or not _IDENTITY.fullmatch(execution_id):
                raise ValueError('execution progress has invalid execution_id')
            expires_at = request.get('expires_at')
            if kind == 'execution.progress':
                expires_at = self._finite(expires_at, 'expires_at', positive=True)
                elapsed_ms = self._finite(payload.get('elapsed_duration_ms'), 'elapsed_duration_ms')
                remaining_ms = self._finite(
                    payload.get('remaining_duration_ms'), 'remaining_duration_ms', positive=True,
                )
                if not isinstance(payload.get('remaining_source'), str) or not payload['remaining_source']:
                    raise ValueError('execution progress requires remaining_source')
                if payload.get('remaining_kind') not in {'estimated', 'exact'}:
                    raise ValueError('execution progress has invalid remaining_kind')
            else:
                if request.get('expires_at') is not None:
                    raise ValueError('execution.started must not expire')
                elapsed_ms = -1.
                remaining_ms = None
            if kind == 'execution.progress' and expires_at <= now:
                # An expired observation must not consume the execution's
                # monotonic sequence or replace its last fresh ETA.
                return {'accepted': False, 'duplicate': False, 'type': kind,
                        'reason': 'expired'}
            with self.condition:
                execution = self.executions.get(execution_id)
                if execution is None or execution.admission is None:
                    raise ValueError('signal has no admitted execution')
                if (execution.completion is not None or execution.completing
                        or (kind == 'execution.progress' and execution.guest_finished)):
                    return {'accepted': False, 'duplicate': False, 'type': kind,
                            'reason': 'execution_finished'}
                if sequence <= execution.signal_sequence:
                    return {'accepted': True, 'duplicate': True, 'type': kind}
                if observed_at < execution.signal_observed_at:
                    return {'accepted': False, 'duplicate': False, 'type': kind,
                            'reason': 'out_of_order'}
                if kind == 'execution.progress' and elapsed_ms < execution.progress_elapsed_ms:
                    return {'accepted': False, 'duplicate': False, 'type': kind,
                            'reason': 'out_of_order'}
                execution.signal_sequence = sequence
                execution.signal_observed_at = observed_at
                if kind == 'execution.progress':
                    execution.progress_elapsed_ms = elapsed_ms
                    execution.progress_remaining_ms = remaining_ms
                callback = self.signal
            if kind == 'execution.progress' and self.forecaster is not None and execution.forecasted:
                self.forecaster.progress(
                    self.session_id, execution_id,
                    elapsed=elapsed_ms / 1000.,
                    remaining=max(.001, remaining_ms / 1000. - max(0., now - observed_at)),
                    valid_for=max(0., expires_at - now),
                )
        else:
            # The Runtime sidecar may share one configured egress for its audit
            # events. They are acknowledged but never become scheduler input.
            return {'accepted': False, 'duplicate': False, 'type': kind, 'reason': 'ignored'}

        if callback is not None:
            callback(dict(request))
        return {'accepted': True, 'duplicate': False, 'type': kind}

    def notify_runtime_completion(self, request: dict[str, Any]) -> dict:
        if not isinstance(request, dict) or request.get('session_id') != self.session_id:
            raise ValueError('wrong-session Runtime completion')
        phase = request.get('phase')
        if phase not in self.runtime_notifications:
            raise ValueError('invalid Runtime completion phase')
        with self.condition:
            if self.lifecycle is SessionLifecycle.CLOSED:
                raise RuntimeError('pair is no longer active')
            duplicate = phase in self.runtime_completed
            if not duplicate:
                self.runtime_completed.add(phase)
                self.runtime_notifications[phase].set()
        return {'status': 'NOTIFIED', 'phase': phase, 'duplicate': duplicate}

    def register_logical_session(self, key: str) -> dict:
        with self.condition:
            if self.lifecycle is not SessionLifecycle.ACTIVE:
                raise RuntimeError('pair is no longer active')
            self.logical_sessions.add(key)
            shared = len(self.logical_sessions) > 1
            callback = self.shared_runtime if shared else None
        # A claimed checkpoint may need to finish and Runtime may need restore.
        # Never wait on the worker's lifecycle lock under the control ledger lock.
        if callback is not None:
            callback()
        return {'registered': True, 'shared_runtime': shared}

    def admission(self, request: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Return an idempotent admission; the callback runs exactly once."""
        # A backend setup call may arrive even before the first model request.
        gate = self.startup_gate
        if gate is not None:
            gate.result()
        execution_id = request["execution_id"]
        with self.condition:
            if self.lifecycle is not SessionLifecycle.ACTIVE:
                raise RuntimeError(f"session is {self.lifecycle.value}")
            execution = self.executions.get(execution_id)
            if execution is None:
                execution = _Execution(
                    request_blob=zlib.compress(json.dumps(request, separators=(',', ':')).encode(), level=1),
                    command_sha256=request['command_sha256'], admitting=True,
                    forecasted=bool(request.get('prediction_receipt')),
                    admission_started_monotonic_s=time.monotonic(),
                )
                self.executions[execution_id] = execution
                owner = True
            else:
                if execution.command_sha256 != request["command_sha256"]:
                    raise ValueError("execution_id was reused for a different command")
                owner = False
                while execution.admitting:
                    self.condition.wait()
                if execution.admission is None:
                    raise RuntimeError("prior admission attempt failed")
                return dict(execution.admission), True

        if owner:
            try:
                response = dict(self.admit(dict(request)))
                response.setdefault("decision", "ADMIT")
                if response["decision"] != "ADMIT":
                    raise RuntimeError("admission callback must block or return ADMIT")
            except Exception as exc:
                if self.forecaster is not None and execution.forecasted:
                    self.forecaster.finish(self.session_id, execution_id)
                with self.condition:
                    execution.admission_error = {"type": type(exc).__name__, "message": str(exc)}
                    execution.admitting = False
                    execution.admission_completed_monotonic_s = time.monotonic()
                    self.condition.notify_all()
                raise
            with self.condition:
                execution.admission = response
                execution.admitting = False
                execution.admission_completed_monotonic_s = time.monotonic()
                self.condition.notify_all()
                return dict(response), False
        raise AssertionError("unreachable")

    def execution_start(self, request: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        with self.condition:
            execution = self.executions.get(request['execution_id'])
            if execution is None or execution.admission is None:
                raise ValueError('start has no admitted execution')
            if execution.command_sha256 != request['command_sha256']:
                raise ValueError('start command does not match admission')
            for key, route_key in (('endpoint_epoch', 'epoch'), ('endpoint_sandbox_id', 'sandbox_id')):
                if request.get(key) != execution.admission.get(route_key):
                    raise ValueError('start endpoint does not match admission')
            phase = request.get('phase', 'start')
            if phase not in {'start', 'end'}:
                raise ValueError('invalid guest execution phase')
            duplicate = (execution.guest_finished or execution.completion is not None
                         or execution.completing or (execution.started and phase == 'start'))
            if not duplicate:
                if self.start is not None:
                    self.start(dict(request))
                execution.started = True
                execution.guest_finished = phase == 'end'
                if self.forecaster is not None and execution.forecasted:
                    if phase == 'start':
                        self.forecaster.start(self.session_id, request['execution_id'])
                    else:
                        self.forecaster.finish(self.session_id, request['execution_id'])
            return {'status': 'STARTED'}, duplicate

    def completion(self, request: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        execution_id = request["execution_id"]
        with self.condition:
            execution = self.executions.get(execution_id)
            if execution is None or execution.admission is None:
                raise ValueError("completion has no admitted execution")
            if execution.command_sha256 != request["command_sha256"]:
                raise ValueError("completion command does not match admission")
            while execution.completing:
                self.condition.wait()
            if execution.completion is not None:
                return dict(execution.completion), True
            # Reserve completion ownership before leaving the lock. A duplicate
            # completion can then wait without causing a second reservation release.
            execution.completing = True
            execution.completion_started_monotonic_s = time.monotonic()
        try:
            response = dict(self.complete(dict(request)))
            response.setdefault("status", "COMPLETED")
        except Exception:
            with self.condition:
                execution.completing = False
                execution.completion_completed_monotonic_s = time.monotonic()
                self.condition.notify_all()
            raise
        with self.condition:
            # Retain the SSH witness fields supplied by the Runtime wrapper,
            # not just the callback acknowledgement.  These timestamps and
            # endpoint fields prove that completion followed process reap and
            # used the route admitted for this execution.
            execution.completion = {**request, **response}
            if self.forecaster is not None and execution.forecasted:
                self.forecaster.finish(self.session_id, execution_id)
            execution.completing = False
            execution.completion_completed_monotonic_s = time.monotonic()
            self.condition.notify_all()
            return dict(response), False

    def abandon_admission(self, request: dict[str, Any]) -> None:
        """Roll back an ADMIT response that could not reach its caller.

        The SSH subprocess cannot start until the Runtime receives and parses
        the complete response.  A broken response connection therefore makes
        the reservation safe to release and the execution ID safe to retry.
        """
        execution_id = request["execution_id"]
        with self.condition:
            execution = self.executions.get(execution_id)
            if (execution is None or execution.admission is None
                    or execution.completion is not None):
                return
            admission = dict(execution.admission)
            execution.admitting = True
        try:
            if self.abandon is not None:
                self.abandon(dict(execution.request), admission)
        except Exception as exc:
            with self.condition:
                execution.admission_error = {
                    "type": type(exc).__name__, "message": str(exc),
                }
                execution.admitting = False
                self.condition.notify_all()
            raise
        with self.condition:
            if self.executions.get(execution_id) is execution:
                self.executions.pop(execution_id)
                if self.forecaster is not None and execution.forecasted:
                    self.forecaster.finish(self.session_id, execution_id)
            execution.admitting = False
            self.condition.notify_all()

    def drain(self, timeout: float | None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.condition:
            if self.lifecycle is SessionLifecycle.CLOSED:
                return True
            self.lifecycle = SessionLifecycle.DRAINING
            while any(item.admission is not None and item.completion is None
                      for item in self.executions.values()):
                # A concurrent discard after VM teardown closes the session
                # without fabricating completions for interrupted executions.
                if self.lifecycle is SessionLifecycle.CLOSED:
                    return True
                if deadline is None:
                    self.condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self.condition.wait(remaining)
            self.lifecycle = SessionLifecycle.CLOSED
            return True


class PolicyControlSession:
    def __init__(self, server: "PolicyControlServer", state: _Session) -> None:
        self._server = server
        self._state = state
        self.session_id = state.session_id
        self.token = state.token
        self.url = server.url

    def set_startup_gate(self, gate: Future[None] | None) -> None:
        self._state.startup_gate = gate

    @property
    def lifecycle(self) -> SessionLifecycle:
        with self._state.condition:
            return self._state.lifecycle

    def close(self, *, timeout: float | None = None) -> bool:
        return self._server.unregister(self.token, timeout=timeout)

    def discard(self) -> None:
        """Forget an already-failed session after its VMs are destroyed."""
        self._server.discard(self.token)

    def wake_runtime_waiters(self) -> None:
        for notification in self._state.runtime_notifications.values():
            notification.set()

    def wait_runtime_completion(self, phase: str, timeout: float) -> bool:
        notification = self._state.runtime_notifications[phase]
        if notification.wait(timeout):
            notification.clear()
            return True
        return False

    def records(self) -> list[dict[str, Any]]:
        with self._state.condition:
            return [
                {
                    "request": dict(item.request),
                    "admission": dict(item.admission) if item.admission else None,
                    "admission_error": dict(item.admission_error) if item.admission_error else None,
                    "completion": dict(item.completion) if item.completion else None,
                    "timing": {
                        "admission_started_monotonic_s": item.admission_started_monotonic_s,
                        "admission_completed_monotonic_s": item.admission_completed_monotonic_s,
                        "admission_service_seconds": (
                            None if item.admission_started_monotonic_s is None
                            or item.admission_completed_monotonic_s is None else
                            max(0.0, item.admission_completed_monotonic_s
                                - item.admission_started_monotonic_s)
                        ),
                        "completion_started_monotonic_s": item.completion_started_monotonic_s,
                        "completion_completed_monotonic_s": item.completion_completed_monotonic_s,
                        "completion_service_seconds": (
                            None if item.completion_started_monotonic_s is None
                            or item.completion_completed_monotonic_s is None else
                            max(0.0, item.completion_completed_monotonic_s
                                - item.completion_started_monotonic_s)
                        ),
                    },
                }
                for item in self._state.executions.values()
            ]


class PolicyControlServer:
    """Concurrent, per-session admission endpoint for native SSH hooks."""

    def __init__(self, *, advertise_host: str, advertised_port: int,
                 bind_host: str = "0.0.0.0", bind_port: int = 18080,
                 admission_workers: int = 1280, forecast_workers: int = 16,
                 event_loop: str = 'auto') -> None:
        self.advertise_host = advertise_host
        self.advertised_port = advertised_port
        self.bind_host = bind_host
        self.bind_port = bind_port
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.RLock()
        self._started = False
        self.requests: list[dict[str, Any]] = []
        self.knowledge_manager = None
        from .admission_forecast import AdmissionForecaster
        self.forecaster = AdmissionForecaster()
        from .policy_http import PolicyHTTPServer
        self.server = PolicyHTTPServer((bind_host, bind_port), self,
                                       admission_workers=admission_workers, forecast_workers=forecast_workers,
                                       event_loop=event_loop)
        self.actual_port = int(self.server.server_address[1])
        if self.advertised_port == 0:
            self.advertised_port = self.actual_port
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       name="policy-control", daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.advertise_host}:{self.advertised_port}"

    def _lookup(self, token: str) -> _Session | None:
        with self._lock:
            return self._sessions.get(token)

    @staticmethod
    def _validate(body: Any, session_id: str) -> None:
        if not isinstance(body, dict):
            raise ValueError("request body must be an object")
        if body.get("session_id") != session_id:
            raise ValueError("wrong-session routing")
        if not _IDENTITY.fullmatch(str(body.get("execution_id") or "")):
            raise ValueError("invalid execution_id")
        if not _SHA256.fullmatch(str(body.get("command_sha256") or "")):
            raise ValueError("invalid command_sha256")
        for name in ("logical_session_id", "session_key", "agent_id", "tool_call_id", "run_id"):
            value = body.get(name)
            if value is not None and (not isinstance(value, str) or not value or len(value) > 512):
                raise ValueError(f"invalid {name}")

    def register(self, session_id: str, *,
                 admit: Callable[[dict[str, Any]], dict[str, Any]],
                 complete: Callable[[dict[str, Any]], dict[str, Any]],
                 abandon: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
                 start: Callable[[dict[str, Any]], None] | None = None,
                 shared_runtime: Callable[[], None] | None = None,
                 request_timing: Callable[[dict[str, Any]], None] | None = None,
                 signal: Callable[[dict[str, Any]], None] | None = None,
                 ) -> PolicyControlSession:
        if not _IDENTITY.fullmatch(session_id):
            raise ValueError("invalid session_id")
        token = secrets.token_urlsafe(32)
        state = _Session(session_id, token, admit, complete, abandon, start)
        state.forecaster = self.forecaster
        state.shared_runtime = shared_runtime
        state.request_timing = request_timing
        state.signal = signal
        with self._lock:
            if not self._started:
                raise RuntimeError("PolicyControlServer is not started")
            self._sessions[token] = state
        return PolicyControlSession(self, state)

    def reserve(self, session_id: str) -> PolicyControlSession:
        def pending(_request):
            raise RuntimeError('pair policy callbacks are not attached yet')
        return self.register(session_id, admit=pending, complete=pending)

    def attach(self, session: PolicyControlSession, *, admit, complete, abandon=None, start=None,
               shared_runtime=None, request_timing=None, signal=None):
        state = self._lookup(session.token)
        if state is None:
            raise RuntimeError('reserved pair binding is no longer active')
        with state.condition:
            state.admit, state.complete, state.abandon, state.start = admit, complete, abandon, start
            state.shared_runtime = shared_runtime
            state.request_timing = request_timing
            state.signal = signal
        if len(state.logical_sessions) > 1 and shared_runtime is not None:
            shared_runtime()
        return session

    def unregister(self, token: str, *, timeout: float | None = None) -> bool:
        state = self._lookup(token)
        if state is None:
            return True
        drained = state.drain(timeout)
        if drained:
            with self._lock:
                removed = self._sessions.pop(token, None)
            if removed is not None:
                self.forecaster.discard(state.session_id)
        return drained

    def discard(self, token: str) -> None:
        """Remove a failed session whose outstanding guest work cannot complete.

        The caller must first stop the guest and release its coordinator state.
        This path prevents an expected missing completion from turning one
        Agent failure into an arm-wide infrastructure failure.
        """
        with self._lock:
            state = self._sessions.pop(token, None)
        if state is not None:
            self.forecaster.discard(state.session_id)
            with state.condition:
                state.lifecycle = SessionLifecycle.CLOSED
                state.condition.notify_all()

    @property
    def session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def __enter__(self) -> "PolicyControlServer":
        if self.bind_port and self.actual_port != self.bind_port:
            raise RuntimeError("policy server did not bind its configured port")
        self._started = True
        self.thread.start()
        self.server.wait_ready()
        return self

    def __exit__(self, _exc_type: object, exc: BaseException | None,
                 _traceback: object) -> None:
        with self._lock:
            tokens = list(self._sessions)
        failures: list[str] = []
        # Bound shutdown as a whole. A failed high-concurrency arm can leave
        # many sessions draining; giving every token a fresh 30-second timeout
        # turns one failure into O(session_count) cleanup latency.
        deadline = time.monotonic() + 30
        for token in tokens:
            try:
                if not self.unregister(
                    token, timeout=max(0.0, deadline - time.monotonic())
                ):
                    failures.append(f"session {token[:8]} did not drain")
            except Exception as drain_error:
                failures.append(
                    f"session {token[:8]}: {type(drain_error).__name__}: {drain_error}"
                )
        self._started = False
        try:
            self.server.shutdown()
            self.thread.join(timeout=10)
            if self.thread.is_alive():
                failures.append("server thread did not stop")
            else:
                self.server.server_close()
            if self.server.failure is not None:
                failures.append(f"server failed: {self.server.failure}")
        except Exception as shutdown_error:
            failures.append(
                f"server shutdown: {type(shutdown_error).__name__}: {shutdown_error}"
            )
        if failures:
            failure = RuntimeError("PolicyControl cleanup incomplete: " + "; ".join(failures))
            if exc is not None:
                exc.add_note(str(failure))
            else:
                raise failure
