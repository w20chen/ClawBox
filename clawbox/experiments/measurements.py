"""Per-arm event capture, resource sampling and timing summaries."""
from __future__ import annotations

import json
import math
import statistics
import time
from collections import Counter
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Lock, RLock, Thread
from typing import Any

from .results import utcnow


class CgroupCpuSampler:
    """Measure actual CPU consumed by the experiment parent cgroup."""

    def __init__(self, cgroup: Path) -> None:
        self.stat_path = cgroup / "cpu.stat"
        cpus = (cgroup / "cpuset.cpus.effective").read_text(encoding="utf-8").strip()
        self.capacity_cores = sum(
            (int(end) - int(start) + 1) if separator else 1
            for item in cpus.split(",") if item
            for start, separator, end in [item.partition("-")]
        )
        if self.capacity_cores < 1:
            raise RuntimeError(f"experiment cgroup has no effective CPUs: {cgroup}")
        self.samples: list[tuple[float, dict[str, int]]] = []
        self.sample()

    def _read(self) -> dict[str, int]:
        values: dict[str, int] = {}
        for line in self.stat_path.read_text(encoding="utf-8").splitlines():
            name, value = line.split()
            values[name] = int(value)
        if "usage_usec" not in values:
            raise RuntimeError(f"cgroup CPU accounting is unavailable: {self.stat_path}")
        return values

    def sample(self) -> dict[str, int | float | None]:
        now = time.monotonic()
        values = self._read()
        average_cores = None
        if self.samples:
            previous_time, previous = self.samples[-1]
            elapsed_usec = (now - previous_time) * 1_000_000
            if elapsed_usec > 0:
                average_cores = max(
                    0.0, (values["usage_usec"] - previous["usage_usec"]) / elapsed_usec
                )
        self.samples.append((now, values))
        return {
            "capacity_cores": self.capacity_cores,
            "average_cores": average_cores,
            "utilization_fraction": (
                average_cores / self.capacity_cores
                if average_cores is not None else None
            ),
            **values,
        }

    def summary(self) -> dict[str, int | float | None]:
        self.sample()
        first_time, first = self.samples[0]
        last_time, last = self.samples[-1]
        elapsed = max(0.0, last_time - first_time)
        mean_cores = (
            max(0.0, last["usage_usec"] - first["usage_usec"]) / (elapsed * 1_000_000)
            if elapsed > 0 else None
        )
        interval_cores = [
            max(0.0, (current[1]["usage_usec"] - previous[1]["usage_usec"])
                / ((current[0] - previous[0]) * 1_000_000))
            for previous, current in zip(self.samples, self.samples[1:])
            if current[0] > previous[0]
        ]
        return {
            "measurement": "cgroup_v2_cpu_stat",
            "capacity_cores": self.capacity_cores,
            "elapsed_seconds": elapsed,
            "mean_cores": mean_cores,
            "peak_interval_cores": max(interval_cores) if interval_cores else None,
            "mean_utilization_fraction": (
                mean_cores / self.capacity_cores if mean_cores is not None else None
            ),
            "peak_interval_utilization_fraction": (
                max(interval_cores) / self.capacity_cores if interval_cores else None
            ),
            "usage_usec_delta": max(0, last["usage_usec"] - first["usage_usec"]),
            "user_usec_delta": max(0, last.get("user_usec", 0) - first.get("user_usec", 0)),
            "system_usec_delta": max(
                0, last.get("system_usec", 0) - first.get("system_usec", 0)
            ),
            "nr_throttled_delta": max(
                0, last.get("nr_throttled", 0) - first.get("nr_throttled", 0)
            ),
            "throttled_usec_delta": max(
                0, last.get("throttled_usec", 0) - first.get("throttled_usec", 0)
            ),
            "sample_count": len(self.samples),
        }


