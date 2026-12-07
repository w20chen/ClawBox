#!/usr/bin/env python3
"""Attribute measured CPU time in a frozen ClawBox experiment window.

This intentionally separates top-level meters from nested annotations.  Tool
command and guest collector CPU are contained in the sandbox cgroup total;
lifecycle client CPU is contained in the worker total.  The script never adds
those nested values to the denominator a second time.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import sys


def unix_time(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def event_time(event: dict) -> float | None:
    value = event.get("wall_time_ns")
    if isinstance(value, (int, str)):
        try:
            return int(value) / 1e9
        except ValueError:
            pass
    return unix_time(event.get("wall_time"))


def process_cpu(sample: dict) -> tuple[float, float]:
    worker = float(sample.get("cpu_seconds") or 0.0)
    owners = sum(float(item.get("cpu_seconds") or 0.0)
                 for item in sample.get("kb_owners") or [])
    return worker, owners


def delta(first: float | None, last: float | None) -> float | None:
    if first is None or last is None:
        return None
    return max(0.0, last - first)


def inside(start: float, end: float, left: float | None, right: float | None = None) -> bool:
    if left is None:
        return False
    right = left if right is None else right
    return right >= start and left <= end


def analyze(run_root: Path) -> dict:
    arm_files = list((run_root / "arms").glob("*.json"))
    if len(arm_files) != 1:
        raise RuntimeError(f"expected one arm result in {run_root}")
    arm = json.loads(arm_files[0].read_text())
    events_path = Path(arm["artifacts"]["events"])
    arm_root = events_path.parent.parent

    window_start = window_end = None
    memory_samples: list[tuple[float, dict]] = []
    event_counts = Counter()
    paper_model_steps = 0
    paper_tool_steps = 0
    direct_thread_cpu = Counter()
    special_thread_cpu = Counter()
    event_prepare_s = 0.0
    lifecycle_client_cpu = Counter()
    lifecycle_wall = Counter()
    lifecycle_counts = Counter()
    encode_wall_upper_bound_s = 0.0
    encode_ready = 0
    managed_counts = Counter()

    with events_path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            name = str(event.get("event") or "")
            if name == "measurement_window_open":
                window_start = float(event["origin_unix_s"])
                window_end = window_start + float(event["measurement_window_seconds"])
            when = event_time(event)
            in_window = (window_start is not None and window_end is not None
                         and inside(window_start, window_end, when))
            if not in_window:
                continue
            event_counts[name] += 1
            if name == "model_response_ready":
                paper_model_steps += 1
            elif (name == "tool_completed"
                  and event.get("execution_scope") == "agent-tool"):
                paper_tool_steps += 1
            event_prepare_s += float(event.get("event_writer_prepare_ns") or 0) / 1e9
            if isinstance(event.get("thread_cpu_seconds"), (int, float)):
                direct_thread_cpu[name] += float(event["thread_cpu_seconds"])
            for key, value in event.items():
                if (key != "thread_cpu_seconds" and key.endswith("thread_cpu_seconds")
                        and isinstance(value, (int, float))):
                    special_thread_cpu[f"{name}.{key}"] += float(value)
            if name == "memory_sample" and when is not None:
                memory_samples.append((when, event))
            timing = event.get("lifecycle_timing") or {}
            if isinstance(timing, dict) and name in {
                "sandbox_created", "sandbox_paused", "sandbox_restored", "sandbox_destroyed"
            }:
                role = str(event.get("role") or "unknown")
                key = f"{name}:{role}"
                lifecycle_counts[key] += 1
                lifecycle_wall[key] += float(event.get("service_seconds") or 0.0)
                lifecycle_client_cpu[key] += sum(
                    float(span.get("thread_cpu_ns") or 0) / 1e9
                    for span in timing.get("stage_spans") or []
                )
            if name == "snapshot_lineage_encode_ready":
                encode_ready += 1
                encode_wall_upper_bound_s += float(event.get("service_seconds") or 0.0)
            if name.startswith("snapshot_") or name.startswith("managed_snapshot"):
                managed_counts[name] += 1

    if window_start is None or window_end is None:
        raise RuntimeError(f"measurement window is missing from {events_path}")
    memory_samples = [row for row in memory_samples if window_start <= row[0] <= window_end]
    if len(memory_samples) < 2:
        raise RuntimeError("fewer than two memory/CPU samples in measurement window")
    first_sample, last_sample = memory_samples[0][1], memory_samples[-1][1]
    first_cgroup = first_sample.get("cgroup_cpu") or {}
    last_cgroup = last_sample.get("cgroup_cpu") or {}
    sandbox_cpu_s = delta(
        float(first_cgroup.get("usage_usec")) / 1e6,
        float(last_cgroup.get("usage_usec")) / 1e6,
    )
    first_worker, first_kb = process_cpu(first_sample.get("host_knowledge_process") or {})
    last_worker, last_kb = process_cpu(last_sample.get("host_knowledge_process") or {})
    worker_cpu_s = delta(first_worker, last_worker)
    kb_cpu_s = delta(first_kb, last_kb)

    tool_cpu_s = 0.0
    tool_boundary_cpu_upper_s = 0.0
    tool_resource_count = 0
    tool_boundary_resource_count = 0
    tool_resource_quality = Counter()
    execution_ids: set[str] = set()
    for path in arm_root.glob("tool-artifacts/*/cgroup-resource-*.json"):
        try:
            item = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        execution_id = str(item.get("execution_id") or path.name)
        if execution_id in execution_ids:
            continue
        left = item.get("ts_start")
        right = item.get("ts_end")
        left = float(left) if isinstance(left, (int, float)) else None
        right = float(right) if isinstance(right, (int, float)) else None
        if not inside(window_start, window_end, left, right):
            continue
        execution_ids.add(execution_id)
        cpu = item.get("cpu_time_s")
        if isinstance(cpu, (int, float)):
            if left is not None and right is not None and (
                    left >= window_start and right <= window_end):
                tool_cpu_s += float(cpu)
                tool_resource_count += 1
            else:
                # cpu.stat is a per-call total and cannot be split exactly at a
                # measurement-window boundary.  Keep the few crossing calls as
                # an explicit upper-bound term instead of silently prorating.
                tool_boundary_cpu_upper_s += float(cpu)
                tool_boundary_resource_count += 1
        tool_resource_quality[str(item.get("sampling_quality") or "unknown")] += 1

    collector_cpu = Counter()
    collector_wall = Counter()
    progress_http_wall_s = 0.0
    bridge_rows = 0
    for path in arm_root.glob("tool-artifacts/*/tool-bridge.jsonl"):
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                when = unix_time(item.get("timestamp"))
                if not inside(window_start, window_end, when):
                    continue
                bridge_rows += 1
                for stage, timing in (item.get("collector_timings") or {}).items():
                    if isinstance(timing, dict):
                        collector_cpu[stage] += float(timing.get("thread_cpu_seconds") or 0.0)
                        collector_wall[stage] += float(timing.get("seconds") or 0.0)
                progress_http_wall_s += sum(
                    float(timing.get("seconds") or 0.0)
                    for timing in item.get("progress_timings") or []
                    if isinstance(timing, dict)
                )

    simulator_cpu_s = 0.0
    simulator_clusters = []
    for path in sorted((arm_root / "gpu-service" / "clusters").glob(
            "*/output/clawbox-diagnostics.jsonl")):
        samples = []
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                when = item.get("unix_s")
                cpu = item.get("cpu_seconds")
                if (isinstance(when, (int, float)) and isinstance(cpu, (int, float))
                        and window_start <= float(when) <= window_end):
                    samples.append((float(when), float(cpu)))
        value = delta(samples[0][1], samples[-1][1]) if len(samples) >= 2 else None
        if value is not None:
            simulator_cpu_s += value
        simulator_clusters.append({
            "cluster": path.parts[-4],
            "samples": len(samples),
            "cpu_seconds": value,
        })

    control_cpu_s = (worker_cpu_s or 0.0) + (kb_cpu_s or 0.0)
    measured_subtotal = (sandbox_cpu_s or 0.0) + control_cpu_s + simulator_cpu_s
    collector_cpu_s = sum(collector_cpu.values())
    sandbox_residual_upper = max(
        0.0, (sandbox_cpu_s or 0.0) - tool_cpu_s - collector_cpu_s)
    sandbox_residual_lower = max(
        0.0, sandbox_residual_upper - tool_boundary_cpu_upper_s)
    top_values = {
        "sandbox_cgroup": sandbox_cpu_s,
        "control_worker": worker_cpu_s,
        "host_kb_processes": kb_cpu_s,
        "gpu_simulator": simulator_cpu_s,
    }
    top_shares = {
        key: (100.0 * float(value or 0.0) / measured_subtotal
              if measured_subtotal else None)
        for key, value in top_values.items()
    }

    performance = arm.get("performance") or {}
    return {
        "run_id": run_root.name,
        "window": {
            "start_unix_s": window_start,
            "end_unix_s": window_end,
            "seconds": window_end - window_start,
            "cpu_sample_span_seconds": memory_samples[-1][0] - memory_samples[0][0],
            "cpu_samples": len(memory_samples),
        },
        "top_level_measured_cpu_seconds": {
            **top_values,
            "measured_subtotal": measured_subtotal,
            "share_of_measured_subtotal_percent": top_shares,
            "scope": (
                "Additive meters. Sandbox includes guest vCPU, VMM/device work and snapshot work "
                "inside per-VM shims. Control covers the experiment worker and four KB owners. "
                "Simulator covers both serving_sim processes. CubeAPI and unrelated host/kernel "
                "work outside these meters are not in the subtotal."
            ),
        },
        "nested_sandbox_attribution": {
            "tool_command_cpu_seconds": tool_cpu_s,
            "tool_resource_records": tool_resource_count,
            "tool_boundary_cpu_seconds_upper_bound": tool_boundary_cpu_upper_s,
            "tool_boundary_resource_records": tool_boundary_resource_count,
            "tool_resource_quality": dict(tool_resource_quality),
            "guest_collection_cpu_seconds": collector_cpu_s,
            "guest_collection_cpu_by_stage": dict(collector_cpu),
            "guest_collection_wall_by_stage": dict(collector_wall),
            "progress_http_wall_seconds": progress_http_wall_s,
            "bridge_rows": bridge_rows,
            "residual_cpu_seconds_lower_bound": sandbox_residual_lower,
            "residual_cpu_seconds_upper_bound": sandbox_residual_upper,
            "residual_contains": [
                "Runtime VM execution",
                "Tool VM work outside the measured command cgroups",
                "VMM, virtio and guest-kernel overhead",
                "checkpoint, restore, encoding and demand paging inside VM shims",
            ],
            "warning": (
                "Nested values are already included in sandbox_cgroup and are not additive. "
                "Tool calls crossing a window edge are reported as an interval because their "
                "per-call cpu.stat total cannot be split exactly."
            ),
        },
        "nested_control_attribution": {
            "callback_thread_cpu_by_event": dict(direct_thread_cpu),
            "special_thread_cpu_by_event": dict(special_thread_cpu),
            "lifecycle_client_thread_cpu_by_event_role": dict(lifecycle_client_cpu),
            "event_writer_prepare_wall_seconds_upper_bound": event_prepare_s,
            "warning": (
                "These are measured calling-thread components inside control_worker, except event "
                "writer preparation which is wall time and only an upper bound."
            ),
        },
        "snapshot_annotations": {
            "lifecycle_count_by_event_role": dict(lifecycle_counts),
            "lifecycle_service_wall_seconds_by_event_role": dict(lifecycle_wall),
            "background_encode_ready_count": encode_ready,
            "background_encode_service_wall_seconds": encode_wall_upper_bound_s,
            "background_encode_cpu_bound": (
                "Service wall time is an upper bound for the configured single encoder worker, "
                "not measured CPU time. It is included in control_worker CPU."
            ),
            "snapshot_event_counts": dict(managed_counts),
        },
        "simulator_clusters": simulator_clusters,
        "work": {
            "tool_steps": paper_tool_steps,
            "model_steps": paper_model_steps,
            "workload_window_seconds": performance.get("workload_window_seconds"),
            "arm_recorded_tool_steps": performance.get("tool_steps"),
            "arm_recorded_model_steps": performance.get("model_steps"),
            "definition": (
                "model_response_ready and agent-tool tool_completed events inside the fixed "
                "measurement window; backend-maintenance tools are excluded"
            ),
        },
        "event_counts": dict(event_counts),
    }


def compare(rows: list[dict]) -> dict:
    output = {}
    for row in rows:
        top = row["top_level_measured_cpu_seconds"]
        nested = row["nested_sandbox_attribution"]
        work = row["work"]
        tools = float(work.get("tool_steps") or 0.0)
        models = float(work.get("model_steps") or 0.0)
        output[row["run_id"]] = {
            "measured_cpu_seconds": top,
            "tool_command_cpu_seconds": nested["tool_command_cpu_seconds"],
            "guest_collection_cpu_seconds": nested["guest_collection_cpu_seconds"],
            "control_cpu_seconds_per_tool_step": (
                (float(top["control_worker"] or 0.0) + float(top["host_kb_processes"] or 0.0)) / tools
                if tools else None
            ),
            "sandbox_cpu_seconds_per_tool_step": (
                float(top["sandbox_cgroup"] or 0.0) / tools if tools else None
            ),
            "simulator_cpu_seconds_per_model_step": (
                float(top["gpu_simulator"] or 0.0) / models if models else None
            ),
            "tool_steps": tools,
            "model_steps": models,
        }
    return {
        "runs": output,
        "interpretation": (
            "Per-step normalizations compare control cost without treating higher T+ work as pure "
            "overhead. One run per point; no run-level confidence interval."
        ),
    }


def main() -> int:
    if len(sys.argv) < 3:
        raise SystemExit("usage: analyze_cpu_attribution.py OUTPUT.json RUN_ROOT [RUN_ROOT ...]")
    output = Path(sys.argv[1])
    rows = [analyze(Path(value)) for value in sys.argv[2:]]
    document = {
        "schema_version": 1,
        "runs": rows,
        "comparison": compare(rows),
        "paper_rule": (
            "Report additive top-level shares against measured_subtotal. Report Tool, monitoring, "
            "lifecycle and encoding values as nested source annotations, never as extra shares."
        ),
    }
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    temporary.replace(output)
    print(json.dumps({"output": str(output), "runs": len(rows)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
