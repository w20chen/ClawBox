#!/usr/bin/env python3
"""Select collaboration timing from a prior run without replaying formal results."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
from statistics import median


PARAMETERS = (
    dict(name="short", forecast_horizon_s=30.0, event_grace_s=10.0, late_grace_s=5.0),
    dict(name="balanced", forecast_horizon_s=120.0, event_grace_s=30.0, late_grace_s=15.0),
    dict(name="long", forecast_horizon_s=300.0, event_grace_s=60.0, late_grace_s=30.0),
)


@dataclass(frozen=True)
class Transition:
    session_id: str
    turn_id: int
    actual_at: float
    forecast_at: float | None
    remaining_s: float | None
    valid_for_s: float | None
    finished_at: float | None


def _time(event: dict) -> float:
    return int(event["wall_time_ns"]) / 1_000_000_000


def _split(session_id: str) -> str:
    bucket = int(hashlib.sha256(session_id.encode()).hexdigest()[:8], 16) % 10
    return "calibration" if bucket < 7 else "holdout"


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    position = q * (len(values) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return values[lower]
    return values[lower] * (upper - position) + values[upper] * (position - lower)


def load(path: Path) -> tuple[list[Transition], dict]:
    signals: dict[str, list[dict]] = defaultdict(list)
    counts: Counter[str] = Counter()
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for raw in stream:
            sha.update(raw)
            if b'"event":"gpu_scheduler_signal"' not in raw:
                continue
            event = json.loads(raw)
            counts[event["signal"]] += 1
            signals[event["session_id"]].append(event)

    transitions: list[Transition] = []
    for session_id, events in signals.items():
        by_turn: dict[int, list[dict]] = defaultdict(list)
        starts: list[dict] = []
        for event in events:
            turn_id = event.get("turn_id")
            if isinstance(turn_id, int):
                by_turn[turn_id].append(event)
            if event["signal"] == "turn.started":
                starts.append(event)
        for start in starts:
            target_turn = start["turn_id"]
            if target_turn <= 1:
                continue
            prior = by_turn.get(target_turn - 1, ())
            actual_at = _time(start)
            forecasts = [event for event in prior
                         if event["signal"] == "handoff.forecast" and _time(event) <= actual_at]
            # The new producer refreshes each admission-time forecast when the
            # corresponding Tool actually starts.  Reconstruct that signal from
            # the older run's causal tool.started events.
            by_tool = {event.get("tool_call_id"): event for event in forecasts}
            refreshed = []
            for event in prior:
                original = by_tool.get(event.get("tool_call_id"))
                if event["signal"] != "tool.started" or original is None:
                    continue
                refreshed.append({
                    **original,
                    "wall_time_ns": event["wall_time_ns"],
                    "signal": "tool.progress",
                })
            forecasts.extend(refreshed)
            finishes = [event for event in prior
                        if event["signal"] == "tool.finished" and _time(event) <= actual_at]
            forecast = max(forecasts, key=_time) if forecasts else None
            finished = max(finishes, key=_time) if finishes else None
            transitions.append(Transition(
                session_id=session_id,
                turn_id=target_turn,
                actual_at=actual_at,
                forecast_at=_time(forecast) if forecast else None,
                remaining_s=float(forecast["remaining_s"]) if forecast else None,
                valid_for_s=float(forecast["valid_for_s"]) if forecast else None,
                finished_at=_time(finished) if finished else None,
            ))
    source = dict(path=str(path.resolve()), sha256=sha.hexdigest(),
                  scheduler_signal_counts=dict(counts), sessions=len(signals),
                  transitions=len(transitions))
    return transitions, source


def evaluate(rows: list[Transition], params: dict) -> dict:
    total = len(rows)
    prediction_available = prediction_eligible = prediction_timely = 0
    event_available = event_timely = joint_timely = 0
    prediction_only = event_only = both = neither = pipeline_timely = 0
    errors: list[float] = []
    event_ages: list[float] = []
    unused_ttl: list[float] = []
    for row in rows:
        predicted = False
        if row.forecast_at is not None:
            prediction_available += 1
            prediction_target = row.finished_at or row.actual_at
            age = prediction_target - row.forecast_at
            error = age - (row.remaining_s or 0.0)
            errors.append(error)
            if (row.remaining_s or 0.0) <= params["forecast_horizon_s"]:
                prediction_eligible += 1
                deadline = min(
                    row.forecast_at + (row.remaining_s or 0.0) + params["late_grace_s"],
                    row.forecast_at + (row.valid_for_s or 0.0) + params["late_grace_s"],
                )
                predicted = prediction_target <= deadline
                unused_ttl.append(max(0.0, deadline - prediction_target))
        event = False
        if row.finished_at is not None:
            event_available += 1
            event_age = row.actual_at - row.finished_at
            event_ages.append(event_age)
            event = event_age <= params["event_grace_s"]
        prediction_timely += int(predicted)
        event_timely += int(event)
        joint_timely += int(predicted or event)
        pipeline_timely += int(predicted and event)
        both += int(predicted and event)
        prediction_only += int(predicted and not event)
        event_only += int(event and not predicted)
        neither += int(not predicted and not event)

    def rate(value: int) -> float | None:
        return value / total if total else None

    return dict(
        transitions=total,
        prediction_available=prediction_available,
        prediction_eligible=prediction_eligible,
        prediction_timely=prediction_timely,
        prediction_timely_rate=rate(prediction_timely),
        event_available=event_available,
        event_timely=event_timely,
        event_timely_rate=rate(event_timely),
        joint_timely=joint_timely,
        joint_timely_rate=rate(joint_timely),
        pipeline_timely=pipeline_timely,
        pipeline_timely_rate=rate(pipeline_timely),
        prediction_only=prediction_only,
        event_only=event_only,
        both=both,
        neither=neither,
        prediction_error_s_p50=median(errors) if errors else None,
        prediction_error_s_p90=_quantile(errors, .9),
        event_to_next_turn_s_p50=median(event_ages) if event_ages else None,
        event_to_next_turn_s_p90=_quantile(event_ages, .9),
        unused_valid_ttl_s_p50=median(unused_ttl) if unused_ttl else None,
        unused_valid_ttl_s_p90=_quantile(unused_ttl, .9),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("events", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    transitions, source = load(args.events)
    split_rows = {name: [row for row in transitions if _split(row.session_id) == name]
                  for name in ("calibration", "holdout")}
    candidates = []
    for params in PARAMETERS:
        results = {name: evaluate(rows, params) for name, rows in split_rows.items()}
        candidates.append(dict(parameters=params, results=results))

    # Prediction preserves a Continuum/KV pin while the Tool runs; the completion
    # event then bridges CPU result delivery to the next model request.  Select
    # only settings where that two-stage chain is observed on both splits.
    eligible = [candidate for candidate in candidates
                if all(candidate["results"][name]["pipeline_timely"] > 0
                       for name in split_rows)]
    if not eligible:
        raise RuntimeError("no parameter set covers the prediction/event pipeline on both splits")
    selected = max(
        eligible,
        key=lambda candidate: (
            min(candidate["results"][name]["pipeline_timely_rate"] for name in split_rows),
            -sum(candidate["results"][name]["unused_valid_ttl_s_p50"] or 0.0
                 for name in split_rows),
        ),
    )
    output = dict(
        schema_version=1,
        purpose="pre-formal timing selection; coverage proxy only, not a throughput result",
        split="sha256(session_id) modulo 10; 0-6 calibration, 7-9 holdout",
        source=source,
        candidates=candidates,
        selected=selected,
        limits=[
            "Timely signal coverage does not predict the magnitude of throughput benefit.",
            "The historical native run does not expose a counterfactual GPU worker choice.",
            "Formal results remain single runs and do not estimate run-to-run variance.",
        ],
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