def percentile(values: list[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _make_time_span(
    name: str, start: Any, end: Any, *, role: str | None = None,
    operation: str | None = None, execution_id: str | None = None,
    start_monotonic: Any = None, end_monotonic: Any = None,
    service_seconds: Any = None, status: str | None = None,
    state_before: str | None = None, state_after: str | None = None,
    error_type: str | None = None, predicted_wait_seconds: Any = None,
    prediction_source: str | None = None,
    execution_scope: str | None = None,
) -> dict[str, Any] | None:
    """Render one span with wall and, when available, monotonic timing.

    Wall-clock fields make JSONL/results easy to correlate across processes;
    monotonic fields keep durations valid when the system clock is adjusted.
    Optional lifecycle fields are retained only when they are well-typed so a
    malformed observer record cannot make a result look like valid evidence.
    """
    if (
        isinstance(start, bool) or not isinstance(start, (int, float))
        or isinstance(end, bool) or not isinstance(end, (int, float))
        or not math.isfinite(float(start)) or not math.isfinite(float(end))
    ):
        return None
    start_wall = float(start)
    end_wall = float(end)
    start_mono = (
        float(start_monotonic)
        if isinstance(start_monotonic, (int, float))
        and not isinstance(start_monotonic, bool)
        and math.isfinite(float(start_monotonic))
        else None
    )
    end_mono = (
        float(end_monotonic)
        if isinstance(end_monotonic, (int, float))
        and not isinstance(end_monotonic, bool)
        and math.isfinite(float(end_monotonic))
        else None
    )
    duration = (
        max(0.0, end_mono - start_mono)
        if start_mono is not None and end_mono is not None
        else max(0.0, end_wall - start_wall)
    )
    span: dict[str, Any] = {
        "name": str(name),
        "start_unix_s": start_wall,
        "end_unix_s": end_wall,
        "duration_seconds": duration,
    }
    optional = {
        "role": role,
        "operation": operation,
        "execution_id": execution_id,
        "execution_scope": execution_scope,
        "start_monotonic_s": start_mono,
        "end_monotonic_s": end_mono,
        "service_seconds": service_seconds,
        "status": status,
        "state_before": state_before,
        "state_after": state_after,
        "error_type": error_type,
        "predicted_wait_seconds": predicted_wait_seconds,
        "prediction_source": prediction_source,
    }
    for key, value in optional.items():
        if value is not None:
            span[key] = value
    return span


def _record_time_span(timeline: dict[str, Any], name: str, start: Any, end: Any,
                      **kwargs: Any) -> None:
    span = _make_time_span(name, start, end, **kwargs)
    if span is not None:
        timeline.setdefault("recorded_time_spans", []).append(span)


def observed_tool_concurrency(sessions, *, execution_scope=None):
    """Sweep completed Tool operation intervals, not offered Agent counts.

    Timestamps originate in Runtime VMs; clock synchronization remains a
    prerequisite for cross-VM overlap. Failed sessions may lack complete spans.
    """
    edges = []
    for session in sessions:
        for span in session.get('timeline', {}).get('recorded_time_spans', []):
            if span['name'] != 'tool.operation':
                continue
            if execution_scope is not None and span.get('execution_scope') != execution_scope:
                continue
            start, end = span['start_unix_s'], span['end_unix_s']
            if end > start:
                edges.extend([(start, 1), (end, -1)])
    active = peak = 0
    area = 0.
    previous = min((t for t, _ in edges), default=0.)
    for timestamp, delta in sorted(edges):
        area += active * (timestamp-previous)
        active += delta
        peak = max(peak, active)
        previous = timestamp
    window = max((t for t, _ in edges), default=0.)-min((t for t, _ in edges), default=0.)
    return {'peak': peak if edges else None, 'mean_over_tool_window': area/window if window else None,
            'interval_count': len(edges)//2, 'scope': 'completed_tool_operation_intervals',
            'execution_scope': execution_scope or 'all_admitted_operations_including_backend_maintenance',
            'clock_requirement': 'synchronized_runtime_vm_wall_clocks'}


def build_time_spans(timeline: dict[str, Any]) -> list[dict[str, Any]]:
    """Build stable, machine-readable spans from session lifecycle markers."""
    pairs = (
        ("session", "session_started", "session_finished"),
        ("sandbox.create.queue", "sandbox_create_gate_wait_start",
         "sandbox_create_gate_acquired"),
        ("sandbox.create", "sandbox_create_start", "sandbox_ready"),
        ("sandbox.tool.create", "tool_create_start", "tool_ready"),
        ("sandbox.runtime.create", "runtime_create_start", "runtime_ready"),
        ("agent", "agent_execution_start", "final_agent_completion"),
        ("agent.to_final_response", "agent_execution_start", "final_response_observed"),
        ("validation", "validation_start", "validation_end"),
        ("sandbox.cleanup", "sandbox_cleanup_start", "sandbox_cleanup_end"),
    )
    spans: list[dict[str, float | str]] = []
    for name, start_key, end_key in pairs:
        start = timeline.get(start_key)
        end = timeline.get(end_key)
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            continue
        span = _make_time_span(name, start, end)
        if span is not None:
            spans.append(span)
    for item in timeline.get("recorded_time_spans", []):
        if isinstance(item, dict) and item.get("name"):
            spans.append(dict(item))
    for item in timeline.get("lifecycle_timings", []):
        if not isinstance(item, dict):
            continue
        operation = str(item.get("operation") or "").strip()
        if not operation:
            continue
        role = str(item.get("role") or "sandbox").strip() or "sandbox"
        span = _make_time_span(
            f"sandbox.{role}.{operation}",
            item.get("started_unix_s"), item.get("completed_unix_s"),
            role=role, operation=operation,
            start_monotonic=item.get("started_monotonic_s"),
            end_monotonic=item.get("completed_monotonic_s"),
            service_seconds=item.get("service_seconds"),
            status=item.get("status"), state_before=item.get("state_before"),
            state_after=item.get("state_after"), error_type=item.get("error_type"),
        )
        if span is not None:
            for key in (
                "host_memory_before", "host_memory_after",
                "host_observed_reclaimed_bytes", "host_observed_growth_bytes",
            ):
                if item.get(key) is not None:
                    span[key] = item[key]
            spans.append(span)
    return spans


def enrich_tool_execution_observations(
    records: list[dict[str, Any]],
    cgroup_artifacts: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach validated guest execution measurements to admission records."""
    expected_ids = {str(item.get("execution_id") or "") for item in records}
    if "" in expected_ids or expected_ids != set(cgroup_artifacts):
        raise RuntimeError(
            "prediction/cgroup execution identity mismatch: "
            f"predictions={sorted(expected_ids)!r} "
            f"cgroups={sorted(cgroup_artifacts)!r}"
        )
    enriched: list[dict[str, Any]] = []
    for item in records:
        execution_id = str(item["execution_id"])
        cgroup = cgroup_artifacts[execution_id]
        actual_mib = (float(cgroup["memory_rss_peak_bytes"]) / (1024.0 * 1024.0)
                      if cgroup.get("memory_rss_peak_bytes") is not None else None)
        duration = max(0.0, float(cgroup["ts_end"]) - float(cgroup["ts_start"]))
        row = dict(item)
        row.update({
            "actual_measured_memory_mib": actual_mib,
            "actual_memory_metric": "tool_guest_cgroup_v2_memory_rss_peak_bytes",
            "actual_execution_duration_seconds": duration,
            "actual_cpu_utilization_avg_cores": cgroup.get("cpu_utilization_avg_cores"),
            "telemetry_validity": cgroup.get("sampling_quality", "unknown"),
            "telemetry_eligible_for_kb": cgroup.get("eligible_for_kb"),
        })
        if cgroup.get("memory_eligible") is True and cgroup.get("memory_measurement") == "guest_memtotal_minus_memavailable":
            extra = cgroup.get("memory_extra_peak_bytes")
            if isinstance(extra, (int, float)) and math.isfinite(extra) and extra >= 0:
                row["actual_extra_memory_mib"] = extra / 1024**2
                if row.get("prediction_quantile") == 0.5:
                    value = row.get("predicted_guest_extra_memory_mib")
                    if value is not None:
                        row["p50_extra_memory_error_mib"] = float(value) - extra / 1024**2
        row["memory_unavailable_reason"] = cgroup.get("memory_unavailable_reason")
        predicted_guest = row.get("predicted_guest_memory_p90_mib")
        if predicted_guest is not None and actual_mib is not None:
            predicted_mib = float(predicted_guest)
            signed_error = predicted_mib - actual_mib
            row.update({
                "prediction_error_mib": signed_error,
                "prediction_absolute_error_mib": abs(signed_error),
                "prediction_underestimate_mib": max(0.0, -signed_error),
                "prediction_covered_actual": predicted_mib >= actual_mib,
            })
        predicted_host = row.get("predicted_incremental_memory_mib")
        actual_host = row.get("actual_host_execution_increment_mib")
        if (predicted_host is not None and actual_host is not None
                and row.get("admission_prediction_target") == "host_cgroup_memory_current_increment"):
            host_error = float(predicted_host) - float(actual_host)
            row.update({
                "host_increment_prediction_error_mib": host_error,
                "host_increment_prediction_absolute_error_mib": abs(host_error),
                "host_increment_prediction_covered_actual": host_error >= 0,
            })
        enriched.append(row)
    records[:] = enriched
    return enriched


def summarize_tool_execution_observations(
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Produce paper-facing prediction and telemetry aggregates."""
    # Backend probes are admitted and measured, but are not logical Agent Tool
    # calls and must not dilute command-prediction statistics.
    records = [
        item for item in records
        if item.get("execution_scope", "agent-tool") == "agent-tool"
    ]
    errors = [
        float(item["prediction_error_mib"])
        for item in records if item.get("prediction_error_mib") is not None
    ]
    absolute_errors = [
        float(item["prediction_absolute_error_mib"])
        for item in records if item.get("prediction_absolute_error_mib") is not None
    ]
    underestimates = [
        float(item["prediction_underestimate_mib"])
        for item in records if item.get("prediction_underestimate_mib") is not None
    ]
    prediction_records = [
        item for item in records
        if item.get("prediction_source") in {
            "runtime_clawtune_immutable_kb", "runtime_clawtune_cold_start_kb",
            "host_live_clawtune",
        }
    ]
    # Host-live levels are named by the seed policy. The selector records the
    # higher-priority choices it skipped before selecting this estimate.
    fallback_records = [
        item for item in prediction_records
        if (item.get("unavailable_models")
            if item["prediction_source"] == "host_live_clawtune"
            else item.get("fallback_level") not in {"exact_command", "lattice"})
    ]
    covered = [
        bool(item["prediction_covered_actual"])
        for item in records if item.get("prediction_covered_actual") is not None
    ]
    relative_errors = [
        float(item["prediction_absolute_error_mib"])
        / float(item["actual_measured_memory_mib"])
        for item in records
        if item.get("prediction_absolute_error_mib") is not None
        and float(item.get("actual_measured_memory_mib") or 0) > 0
    ]
    over_reservation_ratios = [
        float(item["admitted_reservation_mib"])
        / float(item["actual_host_execution_increment_mib"])
        for item in records
        if item.get("admitted_reservation_mib") is not None
        and float(item.get("actual_host_execution_increment_mib") or 0) > 0
    ]
    pinball_losses = []
    for item in records:
        predicted = item.get("predicted_guest_memory_p90_mib")
        actual = item.get("actual_measured_memory_mib")
        if predicted is None or actual is None:
            continue
        residual = float(actual) - float(predicted)
        pinball_losses.append(0.9 * residual if residual >= 0 else -0.1 * residual)
    host_coverage = [
        bool(item["host_increment_prediction_covered_actual"])
        for item in records
        if item.get("host_increment_prediction_covered_actual") is not None
    ]

    def distribution(field: str) -> dict[str, int]:
        result: dict[str, int] = {}
        for item in records:
            value = str(item.get(field) or "unknown")
            result[value] = result.get(value, 0) + 1
        return result

    return {
        "p50_extra_memory_measured_count": sum(r.get("p50_extra_memory_error_mib") is not None for r in records),
        "p50_extra_memory_mae_mib": (statistics.fmean(abs(r["p50_extra_memory_error_mib"]) for r in records
            if r.get("p50_extra_memory_error_mib") is not None) if any(r.get("p50_extra_memory_error_mib") is not None for r in records) else None),
        "p50_source_counts": distribution("fallback_level"),
        "tool_execution_observation_count": len(records),
        "telemetry_valid_count": sum(
            item.get("telemetry_validity") == "valid" for item in records
        ),
        "telemetry_invalid_count": sum(
            item.get("telemetry_validity") != "valid" for item in records
        ),
        "prediction_observation_count": len(prediction_records),
        "prediction_fallback_count": len(fallback_records),
        "prediction_fallback_rate": (
            len(fallback_records) / len(prediction_records)
            if prediction_records else None
        ),
        "prediction_error_mean_mib": statistics.fmean(errors) if errors else None,
        "prediction_error_p90_mib": percentile(errors, 0.90),
        "prediction_absolute_error_p90_mib": percentile(absolute_errors, 0.90),
        "prediction_underestimate_p90_mib": percentile(underestimates, 0.90),
        "prediction_coverage_fraction": (
            sum(covered) / len(covered) if covered else None
        ),
        "prediction_exceedance_rate": (
            1.0 - sum(covered) / len(covered) if covered else None
        ),
        "prediction_relative_absolute_error_mean": (
            statistics.fmean(relative_errors) if relative_errors else None
        ),
        "reservation_over_actual_mean_ratio": (
            statistics.fmean(over_reservation_ratios)
            if over_reservation_ratios else None
        ),
        "prediction_p90_pinball_loss_mean_mib": (
            statistics.fmean(pinball_losses) if pinball_losses else None
        ),
        "host_increment_prediction_coverage_fraction": (
            sum(host_coverage) / len(host_coverage) if host_coverage else None
        ),
        "host_increment_prediction_exceedance_rate": (
            1.0 - sum(host_coverage) / len(host_coverage)
            if host_coverage else None
        ),
        "prediction_source_distribution": distribution("prediction_source"),
        "prediction_fallback_level_distribution": distribution("fallback_level"),
    }


class ArmActivityTracker:
    """In-memory task/queue state derived from existing transition events."""

    _MAX_PENDING_TRANSITIONS = 4096

    _EVENTS = frozenset({
        'session_dispatched', 'sandbox_prepare_gate_wait_started',
        'sandbox_prepare_gate_acquired', 'sandbox_prepare_gate_released',
        'sandbox_create_gate_wait_started', 'sandbox_create_gate_acquired',
        'pair_ready', 'agent_runnable', 'model_wait_started', 'model_response_ready',
        'tool_admission_queued', 'tool_admitted', 'tool_progress_timing',
        'tool_completed', 'tool_admission_abandoned', 'tool_admission_failed',
        'session_complete', 'session_failed',
    })

    def __init__(self, total_sessions: int) -> None:
        self.total_sessions = total_sessions
        self.started_monotonic = time.monotonic()
        self.lock = RLock()
        self.pending = SimpleQueue()
        self.dropped_transitions = 0
        self.offered: set[str] = set()
        self.vm_create_waiting: dict[str, float] = {}
        self.vm_creating: dict[str, float] = {}
        self.agent_starting: dict[str, float] = {}
        self.activated: set[str] = set()
        self.ever_activated: set[str] = set()
        self.llm_waiting: dict[str, float] = {}
        self.tool_admission_waiting: dict[str, tuple[str, float]] = {}
        self.tool_admitted_waiting_start: dict[str, tuple[str, float]] = {}
        self.tool_executing: dict[str, tuple[str, float]] = {}
        self.vm_prepare_waiting: dict[str, float] = {}
        self.vm_preparing: dict[str, float] = {}
        self.completed: set[str] = set()
        self.failed: set[str] = set()

    @staticmethod
    def _oldest(values: Any, now: float) -> float:
        starts = [
            value[1] if isinstance(value, tuple) else value
            for value in values
        ]
        return max(0.0, now - min(starts)) if starts else 0.0

    def _drop_session_operations(self, session_id: str) -> None:
        for operations in (
            self.tool_admission_waiting,
            self.tool_admitted_waiting_start,
            self.tool_executing,
        ):
            for execution_id in [
                key for key, value in operations.items() if value[0] == session_id
            ]:
                operations.pop(execution_id, None)

    def observe(self, event: dict[str, Any], *, now: float | None = None) -> None:
        if event.get('event') not in self._EVENTS or not event.get('session_id'):
            return
        # Producers never wait behind a reporting snapshot. A snapshot drains
        # these compact transitions before reading the resulting state.
        record = {key: event[key] for key in
                  ('event','session_id','execution_id','phase','valid') if key in event}
        if self.pending.qsize() >= self._MAX_PENDING_TRANSITIONS:
            # This tracker is reporting-only. Bound its work and memory under
            # high event rates instead of delaying the actual memory sampler.
            self.dropped_transitions += 1
            return
        self.pending.put((record, time.monotonic() if now is None else now))

    def _apply(self, event: dict[str, Any], *, now: float) -> None:
        now = time.monotonic() if now is None else now
        name = str(event.get("event") or "")
        session_id = str(event.get("session_id") or "")
        execution_id = str(event.get("execution_id") or "")
        if not session_id:
            return
        with self.lock:
            if name == "session_dispatched":
                self.offered.add(session_id)
            elif name == "sandbox_prepare_gate_wait_started":
                self.vm_prepare_waiting[session_id] = now
            elif name == "sandbox_prepare_gate_acquired":
                self.vm_prepare_waiting.pop(session_id, None)
                self.vm_preparing[session_id] = now
            elif name == "sandbox_prepare_gate_released":
                self.vm_preparing.pop(session_id, None)
            elif name == "sandbox_create_gate_wait_started":
                self.vm_create_waiting[session_id] = now
            elif name == "sandbox_create_gate_acquired":
                self.vm_create_waiting.pop(session_id, None)
                self.vm_creating[session_id] = now
            elif name == "pair_ready":
                self.vm_creating.pop(session_id, None)
                self.agent_starting[session_id] = now
            elif name == "agent_runnable":
                self.vm_creating.pop(session_id, None)
                self.agent_starting.pop(session_id, None)
                self.activated.add(session_id)
                self.ever_activated.add(session_id)
            elif name == "model_wait_started":
                self.llm_waiting[session_id] = now
            elif name == "model_response_ready":
                self.llm_waiting.pop(session_id, None)
            elif name == "tool_admission_queued" and execution_id:
                self.tool_admission_waiting[execution_id] = (session_id, now)
            elif name == "tool_admitted" and execution_id:
                self.tool_admission_waiting.pop(execution_id, None)
                self.tool_admitted_waiting_start[execution_id] = (session_id, now)
            elif name == "tool_progress_timing" and execution_id:
                if event.get("phase") == "start":
                    self.tool_admission_waiting.pop(execution_id, None)
                    self.tool_admitted_waiting_start.pop(execution_id, None)
                    self.tool_executing[execution_id] = (session_id, now)
                elif event.get("phase") == "end":
                    self.tool_executing.pop(execution_id, None)
            elif name in {
                "tool_completed", "tool_admission_abandoned", "tool_admission_failed",
            } and execution_id:
                self.tool_admission_waiting.pop(execution_id, None)
                self.tool_admitted_waiting_start.pop(execution_id, None)
                self.tool_executing.pop(execution_id, None)
            elif name in {"session_complete", "session_failed"}:
                self.vm_prepare_waiting.pop(session_id, None)
                self.vm_preparing.pop(session_id, None)
                self.vm_create_waiting.pop(session_id, None)
                self.vm_creating.pop(session_id, None)
                self.agent_starting.pop(session_id, None)
                self.llm_waiting.pop(session_id, None)
                self.activated.discard(session_id)
                self._drop_session_operations(session_id)
                if name == "session_complete" and event.get("valid") is True:
                    self.completed.add(session_id)
                    self.failed.discard(session_id)
                else:
                    self.failed.add(session_id)
                    self.completed.discard(session_id)

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self.lock:
            pending_before = self.pending.qsize()
            for _ in range(min(pending_before, self._MAX_PENDING_TRANSITIONS)):
                event, observed = self.pending.get_nowait()
                self._apply(event, now=observed)
            elapsed = max(now - self.started_monotonic, 1e-9)
            terminal = self.completed | self.failed
            active = self.activated - terminal
            return {
                "measurement": (
                    "partial" if self.dropped_transitions or self.pending.qsize()
                    else "exact"
                ),
                "pending_transitions": self.pending.qsize(),
                "dropped_transitions": self.dropped_transitions,
                "total_sessions": self.total_sessions,
                "not_yet_offered_sessions": max(
                    0, self.total_sessions - len(self.offered)
                ),
                "offered_sessions": len(self.offered),
                "offered_not_activated_sessions": len(
                    self.offered - self.ever_activated - terminal
                ),
                "vm_prepare_waiting_sessions": len(self.vm_prepare_waiting),
                "vm_prepare_wait_oldest_seconds": self._oldest(
                    self.vm_prepare_waiting.values(), now
                ),
                "vm_preparing_sessions": len(self.vm_preparing),
                "vm_create_waiting_sessions": len(self.vm_create_waiting),
                "vm_create_wait_oldest_seconds": self._oldest(
                    self.vm_create_waiting.values(), now
                ),
                "vm_creating_sessions": len(self.vm_creating),
                "pair_ready_agent_starting_sessions": len(self.agent_starting),
                "agent_starting_oldest_seconds": self._oldest(
                    self.agent_starting.values(), now
                ),
                "activated_running_sessions": len(active),
                "idle_at_llm_sessions": len(set(self.llm_waiting) & active),
                "agent_active_sessions": len(active - set(self.llm_waiting)),
                "tool_admission_waiting_operations": len(
                    self.tool_admission_waiting
                ),
                "tool_admission_waiting_tasks": len({
                    value[0] for value in self.tool_admission_waiting.values()
                }),
                "tool_admission_wait_oldest_seconds": self._oldest(
                    self.tool_admission_waiting.values(), now
                ),
                "tool_admitted_waiting_start_operations": len(
                    self.tool_admitted_waiting_start
                ),
                "tool_executing_operations": len(self.tool_executing),
                "tool_executing_tasks": len({
                    value[0] for value in self.tool_executing.values()
                }),
                "completed_sessions": len(self.completed),
                "failed_sessions": len(self.failed),
                "offered_rate_per_second": len(self.offered) / elapsed,
                "activation_rate_per_second": (
                    len(self.ever_activated) / elapsed
                ),
                "completion_rate_per_second": len(terminal) / elapsed,
            }


def aggregate_admission_queue_snapshots(
    domains: dict[str, Any], *, blocking: bool = True,
) -> dict[str, Any]:
    """Combine disjoint per-NUMA queues without re-reading kernel state."""
    unavailable = []
    per_domain = {}
    for name, domain in domains.items():
        snapshot = domain.coordinator.queue_snapshot(blocking=blocking)
        if snapshot is None:
            unavailable.append(name)
            snapshot = {"measurement": "unavailable_admission_lock_busy"}
        per_domain[name] = snapshot
    by_class: Counter[str] = Counter()
    blockers: Counter[str] = Counter()
    summed = Counter()
    for snapshot in per_domain.values():
        by_class.update(snapshot.get("admission_queue_depth_by_class", {}))
        blockers.update(snapshot.get("admission_queue_last_blockers", {}))
        for field in (
            "admission_queue_depth", "admission_queue_tasks",
            "tool_admission_queue_tasks", "admission_queue_resident_vms",
            "registered_sessions", "model_waiting_sessions",
            "tool_active_sessions", "eviction_in_progress_sessions",
        ):
            summed[field] += int(snapshot.get(field, 0))
    totals = dict(summed)
    if unavailable:
        totals = {field: None for field in (
            "admission_queue_depth", "admission_queue_tasks",
            "tool_admission_queue_tasks", "admission_queue_resident_vms",
            "registered_sessions", "model_waiting_sessions",
            "tool_active_sessions", "eviction_in_progress_sessions",
        )}
    return {
        **totals,
        "measurement": "partial" if unavailable else "exact",
        "unavailable_domains": unavailable,
        "admission_queue_depth_by_class": dict(by_class),
        "admission_queue_last_blockers": dict(blockers),
        "admission_queue_oldest_seconds": None if unavailable else max(
            (float(value.get("admission_queue_oldest_seconds", 0.0))
             for value in per_domain.values()),
            default=0.0,
        ),
        "per_domain": per_domain,
    }


class EventWriter:
    _FLUSH_EVENT_COUNT = 128
    _FLUSH_INTERVAL_SECONDS = 0.25

    def __init__(self, path: Path, *,
                 compact_diagnostics: bool = False,
                 activity_tracker: ArmActivityTracker | None = None,
                 context: dict[str, Any] | None = None,
                 session_case_ids: dict[str, str] | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.compact_diagnostics = compact_diagnostics
        self.lock = Lock()
        self.sequence = 0
        self.activity_tracker = activity_tracker
        self.context = dict(context or {})
        self.session_case_ids = dict(session_case_ids or {})
        self._encode = json.JSONEncoder(separators=(',', ':')).encode
        self.stream = self.path.open("a", encoding="utf-8", buffering=1024 * 1024)
        self.last_flush = time.monotonic()
        self.closed = False
        self.error = None
        self.pending = SimpleQueue()
        self.writer = Thread(target=self._write_pending, name='experiment-events', daemon=True)
        self.writer.start()

    def _check_error(self):
        if self.error is not None:
            raise RuntimeError('experiment event log write failed') from self.error

    def _write_pending(self):
        rows = []
        def save():
            if self.error is None:
                try:
                    if rows:
                        self.stream.write(''.join(rows))
                    self.stream.flush()
                except Exception as exc:
                    self.error = exc
            rows.clear()
            self.last_flush = time.monotonic()
        try:
            while True:
                try:
                    item = self.pending.get(timeout=self._FLUSH_INTERVAL_SECONDS)
                except Empty:
                    if rows:
                        save()
                    continue
                if item is None:
                    save()
                    break
                if isinstance(item, Event):
                    save()
                    item.set()
                else:
                    payload, queued_ns, prepared_ns = item
                    delay_ns = time.monotonic_ns()-queued_ns
                    rows.append(f'{{"sequence_no":{self.sequence},'
                                f'"event_writer_lock_wait_ns":0,'
                                f'"event_writer_prepare_ns":{prepared_ns},'
                                f'"event_writer_queue_delay_ns":{delay_ns},' + payload[1:] + '\n')
                    self.sequence += 1
                    if (len(rows) >= self._FLUSH_EVENT_COUNT
                            or time.monotonic()-self.last_flush >= self._FLUSH_INTERVAL_SECONDS):
                        save()
        finally:
            try:
                self.stream.close()
            except Exception as exc:
                self.error = self.error or exc

    def write(self, event: dict[str, Any]) -> None:
        # Occurrence timestamps stay producer-side; only the consumer assigns
        # file sequence numbers. SimpleQueue.put does not wait for the writer.
        monotonic_ns = time.monotonic_ns()
        wall_time = utcnow().isoformat()
        wall_time_ns = str(time.time_ns())
        self._check_error()
        if self.closed:
            raise RuntimeError('event writer is closed')
        row = {
            'schema_version': 1,
            'wall_time': wall_time,
            'wall_time_ns': wall_time_ns,
            'monotonic_time_ns': str(monotonic_ns),
            **self.context,
            **event,
        }
        session_id = str(row.get('session_id') or '')
        if session_id and 'case_id' not in row:
            case_id = self.session_case_ids.get(session_id)
            if case_id is not None:
                row['case_id'] = case_id
        # Snapshot nested payloads before enqueueing. Encoding and file I/O
        # must not hold the lock shared by all experiment callbacks.
        payload = self._encode(row)
        if self.activity_tracker is not None:
            self.activity_tracker.observe(event, now=monotonic_ns / 1_000_000_000)
        queued_ns = time.monotonic_ns()
        self.pending.put((payload, queued_ns, queued_ns-monotonic_ns))
        # Normal close follows producer shutdown. Reject a late shutdown-racing
        # write rather than returning success for an event after the sentinel.
        if self.closed:
            raise RuntimeError('event writer is closed')

    def flush(self) -> None:
        barrier = Event()
        with self.lock:
            closed = self.closed
            if not closed:
                self.pending.put(barrier)
        if closed:
            self.writer.join()
        else:
            barrier.wait()
        self._check_error()

    def close(self) -> None:
        with self.lock:
            if not self.closed:
                self.closed = True
                self.pending.put(None)
        self.writer.join()
        self._check_error()
