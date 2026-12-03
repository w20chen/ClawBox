#!/usr/bin/env python3
"""Start the ClawTune sidecar while publishing guest-local startup phases."""
from __future__ import annotations

import argparse
from contextvars import ContextVar
from functools import wraps
import json
import os
from pathlib import Path
import time
from typing import Any


_request_stages: ContextVar[list | None] = ContextVar("sidecar_request_stages", default=None)


def _install_compiled_signal_validation() -> None:
    """Compile the immutable signal schema once, before sidecar imports bind it.

    Keep validation, identity checks and error behavior; remove Python schema
    traversal and filesystem resolution from each successful signal. This
    adapter is delivered with the experiment launcher, not a template rebuild.
    """
    import jsonschema_rs
    from clawtune_kb import contracts

    root = (contracts.data_root() / 'contracts').resolve()
    schemas, _ = contracts._schemas(root)
    registry = jsonschema_rs.Registry([(value['$id'], value) for value in schemas.values()])
    compiled = jsonschema_rs.Draft202012Validator(
        schemas['signal.schema.json'], registry=registry,
        validate_formats=False, offline=True,
    )

    def validate(value: dict, name: str) -> None:
        if name == 'signal.schema.json' and compiled.is_valid(value):
            return
        # Preserve the original exception type/path for rejected signals and
        # the existing validator for every other contract, including KB data.
        contracts._validator(root, name).validate(value)

    contracts.validate = validate


def _time_stage(owner: Any, name: str, label: str) -> None:
    operation = getattr(owner, name)

    @wraps(operation)
    def measured(*args: Any, **kwargs: Any) -> Any:
        stages = _request_stages.get()
        if stages is None:
            return operation(*args, **kwargs)
        wall = time.time_ns()
        started, cpu = time.monotonic(), time.thread_time()
        try:
            return operation(*args, **kwargs)
        finally:
            stages.append({"stage": label, "started_wall_time_ns": wall,
                "seconds": time.monotonic() - started,
                "thread_cpu_seconds": time.thread_time() - cpu})

    setattr(owner, name, measured)


class _TimedSidecar:
    """Record boundaries without buffering requests or altering ASGI messages."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path") not in {
            "/v1/decisions/tool", "/v1/signals", "/v1/predictions/tool",
            "/v1/clawbox/session-register",
            "/v1/chat/completions",
        }:
            await self.app(scope, receive, send)
            return
        stages: list = []
        token = _request_stages.set(stages)
        started = time.monotonic()
        record = {"event": "sidecar_http_timing", "path": scope["path"],
                  "request_wall_time_ns": time.time_ns()}

        async def measured_send(message: Any) -> None:
            if message["type"] == "http.response.start":
                record["status"] = message["status"]
                record["response_start_seconds"] = time.monotonic() - started
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                record["response_end_seconds"] = time.monotonic() - started

        try:
            await self.app(scope, receive, measured_send)
        finally:
            record["seconds"] = time.monotonic() - started
            record["stages"] = stages
            _request_stages.reset(token)
            print(json.dumps(record, separators=(",", ":")), flush=True)


def _time_sidecar(app: Any, state: Any) -> _TimedSidecar:
    for owner, name, label in (
        (state.predictor, "predict", "prediction"),
        (state.predictor, "predict_session_load", "preview"),
        (state.tool_monitor, "begin", "monitor_begin"),
        (state.trace_writer, "record_tool_started", "trace_start"),
        (state.trace_writer, "record_tool_prediction", "trace_prediction"),
    ):
        _time_stage(owner, name, label)
    return _TimedSidecar(app)


def _publish(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _time_host_predictions(predictor: Any) -> None:
    """Keep client round-trip timing in the already-collected sidecar log."""
    predict = predictor.predict

    def measured(request: Any) -> Any:
        if request.tool_name not in {"exec", "terminal_exec"}:
            return predict(request)
        started = time.monotonic()
        record = {
            "event": "host_kb_client_prediction",
            "started_wall_time_ns": time.time_ns(),
            "event_id": request.event_id,
            "tool_call_id": request.tool_call_id,
            "status": "ok",
        }
        try:
            result = predict(request)
            record["remote_prediction"] = bool(
                predictor.receipts.get(predictor._key(request))
            )
            return result
        except Exception as exc:
            record.update(status="error", error_type=type(exc).__name__)
            raise
        finally:
            record["seconds"] = time.monotonic() - started
            record.update(predictor.prediction_timing())
            print(json.dumps(record, separators=(",", ":")), flush=True)

    predictor.predict = measured


def main() -> None:
    process_entry = time.monotonic()
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timing-output", type=Path, required=True)
    args = parser.parse_args()
    timing: dict[str, Any] = {
        "schema": "clawtune_sidecar_startup_v1",
        "status": "importing",
    }
    _publish(args.timing_output, timing)
    try:
        import_started = time.monotonic()
        import uvicorn
        signal_validation = os.environ.get('CLAWBOX_RUNTIME_SIGNAL_VALIDATION', 'python')
        if signal_validation == 'compiled':
            _install_compiled_signal_validation()
        elif signal_validation != 'python':
            raise ValueError('CLAWBOX_RUNTIME_SIGNAL_VALIDATION must be compiled or python')
        from clawtune_sidecar.api.app import create_app
        if os.environ.get('CLAWTUNE_HOST_KB_ENDPOINT'):
            from clawbox.experiments.knowledge.runtime_state import build_state
        else:
            from clawtune_sidecar.api.dependencies import build_state
        imported = time.monotonic()
        timing.update({
            "signal_validation": signal_validation,
            "process_entry_to_import_start_seconds": import_started - process_entry,
            "module_import_seconds": imported - import_started,
            "status": "building_state",
        })
        _publish(args.timing_output, timing)

        state_started = time.monotonic()
        state = build_state()
        if os.environ.get('CLAWTUNE_HOST_KB_ENDPOINT'):
            _time_host_predictions(state.predictor)
        state_built = time.monotonic()
        timing.update({
            "build_state_seconds": state_built - state_started,
            "status": "constructing_app",
        })
        _publish(args.timing_output, timing)

        prepare = state.tool_monitor.prepare

        def timed_prepare() -> None:
            started = time.monotonic()
            try:
                prepare()
            finally:
                timing.update({
                    "collector_prepare_seconds": time.monotonic() - started,
                    "process_entry_to_collector_prepared_seconds": (
                        time.monotonic() - process_entry
                    ),
                    "status": "collector_prepared",
                })
                _publish(args.timing_output, timing)

        state.tool_monitor.prepare = timed_prepare
        app_started = time.monotonic()
        app = create_app(state)
        if os.environ.get('CLAWTUNE_HOST_KB_ENDPOINT'):
            from clawbox.experiments.knowledge.session_forecast import install_host_session_forecasts
            install_host_session_forecasts(app, state)
            app = _time_sidecar(app, state)
        timing.update({
            "app_construction_seconds": time.monotonic() - app_started,
            "status": "starting_server",
        })
        _publish(args.timing_output, timing)
        uvicorn.run(app, host=args.host, port=args.port)
    except BaseException as exc:
        timing.update({
            "status": "failed",
            "failure_type": type(exc).__name__,
            "process_entry_to_failure_seconds": time.monotonic() - process_entry,
        })
        _publish(args.timing_output, timing)
        raise


if __name__ == "__main__":
    main()
