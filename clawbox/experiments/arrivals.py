"""Assign workload cases and compute offered arrivals independently of admission."""
from __future__ import annotations

import hashlib
import json
import random
import statistics
from pathlib import Path
from typing import Any

from clawbox.replay.trace import load_trace

from .serving_sim_inputs import serving_sim_case_binding
from .spec import ExperimentArm
from .spec_types import ArrivalSchedule, SessionAssignment


def session_case_for(arm: ExperimentArm, session_index: int) -> Any:
    cases = arm.session_cases or (arm.case,)
    if arm.session_assignment is SessionAssignment.GROUPED:
        return cases[session_index // arm.rollouts_per_case]
    if arm.session_assignment is SessionAssignment.UNIQUE:
        if session_index >= len(cases):
            raise IndexError("unique session assignment exhausted workload cases")
        return cases[session_index]
    return cases[session_index % len(cases)]


def session_worker_count(arm: ExperimentArm) -> int:
    """Bound live sessions without reducing offered or covered sessions."""
    limit = min(arm.concurrency, arm.execution.max_active_sessions or arm.concurrency)
    if arm.execution.session_cpu_slots:
        limit = min(limit, len(arm.execution.session_cpu_slots))
    return limit


def session_offer_offsets(arm: ExperimentArm) -> tuple[float, ...]:
    """Return deterministic offered-arrival offsets shared by compared policies."""
    count = arm.concurrency
    if arm.execution.session_arrival_offsets_seconds is not None:
        offsets = arm.execution.session_arrival_offsets_seconds
        if len(offsets) != count:
            raise ValueError('session_arrival_offsets_seconds must match arm concurrency')
        return tuple(offsets)
    schedule = arm.execution.arrival_schedule
    group_size = arm.rollouts_per_case if arm.session_assignment is SessionAssignment.GROUPED else 1
    group_count = count // group_size
    if schedule is ArrivalSchedule.BURST:
        return (0.0,) * count
    if schedule is ArrivalSchedule.FIXED_STAGGER:
        return tuple((index // group_size) * arm.execution.stagger_interval_seconds
                     for index in range(count))
    if schedule is ArrivalSchedule.NORMAL:
        seed_material = json.dumps({'random_seed': arm.execution.random_seed,
            'repetition': arm.repetition, 'group_case_ids': [session_case_for(arm, i*group_size).case_id
                                                          for i in range(group_count)]},
            sort_keys=True, separators=(',', ':'))
        generator = random.Random(int(hashlib.sha256(seed_material.encode()).hexdigest()[:16], 16))
        draws = sorted(generator.gauss(0., arm.execution.normal_arrival_std_seconds)
                       for _ in range(group_count))
        return tuple(value-draws[0] for value in draws for _ in range(group_size))
    if group_count == 1:
        return (0.0,) * count
    selected = [session_case_for(arm, index) for index in range(count)]
    expected_window = arm.execution.poisson_arrival_window_seconds
    if expected_window is None:
        time_scale = float(arm.inference.configuration.get("time_scale", 1.0))
        durations = []
        for case in selected:
            recorded = case.metadata.get("recorded_duration_seconds")
            if arm.inference.backend.value == 'serving_sim':
                recorded = serving_sim_case_binding(arm.inference.configuration, case.case_id)['recorded_duration_seconds']
            if recorded is None:
                actions = load_trace(Path(
                    case.replay_trace_reference or case.source_reference
                ))
                recorded = (
                    max(action.start_s + action.duration_s for action in actions)
                    - min(action.start_s for action in actions)
                )
            durations.append(max(1.0, float(recorded) * time_scale))
        expected_window = statistics.median(durations) * arm.execution.poisson_arrival_window_fraction
    mean_interval = expected_window / (group_count - 1)
    seed_material = json.dumps({
        "random_seed": arm.execution.random_seed,
        "repetition": arm.repetition,
        "concurrency": arm.concurrency,
        "case_ids": [case.case_id for case in selected],
    }, sort_keys=True, separators=(",", ":"))
    seed = int(hashlib.sha256(seed_material.encode()).hexdigest()[:16], 16)
    generator = random.Random(seed)
    offsets = [0.0]
    for _ in range(1, group_count):
        offsets.append(offsets[-1] + generator.expovariate(1.0 / mean_interval))
    return tuple(value for value in offsets for _ in range(group_size))
