#!/usr/bin/env python3
"""Paper-facing analysis for the 2026-12-07 snapshot/scalability follow-up."""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
import importlib.util
import json
import math
from pathlib import Path
import sys


BASE = Path("/data/clawbox-cpu-gpu-joint-20261206")
RESULTS = BASE / "results"
CAMPAIGN = BASE / "formal-campaign-paper-followup-20261207" / "state.json"
ANALYZER = BASE / "analyze-formal-matrix-20261207.py"
OUTPUT = BASE / "analysis" / "paper-followup-20261207"

RUNS = (
    ("T+", "cpu-gpu-joint-progress-v2-tplus-20261207-01"),
    ("no-snapshot", "cpu-gpu-snapshot-no-snapshot-20261207-01"),
    ("no-prewarm", "cpu-gpu-snapshot-no-prewarm-20261207-01"),
    ("no-hot", "cpu-gpu-snapshot-no-hot-20261207-01"),
    ("runtime-always", "cpu-gpu-snapshot-runtime-always-20261207-01"),
    ("active640", "cpu-gpu-scalability-active640-20261207-01"),
    ("active320", "cpu-gpu-scalability-active320-20261207-01"),
)


def load_analyzer():
    spec = importlib.util.spec_from_file_location("formal_matrix", ANALYZER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {ANALYZER}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def finite(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def percent(new, old):
    new, old = finite(new), finite(old)
    return (new / old - 1.0) * 100.0 if new is not None and old else None


def extra_metrics(module, run_root: Path) -> dict:
    summary = json.loads((run_root / "summary.json").read_text())
    arm = json.loads((run_root / summary["arms"][0]["result"]).read_text())
    events = Path(arm["artifacts"]["events"])
    window = module.find_window(events)
    origin, cutoff = window["origin"], window["cutoff"]
    memory = defaultdict(list)
    event_counts = Counter()
    lifecycle_counts = Counter()
    lifecycle_service = defaultdict(list)
    snapshot_tiers = Counter()
    policy_failures = Counter()
    prefetch = Counter()
    for event in module.jsonl(events):
        when = module.monotonic_seconds(event)
        if when is None or when < origin or when > cutoff:
            continue
        name = str(event.get("event") or "unknown")
        event_counts[name] += 1
        if name == "memory_sample":
            for key in (
                "local_used_bytes", "shared_live_used_bytes", "combined_live_used_bytes",
                "warm_allocated_bytes", "warm_committed_bytes", "host_used_bytes",
                "host_available_bytes",
            ):
                value = finite(event.get(key))
                if value is not None:
                    memory[key].append(value)
        if name in {"sandbox_paused", "sandbox_restored", "sandbox_created", "sandbox_destroyed"}:
            key = f"{name}:{event.get('role') or 'unknown'}"
            lifecycle_counts[key] += 1
            value = finite(event.get("service_seconds"))
            if value is not None:
                lifecycle_service[key].append(value)
            tier = event.get("snapshot_tier")
            if tier:
                snapshot_tiers[str(tier)] += 1
        if "prefetch" in name:
            prefetch[name] += 1
        if "failed" in name and ("policy" in name or "snapshot" in name or "prewarm" in name):
            policy_failures[name] += 1

    memory_summary = {}
    for key, values in sorted(memory.items()):
        memory_summary[key] = {
            "mean_gib": sum(values) / len(values) / 2**30 if values else None,
            "peak_gib": max(values) / 2**30 if values else None,
            "samples": len(values),
        }
    return {
        "memory": memory_summary,
        "lifecycle_counts": dict(sorted(lifecycle_counts.items())),
        "lifecycle_service_seconds": {
            key: module.distribution(values)
            for key, values in sorted(lifecycle_service.items())
        },
        "snapshot_tiers": dict(sorted(snapshot_tiers.items())),
        "prefetch_event_counts": dict(sorted(prefetch.items())),
        "policy_failure_counts": dict(sorted(policy_failures.items())),
        "selected_event_counts": {
            key: value for key, value in sorted(event_counts.items())
            if (key.startswith("snapshot_") or key.startswith("managed_snapshot")
                or key.startswith("prewarm") or key.startswith("policy_event"))
        },
    }


def main() -> int:
    module = load_analyzer()
    campaign = json.loads(CAMPAIGN.read_text())
    if campaign.get("status") != "succeeded":
        raise RuntimeError(f"campaign is not succeeded: {campaign.get('status')}")
    rows = []
    for label, run_id in RUNS:
        point = module.analyze_point(label, RESULTS / run_id)
        point["snapshot_resource"] = extra_metrics(module, RESULTS / run_id)
        rows.append(point)
    reference = rows[0]
    for point in rows:
        point["relative_to_tplus_percent"] = {
            "turns_per_second": percent(
                point["throughput"]["turns_per_second"],
                reference["throughput"]["turns_per_second"],
            ),
            "agent_tools_per_second": percent(
                point["throughput"]["agent_tools_per_second"],
                reference["throughput"]["agent_tools_per_second"],
            ),
            "model_p95_seconds": percent(
                point["latency_seconds"]["model_response"]["p95"],
                reference["latency_seconds"]["model_response"]["p95"],
            ),
            "tool_p95_seconds": percent(
                point["latency_seconds"]["agent_tool_execution"]["p95"],
                reference["latency_seconds"]["agent_tool_execution"]["p95"],
            ),
        }
    result = {
        "schema_version": 1,
        "campaign": str(CAMPAIGN),
        "campaign_status": campaign["status"],
        "single_run_per_point": True,
        "reference": "T+",
        "points": rows,
    }
    OUTPUT.mkdir(parents=True, exist_ok=True)
    json_out = OUTPUT / "analysis.json"
    json_out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    columns = [
        "label", "turns_per_second", "agent_tools_per_second", "model_p95_seconds",
        "tool_p95_seconds", "cpu_average_cores", "local_peak_gib", "warm_peak_gib",
        "turns_vs_tplus_percent", "tools_vs_tplus_percent", "model_p95_vs_tplus_percent",
        "tool_p95_vs_tplus_percent", "prewarm_started", "prewarm_ready_before_response",
        "oom_kill_events",
    ]
    with (OUTPUT / "main-table.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for point in rows:
            memory = point["snapshot_resource"]["memory"]
            relative = point["relative_to_tplus_percent"]
            writer.writerow({
                "label": point["label"],
                "turns_per_second": point["throughput"]["turns_per_second"],
                "agent_tools_per_second": point["throughput"]["agent_tools_per_second"],
                "model_p95_seconds": point["latency_seconds"]["model_response"]["p95"],
                "tool_p95_seconds": point["latency_seconds"]["agent_tool_execution"]["p95"],
                "cpu_average_cores": point["resource"]["experiment_cpu_average_cores"],
                "local_peak_gib": (memory.get("local_used_bytes") or {}).get("peak_gib"),
                "warm_peak_gib": (memory.get("warm_allocated_bytes") or {}).get("peak_gib"),
                "turns_vs_tplus_percent": relative["turns_per_second"],
                "tools_vs_tplus_percent": relative["agent_tools_per_second"],
                "model_p95_vs_tplus_percent": relative["model_p95_seconds"],
                "tool_p95_vs_tplus_percent": relative["tool_p95_seconds"],
                "prewarm_started": point["prewarm"]["started"],
                "prewarm_ready_before_response": point["prewarm"]["ready_before_response"],
                "oom_kill_events": point["resource"]["experiment_cgroup_oom_kill_events"],
            })
    print(json.dumps({"output": str(json_out), "points": len(rows)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
