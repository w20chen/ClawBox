"""CPU-feedback policies for bounded decode-first scheduling.

Decode-first only chooses between two native vLLM scheduler calls.  The
decode-admission-first mode instead uses vLLM's native priority queue and
assigns decode requests ahead of prefill requests.  Neither mode rewrites a
SchedulerOutput or owns KV state.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import math
import time
from typing import Any, Callable


MODES = ("off", "decode-first", "decode-admission-first")


class FeedbackError(ValueError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def configuration(*, mode: str = "off", feedback_interval_seconds: float = 1.0,
                  activation_floor_utilization: float = 0.0,
                  enter_utilization: float = 0.90, exit_utilization: float = 0.95,
                  enter_samples: int = 2, stale_seconds: float = 3.0,
                  throttle_steps: int = 3, release_steps: int = 1) -> dict:
    """Validate and normalize the public policy configuration."""
    if mode not in MODES:
        raise ValueError(f"cpu_refill mode must be one of {MODES}")
    numbers = {
        "feedback_interval_seconds": feedback_interval_seconds,
        "activation_floor_utilization": activation_floor_utilization,
        "enter_utilization": enter_utilization,
        "exit_utilization": exit_utilization,
        "stale_seconds": stale_seconds,
    }
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) for value in numbers.values()):
        raise ValueError("cpu_refill time and utilization values must be finite numbers")
    if feedback_interval_seconds <= 0 or stale_seconds <= feedback_interval_seconds:
        raise ValueError("cpu_refill requires stale_seconds > feedback_interval_seconds > 0")
    if not 0 <= activation_floor_utilization < enter_utilization < exit_utilization <= 1:
        raise ValueError(
            "cpu_refill requires 0 <= activation floor < enter utilization "
            "< exit utilization <= 1"
        )
    integers = {
        "enter_samples": enter_samples,
        "throttle_steps": throttle_steps,
        "release_steps": release_steps,
    }
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1
           for value in integers.values()):
        raise ValueError("cpu_refill sample and cadence counts must be positive integers")
    return dict(mode=mode, feedback_interval_seconds=float(feedback_interval_seconds),
                activation_floor_utilization=float(activation_floor_utilization),
                enter_utilization=float(enter_utilization),
                exit_utilization=float(exit_utilization), enter_samples=enter_samples,
                stale_seconds=float(stale_seconds), throttle_steps=throttle_steps,
                release_steps=release_steps)


@dataclass(frozen=True)
class ScheduleDecision:
    applied: bool = False
    throttle_prefills: bool = False
    throttle_effective: bool = False
    prefill_ids: frozenset[str] = frozenset()
    decode_ids: frozenset[str] = frozenset()


class CpuRefillPolicy:
    """Shared policy state for every engine in one simulated cluster."""

    def __init__(self, cfg: dict, service_id: str, *,
                 monotonic: Callable[[], float] = time.monotonic,
                 wall_time: Callable[[], float] = time.time):
        self.config = configuration(**cfg)
        self.service_id = service_id
        self.enabled = self.config["mode"] != "off"
        self.priority_enabled = self.config["mode"] == "decode-admission-first"
        self._monotonic, self._wall_time = monotonic, wall_time
        self.active = False
        self.low_samples = 0
        self.last_feedback_monotonic: float | None = None
        self.last_feedback: dict | None = None
        self.identity: tuple[str, str, str] | None = None
        self.last_sequence = -1
        self.active_started: float | None = None
        self.active_seconds = 0.0
        self.transitions: list[dict] = []
        self.counters: Counter[str] = Counter()
        self.engine_phases: Counter[str] = Counter()
        self.affected_engines: set[str] = set()
        self.batch_composition: Counter[str] = Counter()

    def request_priority(self, kind: str) -> int:
        """Return the native vLLM priority; lower values run first."""
        if not self.priority_enabled:
            return 0
        if kind == "decode":
            if self.active:
                self.counters["decode_priority_requests"] += 1
                return 0
            self.counters["decode_native_priority_requests"] += 1
            return 1
        self.counters["prefill_priority_requests"] += 1
        return 1

    @staticmethod
    def _number(body: dict, name: str, *, minimum: float | None = None) -> float:
        value = body.get(name)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or (minimum is not None and value < minimum)):
            raise FeedbackError(400, f"cpu feedback {name} is invalid")
        return float(value)

    @staticmethod
    def _count(body: dict, name: str) -> int:
        value = body.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise FeedbackError(400, f"cpu feedback {name} must be a nonnegative integer")
        return value

    def _transition(self, active: bool, reason: str, now: float) -> None:
        if self.active == active:
            return
        if self.active_started is not None:
            self.active_seconds += max(0.0, now - self.active_started)
            self.active_started = None
        self.active = active
        if active:
            self.active_started = now
            self.counters["entries"] += 1
        else:
            self.counters["exits"] += 1
        self.transitions.append(dict(active=active, reason=reason,
                                     server_unix_s=self._wall_time(),
                                     feedback_sequence=self.last_sequence))

    def feedback(self, body: dict) -> dict:
        if not self.enabled:
            raise FeedbackError(409, "cpu_refill is disabled for this service")
        if not isinstance(body, dict):
            raise FeedbackError(400, "cpu feedback must be a JSON object")
        if body.get("service_id") != self.service_id:
            raise FeedbackError(409, "cpu feedback service identity mismatch")
        identity = tuple(body.get(name) for name in ("run_id", "attempt_id", "arm_id"))
        if any(not isinstance(value, str) or not value for value in identity):
            raise FeedbackError(400, "cpu feedback requires run_id, attempt_id and arm_id")
        if self.identity is not None and identity != self.identity:
            raise FeedbackError(409, "cpu feedback run identity changed")
        sequence = body.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise FeedbackError(400, "cpu feedback sequence must be a nonnegative integer")
        if sequence <= self.last_sequence:
            raise FeedbackError(409, "cpu feedback sequence is duplicate or stale")
        sample_time = self._number(body, "sample_monotonic_s", minimum=0.0)
        utilization = self._number(body, "utilization_fraction", minimum=0.0)
        if utilization > 1.5:  # tolerate short accounting bursts, but reject unit mistakes
            raise FeedbackError(400, "cpu feedback utilization_fraction is implausible")
        capacity = self._number(body, "capacity_cores", minimum=1.0)
        average = self._number(body, "average_cores", minimum=0.0)
        ready = self._count(body, "ready_tool_operations")
        blocked = self._count(body, "resource_blocked_tool_operations")
        executing = self._count(body, "tool_executing_operations")
        now = self._monotonic()
        if sample_time > now + 1.0:
            raise FeedbackError(400, "cpu feedback sample time is in the future")

        self.identity = identity
        self.last_sequence = sequence
        self.last_feedback_monotonic = sample_time
        self.last_feedback = dict(sequence=sequence, sample_monotonic_s=sample_time,
                                  utilization_fraction=utilization, capacity_cores=capacity,
                                  average_cores=average, ready_tool_operations=ready,
                                  resource_blocked_tool_operations=blocked,
                                  tool_executing_operations=executing,
                                  sample_unix_s=body.get("sample_unix_s"))
        self.counters["feedback_samples"] += 1
        age = max(0.0, now - sample_time)
        if ready:
            self.counters["feedback_ready_tool_backlog_samples"] += 1
        if blocked:
            self.counters["feedback_resource_blocked_tool_samples"] += 1
        # Actual CPU use is the activation signal.  A global zero-backlog
        # requirement made the policy inert at large scale: one unrelated Tool
        # waiting anywhere disabled every GPU engine even while the measured
        # CPU cgroup had spare capacity.  Keep the queue fields as evidence,
        # but do not substitute them for the measured resource state.
        reason = "stale_feedback" if age > self.config["stale_seconds"] else None

        if self.active:
            if reason is not None:
                self._transition(False, reason, now)
                self.low_samples = 0
            elif utilization < self.config["activation_floor_utilization"]:
                # Decode-first is counterproductive before a CPU/Tool pipeline
                # exists: suppressing prefills then starves the decodes that
                # would create the first useful Tool work.  Restore native
                # scheduling below the measured activation band.
                self._transition(False, "below_activation_floor", now)
                self.low_samples = 0
            elif utilization >= self.config["exit_utilization"]:
                self._transition(False, "cpu_recovered", now)
                self.low_samples = 0
        else:
            if (reason is None
                    and self.config["activation_floor_utilization"] <= utilization
                    < self.config["enter_utilization"]):
                self.low_samples += 1
                if self.low_samples >= self.config["enter_samples"]:
                    self._transition(True, "sustained_low_cpu", now)
            else:
                self.low_samples = 0
        return dict(accepted=True, sequence=sequence, active=self.active,
                    low_samples=self.low_samples, feedback_age_seconds=age)

    @staticmethod
    def _candidate_sets(scheduler: Any) -> tuple[frozenset[str], frozenset[str]]:
        requests = {}
        for name in ("running", "waiting", "kv_holding_waiting", "deferred_waiting"):
            for request in getattr(scheduler, name, ()):
                requests.setdefault(str(request.request_id), (request, name))
        prefills, decodes = set(), set()
        for rid, (request, queue) in requests.items():
            computed = int(getattr(request, "num_computed_tokens", 0))
            computed += int(getattr(request, "num_in_flight_tokens", 0))
            prompt = int(getattr(request, "num_prompt_tokens", 0))
            if bool(getattr(request, "is_prefill_chunk", False)) or computed < prompt:
                prefills.add(rid)
            elif queue == "running":
                # vLLM enables throttle_prefills only when a running decode can
                # use the released budget. A waiting decode is not sufficient.
                decodes.add(rid)
        return frozenset(prefills), frozenset(decodes)

    def before_schedule(self, scheduler: Any, engine_id: str) -> ScheduleDecision:
        self.counters["schedule_calls"] += 1
        if not self.enabled:
            return ScheduleDecision()
        if self.priority_enabled:
            # The native priority scheduler consumes the per-request priorities
            # assigned at admission. Keep its normal token work-conserving
            # schedule call; do not throttle an in-progress prefill batch.
            now = self._monotonic()
            if (self.last_feedback_monotonic is None
                    or now - self.last_feedback_monotonic > self.config["stale_seconds"]):
                if self.active:
                    self._transition(False, "stale_feedback", now)
                self.low_samples = 0
                self.counters["native_stale_or_missing"] += 1
            self.counters["priority_schedule_calls"] += 1
            return ScheduleDecision()
        now = self._monotonic()
        if (self.last_feedback_monotonic is None
                or now - self.last_feedback_monotonic > self.config["stale_seconds"]):
            if self.active:
                self._transition(False, "stale_feedback", now)
            self.low_samples = 0
            self.counters["native_stale_or_missing"] += 1
            return ScheduleDecision()
        if not self.active:
            self.counters["native_inactive"] += 1
            return ScheduleDecision()
        prefills, decodes = self._candidate_sets(scheduler)
        if not prefills or not decodes:
            self.counters["native_non_mixed"] += 1
            return ScheduleDecision(prefill_ids=prefills, decode_ids=decodes)
        cycle = self.config["throttle_steps"] + self.config["release_steps"]
        phase = self.engine_phases[engine_id] % cycle
        self.engine_phases[engine_id] += 1
        throttle = phase < self.config["throttle_steps"]
        effective = throttle and not bool(getattr(scheduler, "prefill_capacity_bound", False))
        self.counters["mixed_candidate_steps"] += 1
        self.counters["throttle_requested_steps" if throttle else "release_steps"] += 1
        if effective:
            self.counters["throttled_steps"] += 1
        elif throttle:
            self.counters["throttle_capacity_bypass_steps"] += 1
        self.affected_engines.add(engine_id)
        return ScheduleDecision(True, throttle, effective, prefills, decodes)

    def after_schedule(self, decision: ScheduleDecision, output: Any) -> None:
        if not decision.applied:
            return
        mode = ("throttle" if decision.throttle_effective else
                "capacity-release" if decision.throttle_prefills else "release")
        decode_tokens = prefill_tokens = decode_requests = prefill_requests = 0
        for rid, tokens in output.num_scheduled_tokens.items():
            if str(rid) in decision.prefill_ids:
                prefill_tokens += int(tokens)
                prefill_requests += 1
            else:
                decode_tokens += int(tokens)
                decode_requests += 1
        self.counters[f"{mode}_decode_tokens"] += decode_tokens
        self.counters[f"{mode}_prefill_tokens"] += prefill_tokens
        self.counters[f"{mode}_decode_requests"] += decode_requests
        self.counters[f"{mode}_prefill_requests"] += prefill_requests
        composition = ("mixed" if decode_requests and prefill_requests else
                       "decode" if decode_requests else "prefill" if prefill_requests else "empty")
        self.batch_composition[f"{mode}:{composition}"] += 1

    def stats(self) -> dict:
        now = self._monotonic()
        active_seconds = self.active_seconds
        if self.active_started is not None:
            active_seconds += max(0.0, now - self.active_started)
        age = (None if self.last_feedback_monotonic is None else
               max(0.0, now - self.last_feedback_monotonic))
        return dict(config=dict(self.config), state=dict(active=self.active,
                    priority_active=self.priority_enabled and self.active,
                    low_samples=self.low_samples, feedback_age_seconds=age,
                    last_sequence=self.last_sequence,
                    run_identity=(None if self.identity is None else dict(
                        zip(("run_id", "attempt_id", "arm_id"), self.identity)))),
                    active_seconds=active_seconds, counters=dict(self.counters),
                    affected_engines=sorted(self.affected_engines),
                    batch_composition=dict(self.batch_composition),
                    last_feedback=self.last_feedback, transitions=list(self.transitions))
