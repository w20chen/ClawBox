#!/usr/bin/env python3
"""Freeze the nine single-run CPU/GPU collaboration arms from one baseline."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import random

import yaml


ARMS = {
    "B0": dict(scheduler="native", collaboration="off", cpu_gpu=False),
    "B1": dict(scheduler="native", collaboration="off", cpu_gpu=True),
    "C0": dict(scheduler="continuum", collaboration="off", cpu_gpu=True),
    "C+": dict(scheduler="continuum", collaboration="joint", cpu_gpu=True),
    "T0": dict(scheduler="thunderagent", collaboration="off", cpu_gpu=True),
    "T+": dict(scheduler="thunderagent", collaboration="joint-kv", cpu_gpu=True),
    "J-P": dict(scheduler="native", collaboration="prediction-priority", cpu_gpu=True),
    "J-E": dict(scheduler="native", collaboration="events-priority", cpu_gpu=True),
    "J-PE": dict(scheduler="native", collaboration="joint-priority", cpu_gpu=True),
}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("workload", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--seed", type=int, default=20261206)
    parser.add_argument("--forecast-horizon-seconds", type=float, default=60.)
    parser.add_argument("--event-grace-seconds", type=float, default=8.)
    parser.add_argument("--late-grace-seconds", type=float, default=5.)
    parser.add_argument("--finishing-lead-seconds", type=float, default=5.)
    parser.add_argument("--measurement-window-seconds", type=float, default=900.)
    parser.add_argument("--tool-runtime-overlay")
    parser.add_argument("--tool-runtime-overlay-sha256")
    args = parser.parse_args()
    if bool(args.tool_runtime_overlay) != bool(args.tool_runtime_overlay_sha256):
        parser.error(
            "--tool-runtime-overlay and --tool-runtime-overlay-sha256 are required together"
        )
    if args.out.exists():
        raise FileExistsError(f"refusing to replace matrix directory: {args.out}")
    args.out.mkdir(parents=True)
    original = yaml.safe_load(args.baseline.read_text(encoding="utf-8"))
    workload = yaml.safe_load(args.workload.read_text(encoding="utf-8"))
    workload["name"] = f"{workload['name']}-window{int(args.measurement_window_seconds)}"
    workload["submission"]["measurement_window_seconds"] = args.measurement_window_seconds
    frozen_workload = args.out / "workload.yaml"
    frozen_workload.write_text(
        yaml.safe_dump(workload, sort_keys=False, width=1000), encoding="utf-8"
    )
    rows = []
    for label, arm in ARMS.items():
        # YAML round-trip via bytes prevents any arm from sharing nested state.
        value = yaml.safe_load(yaml.safe_dump(original, sort_keys=False))
        value["name"] = f"full1280-cpu-gpu-{label.lower().replace('+', 'plus')}-20261206"
        launch = value["inference"]["configuration"]["serving_sim_launch"]
        launch.update(
            scheduling_policy=arm["scheduler"],
            collaboration_policy=arm["collaboration"],
            collaboration_forecast_horizon_seconds=args.forecast_horizon_seconds,
            collaboration_event_grace_seconds=args.event_grace_seconds,
            collaboration_late_grace_seconds=args.late_grace_seconds,
        )
        signals = value["execution"]["clawtune_signals"]
        signals.update(
            gpu_scheduler_bridge=arm["collaboration"] != "off",
            finishing_lead_seconds=args.finishing_lead_seconds,
            progress_min_interval_seconds=1.0,
            progress_min_delta_seconds=0.5,
        )
        if args.tool_runtime_overlay:
            value["execution"]["tool_runtime_overlay"] = {
                "path": args.tool_runtime_overlay,
                "sha256": args.tool_runtime_overlay_sha256,
                "max_mib": 64,
                "install_timeout_seconds": 30.0,
            }
        if not arm["cpu_gpu"]:
            # Preserve snapshot capacity, but remove GPU-derived reclaim/prewarm.
            idle = value["mechanisms"]["idle_reclaim"]
            idle.update(policy="wait", cost_aware=False, runtime_checkpoint="always")
            restore = value["mechanisms"]["restore"]
            restore.update(prewarm="off", timing=None)
        filename = label.lower().replace("+", "plus").replace("-", "_") + ".yaml"
        path = args.out / filename
        path.write_text(yaml.safe_dump(value, sort_keys=False, width=1000), encoding="utf-8")
        rows.append(dict(label=label, file=filename, **arm, sha256=digest(path)))

    rng = random.Random(args.seed)
    groups = [["B0", "B1"], ["C0", "C+"], ["T0", "T+"], ["J-P", "J-E", "J-PE"]]
    for group in groups:
        rng.shuffle(group)
    rng.shuffle(groups)
    order = [label for group in groups for label in group]
    manifest = dict(
        schema_version=1,
        design="nine single formal points; paired groups adjacent; group and within-group order frozen",
        seed=args.seed,
        baseline=str(args.baseline.resolve()),
        baseline_sha256=digest(args.baseline),
        source_workload=str(args.workload.resolve()),
        source_workload_sha256=digest(args.workload),
        workload=str(frozen_workload.resolve()),
        workload_sha256=digest(frozen_workload),
        measurement_window_seconds=args.measurement_window_seconds,
        repeats_per_point=1,
        order=order,
        arms=rows,
        collaboration_timing_seconds=dict(
            forecast_horizon=args.forecast_horizon_seconds,
            event_grace=args.event_grace_seconds,
            late_grace=args.late_grace_seconds,
            finishing_lead=args.finishing_lead_seconds,
        ),
        tool_runtime_overlay=(
            dict(path=args.tool_runtime_overlay,
                 sha256=args.tool_runtime_overlay_sha256)
            if args.tool_runtime_overlay else None
        ),
    )
    (args.out / "matrix.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
