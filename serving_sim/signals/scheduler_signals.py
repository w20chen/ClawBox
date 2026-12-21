"""Versioned CPU/GPU collaboration signals for agent scheduling policies."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any


EVENTS = {
    "turn.started", "tool.started", "tool.progress", "tool.finishing", "tool.finished",
    "runtime.restore_eta", "runtime.ready",
    "handoff.forecast", "program.finished", "program.cancelled",
}
TERMINAL = {"program.finished", "program.cancelled"}
FIELDS = {
    "protocol", "event", "program_id", "turn_id", "tool_call_id", "revision",
    "observed_at", "remaining_s", "valid_for_s", "max_delivery_s", "tool_names", "completed",
}


class SchedulerSignalError(ValueError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _finite(value: Any, name: str, *, nonnegative: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SchedulerSignalError(400, f"{name} must be a finite number")
    value = float(value)
    if nonnegative and value < 0:
        raise SchedulerSignalError(400, f"{name} must be nonnegative")
    return value


def request_metadata(value: Any) -> dict[str, Any]:
    """Validate metadata carried atomically with an LLM request."""
    if not isinstance(value, dict):
        raise SchedulerSignalError(400, "scheduler metadata must be an object")
    expected = {"protocol", "program_id", "turn_id", "tool_names"}
    if set(value) - expected:
        raise SchedulerSignalError(400, f"unknown scheduler metadata fields: {sorted(set(value) - expected)}")
    if value.get("protocol") != 1:
        raise SchedulerSignalError(400, "scheduler protocol must be 1")
    if not isinstance(value.get("program_id"), str) or not value["program_id"]:
        raise SchedulerSignalError(400, "scheduler program_id must be a nonempty string")
    if type(value.get("turn_id")) is not int or value["turn_id"] < 1:
        raise SchedulerSignalError(400, "scheduler turn_id must be a positive integer")
    names = value.get("tool_names", [])
    if not isinstance(names, list) or any(not isinstance(x, str) or not x for x in names):
        raise SchedulerSignalError(400, "scheduler tool_names must be nonempty strings")
    return dict(value, tool_names=list(names))


@dataclass
class _Program:
    revision: int
    digest: str
    terminal: bool = False


class SchedulerSignalStore:
    """Monotonic program-scoped signal state plus an append-only audit stream."""

    def __init__(self) -> None:
        self.programs: dict[str, _Program] = {}
        self.latest: dict[str, dict[str, Any]] = {}
        self.audit: list[dict[str, Any]] = []

    @staticmethod
    def _validate(body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise SchedulerSignalError(400, "scheduler signal must be a JSON object")
        unknown = set(body) - FIELDS
        if unknown:
            raise SchedulerSignalError(400, f"unknown scheduler signal fields: {sorted(unknown)}")
        required = {"protocol", "event", "program_id", "revision", "observed_at"}
        missing = required - set(body)
        if missing:
            raise SchedulerSignalError(400, f"missing scheduler signal fields: {sorted(missing)}")
        if body["protocol"] != 1:
            raise SchedulerSignalError(400, "scheduler signal protocol must be 1")
        if body["event"] not in EVENTS:
            raise SchedulerSignalError(400, f"unsupported scheduler signal event: {body['event']!r}")
        if not isinstance(body["program_id"], str) or not body["program_id"]:
            raise SchedulerSignalError(400, "program_id must be a nonempty string")
        if type(body["revision"]) is not int or body["revision"] < 1:
            raise SchedulerSignalError(400, "revision must be a positive integer")
        event = dict(body)
        event["observed_at"] = _finite(body["observed_at"], "observed_at")
        for name in ("remaining_s", "valid_for_s"):
            if name in body:
                event[name] = _finite(body[name], name)
        if ("remaining_s" in event) != ("valid_for_s" in event):
            raise SchedulerSignalError(400, "remaining_s and valid_for_s must be supplied together")
        if "max_delivery_s" in event:
            limit = _finite(event["max_delivery_s"], "max_delivery_s")
            if event["event"] != "tool.progress" or not 0 < limit <= event.get("valid_for_s", 0):
                raise SchedulerSignalError(400, "max_delivery_s requires tool.progress and 0 < limit <= valid_for_s")
        for name in ("turn_id", "tool_call_id"):
            if name in event and (type(event[name]) is not int or event[name] < 1):
                raise SchedulerSignalError(400, f"{name} must be a positive integer")
        names = event.get("tool_names", [])
        if not isinstance(names, list) or any(not isinstance(x, str) or not x for x in names):
            raise SchedulerSignalError(400, "tool_names must be a list of nonempty strings")
        if "completed" in event and not isinstance(event["completed"], bool):
            raise SchedulerSignalError(400, "completed must be boolean")
        if event["event"] in TERMINAL and "remaining_s" in event:
            raise SchedulerSignalError(400, "terminal scheduler signals cannot carry a forecast")
        if event["event"] == "turn.started" and "turn_id" not in event:
            raise SchedulerSignalError(400, "turn.started requires turn_id")
        if event["event"].startswith("tool."):
            required = {"turn_id", "tool_call_id", "tool_names"}
            if required - set(event):
                raise SchedulerSignalError(400, f"{event['event']} requires turn_id, tool_call_id and tool_names")
        if event["event"] in {"tool.finishing", "runtime.restore_eta"}:
            if not {"remaining_s", "valid_for_s"} <= set(event):
                raise SchedulerSignalError(400, f"{event['event']} requires remaining_s and valid_for_s")
        if event["event"] == "runtime.restore_eta" and "turn_id" not in event:
            raise SchedulerSignalError(400, "runtime.restore_eta requires turn_id")
        if event["event"] == "runtime.ready" and "turn_id" not in event:
            raise SchedulerSignalError(400, "runtime.ready requires turn_id")
        if event["event"] == "handoff.forecast" and not {"turn_id", "remaining_s", "valid_for_s"} <= set(event):
            raise SchedulerSignalError(400, "handoff.forecast requires turn_id, remaining_s and valid_for_s")
        return event

    def observe(self, body: Any, received_at: float) -> dict[str, Any]:
        event = self._validate(body)
        received_at = _finite(received_at, "received_at")
        if event["observed_at"] > received_at + 1e-6:
            raise SchedulerSignalError(409, "observed_at is ahead of the GPU service clock")
        encoded = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        pid, revision = event["program_id"], event["revision"]
        previous = self.programs.get(pid)
        if previous is not None and revision == previous.revision:
            if digest != previous.digest:
                raise SchedulerSignalError(
                    409,
                    f"revision {revision} already exists with different contents; "
                    f"latest is {previous.revision}",
                )
            return dict(accepted=True, duplicate=True, program_id=pid, revision=revision)
        if previous is not None and revision < previous.revision:
            raise SchedulerSignalError(409, f"stale revision {revision}; latest is {previous.revision}")
        if previous is not None and previous.terminal:
            raise SchedulerSignalError(409, "program is already terminal")
        record = dict(event, received_at=received_at)
        if "valid_for_s" in event:
            # A late progress sample cannot acquire a longer forecast lifetime.
            if "max_delivery_s" in event and received_at >= event["observed_at"] + event["max_delivery_s"]:
                record["valid_for_s"] = event["max_delivery_s"]
            record["expires_at"] = event["observed_at"] + record["valid_for_s"]
        terminal = event["event"] in TERMINAL
        self.programs[pid] = _Program(revision, digest, terminal)
        self.latest[pid] = record
        self.audit.append(record)
        return dict(accepted=True, duplicate=False, terminal=terminal, program_id=pid, revision=revision)

    def snapshot(self, program_id: str, now: float) -> dict[str, Any] | None:
        value = self.latest.get(program_id)
        if value is None:
            return None
        out = dict(value)
        if out.get("expires_at", math.inf) <= now:
            out.pop("remaining_s", None)
            out.pop("valid_for_s", None)
            out.pop("max_delivery_s", None)
            out["forecast_expired"] = True
        elif "remaining_s" in out:
            out["effective_remaining_s"] = max(0., out["remaining_s"] - (now - out["observed_at"]))
        return out

    def jsonl(self) -> str:
        return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in self.audit)
