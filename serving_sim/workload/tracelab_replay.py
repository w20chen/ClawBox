"""One TraceLab closed-loop manifest and token identity for real serving and simulation.

Uses the rendered v2 source, all pieces in a seeded permutation, concurrency-limited by the original
clients. Gaps retain their declared human/tool meaning. Salted pieces use a 16-token ordinary-vocabulary
marker on both sides; no synthetic >vocab simulator token is sent to a real model.
"""

from __future__ import annotations

import json
from pathlib import Path
import zlib

import numpy as np

from serving_sim.workload.workload import Workload
from serving_sim.workload.workload import TaskSpec
from serving_sim.workload.workload import Step
from serving_sim.workload.tracelab_trace import history_tokens
from serving_sim.workload.tracelab_trace import kept_pieces
from serving_sim.workload.tracelab_trace import reasoning_tokens


class TraceLabWorkload(Workload):
    def tokens_for(
        self, task: TaskSpec, step: int, salt: int | None = None
    ) -> np.ndarray:
        item = task.steps[step]
        ids = self.tokens[item.tok_off : item.tok_off + item.prompt_tokens]
        if salt is None and task.copy:
            salt = zlib.crc32(task.task.encode())
        if salt is not None:
            # Fixed-width base digits are injective over the 32-bit salt; ordinary token ids only.
            marker = np.full(task.marker_tokens, 1, dtype=np.uint32)
            marker[0] = 0 if len(ids) <= 3 or ids[3] != 0 else 1
            marker[1:5] = [2 + ((salt >> shift) & 255) for shift in (0, 8, 16, 24)]
            ids = np.concatenate((ids[:3], marker, ids[3:]))
        return ids

def load(source: Path, seed: int, *, exclude_pieces: set[str] | None = None,
         exclude_timingless_sessions: bool = True) -> TraceLabWorkload:
    with np.load(source) as z:
        data = {k: z[k] for k in z.files if k != "meta"}
        meta = json.loads(str(z["meta"]))

    path = source.parent / meta["token_file"]
    ids = np.load(path, mmap_mode="r")
    if ids.ndim != 1 or ids.dtype != np.uint32:
        raise ValueError("TraceLab source must be the rendered one-dimensional uint32 token mmap")
    keep, excluded = kept_pieces(data, exclude_timingless_sessions)
    order = np.asarray(keep)[np.random.default_rng(seed).permutation(len(keep))]
    history = history_tokens(data)
    tasks = []
    for i, j in enumerate(order):
        a, b = data["piece_off"][j : j + 2]
        name = str(data["piece_name"][j])
        salted = not name.endswith("__piece-0")
        steps = [
            Step(
                int(data["tok_off"][k]),
                int(data["input"][k]),
                int(data["output"][k]),
                float(data["gap"][k]) if k + 1 < b else 0.0,
                str(data["func"][k]),
                reasoning_tokens(data["reasoning"][k]),
                float(data["duration"][k]),
                str(data["gap_kind"][k]),
                int(history[k]),
            )
            for k in range(a, b)
        ]
        tasks.append(
            TaskSpec(i, name, int(meta["marker_tokens"]), steps, 0.0, copy=int(salted))
        )
    if exclude_pieces:
        from dataclasses import replace
        names={t.task for t in tasks}
        if exclude_pieces-names:
            raise ValueError('excluded pieces are absent from the source workload')
        tasks=[replace(t,manifest_index=i) for i,t in enumerate(t for t in tasks if t.task not in exclude_pieces)]
    if any(
        s.prompt_tokens + (t.marker_tokens if t.copy else 0) + s.output_tokens > 262144
        for t in tasks
        for s in t.steps
    ):
        raise ValueError("salted TraceLab context exceeds the fixed model limit")
    workload = TraceLabWorkload(ids, tasks)
    workload.timingless_excluded = excluded
    workload.identity = dict(
        source=str(source), model=meta["model"],
        marker_rule="ordinary16-after3-distinct-anchor-crc32-v1",
    )
    return workload


def _source(source: Path) -> tuple[dict, dict]:
    """The rendered arrays and their token mmap."""
    with np.load(source) as z:
        data = {k: z[k] for k in z.files if k != "meta"}
        meta = json.loads(str(z["meta"]))
    data["ids"] = np.load(source.parent / meta["token_file"], mmap_mode="r")
    return data, meta


