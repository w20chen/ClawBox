"""Prepared token-id sessions, trace call lengths/gaps and exact shared-prefix keys.

Workload.from_sessions supports deterministic unit/plumbing fixtures. Workload.load reads
prepared token arrays or a TraceLab arrival specification; prompt identity is token-level.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import numpy as np

from serving_sim.workload import generators

BLOCK = 16                      # vLLM block size, tokens
CHUNK = 256                     # LMCache chunk size, tokens
KV_BYTES_PER_TOKEN = 262_144    # Qwen3-32B, bf16 KV: 64 layers x 8 KV heads x 128 x 2 (K, V) x 2 bytes
GIB = 1024 ** 3

# ---------------------------------------------------------------------------------------------- hashing
_rng = np.random.default_rng(12345)
_M = (_rng.integers(1, 2 ** 63, size=BLOCK, dtype=np.uint64) * np.uint64(2) + np.uint64(1))
_K1 = np.uint64(0x9E3779B97F4A7C15)


def _mix(x: np.ndarray) -> np.ndarray:
    """splitmix64 finaliser, vectorised (wrapping uint64)."""
    with np.errstate(over="ignore"):
        x = x ^ (x >> np.uint64(30))
        x = x * np.uint64(0xBF58476D1CE4E5B9)
        x = x ^ (x >> np.uint64(27))
        x = x * np.uint64(0x94D049BB133111EB)
        return x ^ (x >> np.uint64(31))


def prefix_keys(tokens: np.ndarray) -> tuple[list[int], int]:
    """Prefix-identity keys of every full 16-token block, and of the whole sequence.

    Key b identifies tokens[:16(b+1)] (vLLM's chained block hash); the second value identifies the whole
    sequence (LMCache's key for a final partial chunk). Collisions are 2^-64-unlikely.
    """
    keys, _, whole = _prefix_arrays(tokens)
    return keys.tolist(), whole


def _prefix_arrays(tokens: np.ndarray, previous: PromptState | None = None,
                   reuse: int = 0) -> tuple[np.ndarray, np.ndarray, int]:
    """Existing prefix arithmetic, retaining a previously computed full-block prefix."""
    t = np.asarray(tokens, dtype=np.uint64)
    nb = len(t) // BLOCK
    with np.errstate(over="ignore"):
        c = (t[reuse * BLOCK:nb * BLOCK].reshape(nb - reuse, BLOCK) * _M[None, :]).sum(axis=1, dtype=np.uint64)
        v = _mix(c + np.arange(reuse, nb, dtype=np.uint64) * _K1)
        h = np.cumsum(v, dtype=np.uint64)
        if reuse:
            h += previous.cumulative[reuse - 1]
        keys = _mix(h ^ np.uint64(0xA5A5A5A5A5A5A5A5))
        if reuse:
            keys = np.concatenate([previous.keys[:reuse], keys])
            h = np.concatenate([previous.cumulative[:reuse], h])
        tail = t[nb * BLOCK:]
        th = (tail * _M[:len(tail)]).sum(dtype=np.uint64) if len(tail) else np.uint64(0)
        last = h[-1] if nb else np.uint64(0)
        whole = _mix(np.array([last ^ _mix(np.array([th + np.uint64(len(t))]))[0]], dtype=np.uint64))[0]
    return keys, h, int(whole) ^ 0x5EED


@dataclass
class PromptState:
    """Compact per-session prefix work; immutable workload slices provide token equality."""
    step: int = -1
    keys: np.ndarray | None = None
    cumulative: np.ndarray | None = None
    token_block: int = 0
    token_keys: np.ndarray | None = None
    token_headers: np.ndarray | None = None
    token_reused: int = 0
    native_key_scheme: tuple[str, int] | None = None
    native_key_seed: bytes | None = None
    native_token_keys: np.ndarray | None = None
    native_blocks: tuple[bytes, ...] = ()


def block_keys(keys16: list[int], block: int) -> list[int]:
    """Keys of the full `block`-token blocks, from the 16-token keys of `prefix_keys`: block j covers
    tokens[:block(j+1)], which is 16-token key block/16 (j+1) - 1."""
    if block <= 0 or block % BLOCK:
        raise ValueError(f"block size {block} is not a multiple of {BLOCK}")
    f = block // BLOCK
    return keys16[f - 1::f]


@dataclass
class Step:
    tok_off: int
    prompt_tokens: int
    output_tokens: int
    gap_s: float
    func: str
    reasoning_output_tokens: int | None = None
    provider_duration_s: float | None = None
    gap_kind: str | None = None
    history_tokens: int = 0     # prompt tokens computed by rounds absent from the trace (tracelab_trace.history_tokens)


@dataclass
class TaskSpec:
    manifest_index: int         # position in the load shape's workload file: the offer order and replacement stream
    task: str
    marker_tokens: int
    steps: list[Step]
    arrival_s: float
    measured: bool = True
    phase: int = 0              # offered once every session of the previous phase has ended (client.Sim)
    copy: int = 0               # k > 0: the k-th copy of a task (Workload.load `copies`), marked from its first call
    start_call: int = 0         # first admission only; replacement sessions still begin at call zero


class SessionSpec(NamedTuple):
    """One session for `Workload.from_sessions`: its name (unique), its arrival in seconds from the start of its
    phase, and its calls in order as (prompt token ids, output tokens, tool gap after the reply in seconds)."""
    name: str
    arrival_s: float
    calls: list[tuple[np.ndarray, int, float]]


class Workload:
    """Token ids plus the tasks of one load shape, in that shape's manifest order."""

    def __init__(self, tokens: np.ndarray, tasks: list[TaskSpec]):
        if [t.manifest_index for t in tasks] != list(range(len(tasks))):
            raise ValueError("tasks must be in manifest order 0..n-1")
        if any(not 0 <= t.start_call < len(t.steps) for t in tasks):
            raise ValueError("initial call offset outside its piece")
        self.tokens = tokens
        self.tasks = tasks
        self._cache: dict = {}
        self.timingless_excluded: dict | None = None   # TraceLab sessions/pieces dropped (tracelab_trace.kept_pieces)

    @classmethod
    def load(cls, cache: Path, name: str, arrival: str, copies: int = 1) -> "Workload":
        """The prepared workload `name` under load shape `arrival`. With `copies` k > 1 (a cluster k times the
        workload's node), every task is offered k times: copy c of the task at manifest position i takes position
        i * k + c and, of the k * n arrivals spread evenly over the shape's span (it must be an even ramp), the
        one at j * k + c for the task's arrival rank j, so the tasks keep their offer and arrival orders. Copy c > 0
        carries a replacement marker from its first call, as a replacement does, so no two copies share a cached
        prefix; it shares its task's recorded steps."""
        d = Path(cache) / "workloads"
        if (d / f"{name}_spec.json").exists():
            if (d / f"{name}_workload.json").exists():
                raise ValueError(f"workload {name} is prepared twice in {d}: as a spec and as token files")
            tokens, meta = generators.build(d, name)
        else:
            meta = json.loads((d / f"{name}_workload.json").read_text())
            tokens = np.load(d / f"{name}_tokens.npy", mmap_mode="r")
        # manifest order is per workload file: the burst file lists the tasks in another order
        tasks = []
        for t in sorted(meta["tasks"], key=lambda t: t["manifest"][arrival]):
            # float(): an arrival time enters a replicate's shuffle seed as text ("1800.0"), so its type matters
            steps = [Step(int(s["tok_off"]), int(s["prompt_tokens"]), int(s["output_tokens"]), float(s["gap_s"]),
                          s["func"], s.get("reasoning_output_tokens"), s.get("provider_duration_s"),
                          s.get("gap_kind"), int(s.get("history_tokens", 0)))
                     for s in t["steps"]]
            tasks.append(TaskSpec(int(t["manifest"][arrival]), t["task"], int(t["marker_tokens"]), steps,
                                  float(t["arrival_s"][arrival]), measured=bool(t.get("measured", True)),
                                  copy=int(t.get("copy", 0)), start_call=int(t.get("start_call", 0))))
        if copies > 1:
            at = sorted(t.arrival_s for t in tasks)
            n, span = len(at), at[-1] - at[0]
            if not np.allclose(at, at[0] + span * np.arange(n) / (n - 1)):
                raise ValueError(f"copies need an even ramp; load shape {arrival!r} is not one")
            slot = {t.task: k for k, t in enumerate(sorted(tasks, key=lambda t: t.arrival_s))}
            m = n * copies
            tasks = [TaskSpec(t.manifest_index * copies + c, t.task if c == 0 else f"{t.task}__copy-{c}",
                              t.marker_tokens, t.steps, at[0] + span * (slot[t.task] * copies + c) / (m - 1),
                              measured=t.measured, copy=c)
                     for t in tasks for c in range(copies)]
        workload = cls(tokens, tasks)
        workload.timingless_excluded = meta.get("timingless_excluded")
        return workload

    @classmethod
    def from_sessions(cls, sessions: list[SessionSpec], phases: list[int] | None = None) -> "Workload":
        """A workload of the given sessions, in list order (the offer order of simultaneous arrivals), with
        `phases[i]` the phase of session i (default all 0). Its calls carry no router-specific hints and its
        tasks no replacement marker, so it runs without replacements."""
        if not sessions:
            raise ValueError("no sessions")
        phases = [0] * len(sessions) if phases is None else list(phases)
        if len(phases) != len(sessions):
            raise ValueError(f"{len(phases)} phases for {len(sessions)} sessions")
        if len({s[0] for s in sessions}) != len(sessions):
            raise ValueError("session names must be unique")
        chunks, tasks, off = [], [], 0
        for i, ((name, arrival_s, calls), phase) in enumerate(zip(sessions, phases)):
            if not calls:
                raise ValueError(f"session {name} has no calls")
            steps = []
            for ids, output_tokens, gap_s in calls:
                ids = np.asarray(ids)
                if ids.ndim != 1 or not len(ids) or ids.min() < 0 or ids.max() >= 2 ** 32:
                    raise ValueError(f"session {name}: a prompt must be a non-empty 1-d array of token ids")
                chunks.append(ids.astype(np.uint32))
                steps.append(Step(off, len(ids), int(output_tokens), float(gap_s), ""))
                off += len(ids)
            tasks.append(TaskSpec(i, name, 0, steps, float(arrival_s), phase=int(phase)))
        return cls(np.concatenate(chunks), tasks)

    def release_prompt(self, task: TaskSpec, step: int, salt: int | None) -> None:
        """Drop answered-call memoization; the immutable input can recreate it."""
        self._cache.pop((task.manifest_index, step, salt), None)

    def tokens_for(self, task: TaskSpec, step: int, salt: int | None = None) -> np.ndarray:
        """Prompt tokens with this workload's replacement marker inserted."""
        s = task.steps[step]
        tokens = self.tokens[s.tok_off:s.tok_off + s.prompt_tokens]
        if salt is not None:
            m = task.marker_tokens
            marker = np.uint64(1 << 40) + np.uint64(salt) * np.uint64(1009) + np.arange(m, dtype=np.uint64)
            tokens = np.concatenate([tokens[:3], marker, tokens[3:]])
        return tokens

    def prompt(self, task: TaskSpec, step: int, salt: int | None,
               state: PromptState | None = None) -> tuple[list[int], int, int]:
        """(block keys, whole-prompt key, prompt length) of a call; a replacement's marker is spliced in
        after the system header, which shifts every later block, as the real marker does."""
        key = (task.manifest_index, step, salt)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        toks = self.tokens_for(task, step, salt)
        reuse = 0
        if state is not None and 0 <= state.step < step:
            old_tokens = self.tokens_for(task, state.step, salt)
            limit = min(len(old_tokens), len(toks))
            changed = np.flatnonzero(old_tokens[:limit] != toks[:limit])
            common = int(changed[0]) if len(changed) else limit
            reuse = min(common // BLOCK, len(toks) // BLOCK, len(state.keys))
        key_array, cumulative, whole = _prefix_arrays(toks, state, reuse)
        keys = key_array.tolist()
        if state is not None and state.step < step:
            state.step, state.keys, state.cumulative = step, key_array, cumulative
        out = (keys, whole, len(toks))
        if len(self._cache) > 4096:
            self._cache.clear()
        self._cache[key] = out
        return out
