"""Managed, node-routed OpenAI gateway with session-local replay state.

The Worker owns the model boundary. Runtime guests authenticate with a
per-session bearer token and never receive the upstream API credential. One
fixed listener serves all sessions; every replay cursor, idempotency ledger,
request record, and completion check lives in its own ``SessionGatewayState``.
"""

from __future__ import annotations

import json
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from .http_server import LocalHTTPServer as ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from clawbox.replay.model_gateway import ModelGateway


class SessionGatewayState:
    """Independent gateway state for exactly one Runtime session."""

    def __init__(self, *, session_id: str, token: str, store_path: Path,
                 mode: str, trace: Path | None, time_scale: float,
                 upstream_base_url: str | None, upstream_api_key: str | None,
                 upstream_model: str | None,
                 request_timeout_s: float = 600.0,
                 tool_transport_timeout_s: float | None = None,
                 replay_tool_timeout_multiplier: float = 1.0,
                 max_model_steps: int | None = None,
                 content_retention: str = "failures",
                 serving_sim: Any | None = None,
                 serving_sim_trace_id: str | None = None,
                 serving_sim_model_calls: int | None = None,
                 serving_sim_allow_background: bool = False,
                 on_model_signal: Callable[[dict], None] | None = None,
                 on_request_started: Callable[..., None] | None = None,
                 before_response_ready: Callable[..., dict[str, Any]] | None = None,
                 flush_gate: threading.Semaphore | None = None) -> None:
        self.session_id = session_id
        self.on_response_delivered: Callable[[], None] | None = None
        self.token = token
        self.url = ""
        self.gateway = ModelGateway(
            store_path, mode=mode, trace=trace, time_scale=time_scale,
            upstream_base_url=upstream_base_url,
            upstream_api_key=upstream_api_key,
            upstream_model=upstream_model,
            timeout_s=request_timeout_s,
            tool_transport_timeout_s=tool_transport_timeout_s,
            replay_tool_timeout_multiplier=replay_tool_timeout_multiplier,
            max_model_steps=max_model_steps,
            request_namespace=session_id,
            content_retention=content_retention,
            serving_sim=serving_sim,
            serving_sim_trace_id=serving_sim_trace_id,
            serving_sim_model_calls=serving_sim_model_calls,
            serving_sim_allow_background=serving_sim_allow_background,
            on_model_signal=on_model_signal,
            on_request_started=on_request_started,
            before_response_ready=before_response_ready,
        )
        self.created_unix_s = time.time()
        self._condition = threading.Condition()
        self._active_requests = 0
        self.startup_gate: tuple[Future[None], Callable[[dict], None] | None] | None = None
        self._draining = False
        self._delivery_generation = 0
        self._flush_when_idle = False
        self._flush_gate = flush_gate

    @property
    def mode(self) -> str:
        return self.gateway.mode

    @property
    def actions(self) -> list[Any]:
        return self.gateway.actions

    def acquire(self) -> bool:
        with self._condition:
            if self._draining:
                return False
            self._active_requests += 1
            return True

    def release(self) -> None:
        flush = False
        with self._condition:
            self._active_requests -= 1
            if self._active_requests == 0:
                self._condition.notify_all()
                flush = self._draining and self._flush_when_idle
                self._flush_when_idle = False
        if flush:
            self.flush()

    def delivery_generation(self) -> int:
        with self._condition:
            return self._delivery_generation

    def invalidate_pending_delivery(self) -> None:
        """Force pre-checkpoint HTTP attempts to reconnect after restore."""
        with self._condition:
            self._delivery_generation += 1

    def may_deliver(self, generation: int) -> bool:
        with self._condition:
            return generation == self._delivery_generation

    def drain(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        drained = True
        with self._condition:
            self._draining = True
            while self._active_requests:
                if deadline is None:
                    self._condition.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._flush_when_idle = True
                        drained = False
                        break
                    self._condition.wait(remaining)
        if not drained:
            self.gateway.cancel_pending()
        # Successful sessions write their complete evidence once. Failed
        # sessions still retain a consistent partial snapshot immediately;
        # release() refreshes it if the last in-flight request later exits.
        self.flush()
        return drained

    def flush(self) -> None:
        if self._flush_gate is None:
            self.gateway.flush()
            return
        with self._flush_gate:
            self.gateway.flush()

    def complete_http(self, payload: dict[str, Any], *, logical_request_id: str | None = None) -> tuple[int, str, bytes, str]:
        # Wait before starting the model clock or making the pair evictable.
        startup = self.startup_gate
        if startup is not None:
            gate, emit = startup
            started = time.monotonic()
            try:
                gate.result()
            finally:
                if emit is not None:
                    emit(dict(event='model_startup_wait', session_id=self.session_id,
                              logical_request_id=logical_request_id,
                              startup_gate_seconds=time.monotonic() - started))
        return self.gateway.complete_http(payload, logical_request_id=logical_request_id)

    def mark_delivery(self, request_id: str, *, delivered: bool) -> None:
        self.gateway.mark_delivery(request_id, delivered=delivered)

    def records(self) -> list[dict[str, Any]]:
        return self.gateway.retained_records()

    def replay_completeness(self) -> dict[str, Any]:
        return self.gateway.replay_completeness(require_delivery=True)


class ManagedModelGateway:
    """One fixed node-routed HTTP listener dispatching session tokens."""

    def __init__(self, *, advertise_host: str, advertised_port: int,
                 bind_host: str = "0.0.0.0", bind_port: int = 18081) -> None:
        self.bind_host = bind_host
        self.advertised_host = advertise_host
        self.bind_port = int(bind_port)
        self.advertised_port = int(advertised_port)
        self._sessions: dict[str, SessionGatewayState] = {}
        self._lock = threading.RLock()
        # Final evidence writes are no longer on request paths. Bound the
        # remaining end-of-session serialization burst across dense arms.
        self._flush_gate = threading.Semaphore(2)
        self._started = False
        gateway = self

        class ConcurrentHTTPServer(ThreadingHTTPServer):
            request_queue_size = 4096
            daemon_threads = True
            allow_reuse_address = True

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/healthz":
                    self._send(HTTPStatus.OK, b'{"ok":true}')
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:  # noqa: N802
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                authorization = self.headers.get("Authorization", "")
                if not authorization.startswith("Bearer "):
                    self.send_error(HTTPStatus.UNAUTHORIZED)
                    return
                state = gateway._acquire(authorization.removeprefix("Bearer "))
                if state is None:
                    self.send_error(HTTPStatus.UNAUTHORIZED)
                    return
                request_id: str | None = None
                delivery_generation = state.delivery_generation()
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 1 or length > 8 * 1024 * 1024:
                        raise ValueError("invalid request size")
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError("request body must be an object")
                    status, content_type, body, request_id = state.complete_http(
                        payload, logical_request_id=self.headers.get("X-ClawBox-Request-ID"))
                    if not state.may_deliver(delivery_generation):
                        # Runtime checkpoint destroys the live transport path.
                        # Do not write a response to that pre-checkpoint TCP
                        # attempt: OpenClaw reconnects and receives the cached
                        # logical response without consuming another replay step.
                        self.close_connection = True
                        state.mark_delivery(request_id, delivered=False)
                        # ``close_connection`` alone only closes after the
                        # handler unwinds and can leave the restored guest's
                        # streaming client waiting for its idle watchdog.
                        # Actively tear down this pre-checkpoint transport so
                        # OpenClaw reconnects immediately for the cached reply.
                        try:
                            self.connection.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        return
                    # Publish delivery before the response body becomes
                    # observable to the client.  A failed socket write is
                    # corrected to false by the transport exception below.
                    # Marking after ``wfile.write`` races a client that reads
                    # the complete body and immediately inspects the record.
                    state.mark_delivery(request_id, delivered=True)
                    self._send(status, body, content_type=content_type)
                    if status == HTTPStatus.OK and state.on_response_delivered is not None:
                        state.on_response_delivered()
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    self._send(HTTPStatus.BAD_REQUEST, json.dumps({
                        "error": str(exc),
                    }).encode())
                except (BrokenPipeError, ConnectionResetError):
                    if request_id is not None:
                        state.mark_delivery(request_id, delivered=False)
                except Exception as exc:
                    # Keep credentials, prompts, and upstream response bodies
                    # out of logs and error text. The session store retains the
                    # gateway's precise non-secret error provenance.
                    self._send(HTTPStatus.BAD_GATEWAY, json.dumps({
                        "error": f"{type(exc).__name__}: {exc}",
                    }).encode())
                finally:
                    state.release()

            def _send(self, status: int, body: bytes,
                      *, content_type: str = "application/json") -> None:
                self.send_response(int(status))
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self.server = ConcurrentHTTPServer((self.bind_host, self.bind_port), Handler)
        self.actual_port = int(self.server.server_port)
        if self.advertised_port == 0:
            self.advertised_port = self.actual_port
        self.startup = {
            "bind_host": self.bind_host,
            "bind_port": self.actual_port,
            "advertised_host": self.advertised_host,
            "advertised_port": self.advertised_port,
            "url": self.url,
        }
        self.thread = threading.Thread(
            target=self.server.serve_forever, name="model-gateway", daemon=True,
        )

    @property
    def url(self) -> str:
        return f"http://{self.advertised_host}:{self.advertised_port}/v1"

    def __enter__(self) -> "ManagedModelGateway":
        if self.bind_port and self.actual_port != self.bind_port:
            raise RuntimeError(
                f"managed ModelGateway must bind fixed port {self.bind_port}, "
                f"got {self.actual_port}"
            )
        self.thread.start()
        self._started = True
        return self

    def __exit__(self, exc_type: object, exc: BaseException | None,
                 _traceback: object) -> None:
        with self._lock:
            tokens = list(self._sessions)
            self._started = False
        failures: list[str] = []
        # Use one shutdown deadline for the gateway, not one full timeout per
        # unresolved session after a high-concurrency arm failure.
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
        try:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
            if self.thread.is_alive():
                failures.append("server thread did not stop")
        except Exception as shutdown_error:
            failures.append(
                f"server shutdown: {type(shutdown_error).__name__}: {shutdown_error}"
            )
        if failures:
            failure = RuntimeError("ModelGateway cleanup incomplete: " + "; ".join(failures))
            if exc is not None:
                exc.add_note(str(failure))
            else:
                raise failure

    @property
    def url_without_version(self) -> str:
        return f"http://{self.advertised_host}:{self.advertised_port}"

    @property
    def session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def _acquire(self, token: str) -> SessionGatewayState | None:
        # The global lock is held only for lookup. Per-session model waits and
        # persistence happen after this method returns.
        with self._lock:
            state = self._sessions.get(token)
        if state is None or not state.acquire():
            return None
        return state

    def register(self, *, session_id: str, store_path: Path, mode: str,
                 trace: Path | None = None, time_scale: float = 1.0,
                 max_model_steps: int | None = None,
                 request_timeout_s: float = 600.0,
                 tool_transport_timeout_s: float | None = None,
                 replay_tool_timeout_multiplier: float = 1.0,
                 content_retention: str = "failures",
                 serving_sim: Any | None = None,
                 serving_sim_trace_id: str | None = None,
                 serving_sim_model_calls: int | None = None,
                 serving_sim_allow_background: bool = False,
                 on_model_signal: Callable[[dict], None] | None = None,
                 upstream_base_url: str | None = None,
                 upstream_api_key: str | None = None,
                 upstream_model: str | None = None,
                 on_request_started: Callable[..., None] | None = None,
                 before_response_ready: Callable[..., dict[str, Any]] | None = None,
                 ) -> SessionGatewayState:
        if not self._started:
            raise RuntimeError("managed ModelGateway must be started before registering")
        if not session_id:
            raise ValueError("session_id is required")
        token = secrets.token_urlsafe(32)
        state = SessionGatewayState(
            session_id=session_id, token=token, store_path=store_path,
            mode=mode, trace=trace, time_scale=time_scale,
            max_model_steps=max_model_steps,
            upstream_base_url=upstream_base_url,
            upstream_api_key=upstream_api_key,
            upstream_model=upstream_model,
            request_timeout_s=request_timeout_s,
            tool_transport_timeout_s=tool_transport_timeout_s,
            replay_tool_timeout_multiplier=replay_tool_timeout_multiplier,
            content_retention=content_retention,
            serving_sim=serving_sim,
            serving_sim_trace_id=serving_sim_trace_id,
            serving_sim_model_calls=serving_sim_model_calls,
            serving_sim_allow_background=serving_sim_allow_background,
            on_model_signal=on_model_signal,
            on_request_started=on_request_started,
            before_response_ready=before_response_ready,
            flush_gate=self._flush_gate,
        )
        state.url = self.url
        with self._lock:
            self._sessions[token] = state
        return state

    def unregister(self, token: str, *, timeout: float | None = None) -> bool:
        with self._lock:
            state = self._sessions.pop(token, None)
        return True if state is None else state.drain(timeout)

    def wait_ready(self, *, attempts: int = 8, initial_delay: float = 0.25) -> None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(self.url_without_version + "/healthz", method="GET")
        delay = initial_delay
        last_error: Exception | None = None
        for _ in range(attempts):
            try:
                with opener.open(request, timeout=5) as response:
                    if response.status == HTTPStatus.OK:
                        return
            except (OSError, urllib.error.URLError) as exc:
                last_error = exc
            time.sleep(delay)
            delay = min(delay * 2, 4.0)
        raise RuntimeError(f"ModelGateway readiness failed for {self.url}: {last_error}")