def open_loop(source: Path, rate: float, seed: int, duration: float,
              exclude_timingless_sessions: bool = True) -> TraceLabWorkload:
    """Sessions arriving as a Poisson stream of `rate` pieces per second for `duration` seconds (arrivals and
    replacement markers from tracelab_trace.generate), each replayed with its own tool gaps."""
    from serving_sim.workload.tracelab_trace import generate
    data, meta = _source(source)
    _, generated = generate(data, rate, duration_s=duration, seed=seed, window=(0.0, duration), stop_s=duration,
                            model=meta["model"], exclude_timingless_sessions=exclude_timingless_sessions)
    tasks = [TaskSpec(i, t["task"], int(t["marker_tokens"]), [Step(**s) for s in t["steps"]],
                      float(t["arrival_s"]["poisson"]), copy=int(t["copy"])) for i, t in enumerate(generated["tasks"])]
    workload = _checked(TraceLabWorkload(data["ids"], tasks), meta)
    workload.timingless_excluded = generated["timingless_excluded"]
    return workload


def closed_pool(source: Path, seed: int, slots: int, exclude_timingless_sessions: bool = True) -> TraceLabWorkload:
    """Every piece once in a seeded order for a closed loop of `slots` sessions; the first `slots` start at a
    call-count-weighted call of a call-count-weighted piece (start offsets), so the loop starts mid-session."""
    data, meta = _source(source)
    keep, excluded = kept_pieces(data, exclude_timingless_sessions)
    order = np.asarray(keep)[np.random.default_rng(seed).permutation(len(keep))]
    history = history_tokens(data)
    tasks = []
    for i, j in enumerate(order):
        a, b = data["piece_off"][j:j + 2]
        name = str(data["piece_name"][j])
        steps = [Step(int(data["tok_off"][k]), int(data["input"][k]), int(data["output"][k]),
                      float(data["gap"][k]) if k + 1 < b else 0.0, str(data["func"][k]),
                      reasoning_tokens(data["reasoning"][k]), float(data["duration"][k]), str(data["gap_kind"][k]),
                      int(history[k]))
                 for k in range(a, b)]
        tasks.append(TaskSpec(i, name, int(meta["marker_tokens"]), steps, 0.0, copy=int(not name.endswith("__piece-0"))))
    workload = _checked(TraceLabWorkload(data["ids"], start_offsets(tasks, slots, seed)), meta)
    workload.timingless_excluded = excluded
    return workload


def _checked(wl: TraceLabWorkload, meta: dict) -> TraceLabWorkload:
    if not wl.tasks:
        raise ValueError("arrival stream has no sessions")
    if any(s.prompt_tokens + (t.marker_tokens if t.copy else 0) + s.output_tokens > meta["max_context"]
           for t in wl.tasks for s in t.steps):
        raise ValueError("served marker makes a call exceed the declared context")
    return wl


def start_offsets(tasks: list[TaskSpec], slots: int, seed: int) -> list[TaskSpec]:
    """Move `slots` pieces, drawn with probability proportional to their call counts without replacement, to the
    initial slots, each starting at a uniformly drawn call; the rest keep their order behind them. No KV is
    preloaded."""
    from dataclasses import replace
    if slots == 0:
        return tasks
    counts = np.asarray([len(t.steps) for t in tasks], dtype=np.int64)
    if not 0 < slots <= len(tasks) or np.any(counts <= 0):
        raise ValueError("start-offset slots outside source pool")
    rng = np.random.default_rng(seed)
    pieces = rng.choice(len(counts), size=slots, p=counts / counts.sum(), replace=False)
    draw = [(int(j), int(rng.integers(counts[j]))) for j in pieces]
    # A start call is cold like every mid-session start: a hole call there gets no history either.
    initial = [replace(tasks[j], manifest_index=i, start_call=k, arrival_s=tasks[i].arrival_s,
                       steps=tasks[j].steps if not tasks[j].steps[k].history_tokens else
                       [replace(st, history_tokens=0) if n == k else st for n, st in enumerate(tasks[j].steps)])
               for i, (j, k) in enumerate(draw)]
    selected = {j for j, _ in draw}
    rest = [replace(t, manifest_index=slots + i) for i, t in enumerate(t for j, t in enumerate(tasks) if j not in selected)]
    return initial + rest
