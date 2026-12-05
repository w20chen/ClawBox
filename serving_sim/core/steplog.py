"""Columnar step storage in Rust, exported with the logged Python number kinds."""
from __future__ import annotations

from pathlib import Path

import numpy as np

from serving_sim.native import lib

StepLog = lib.StepLog
_INT = 0


class StepSpill:
    """Step rows a run no longer reads or updates, appended to disk in batches (one raw file per card and column)
    and dropped from memory; `table` reads them back in order, so the exported table is unchanged."""

    def __init__(self, directory: Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.rows: dict[int, int] = {}

    def _path(self, idx: int, column: int, kind: str) -> Path:
        return self.dir / f'card{idx}-col{column}.{kind}'

    def take(self, idx: int, log: StepLog, upto: int) -> None:
        """Append rows [log.base, upto) of card `idx` to disk, then forget them."""
        n = min(upto, len(log)) - log.base
        if n <= 0:
            return
        if self.rows.get(idx, 0) != log.base:
            raise ValueError(f'card {idx}: step log forgot rows that were never spilled')
        for c, (values, kinds) in enumerate(zip(log.values, log.kinds)):
            with open(self._path(idx, c, 'f8'), 'ab') as f:
                f.write(np.frombuffer(values, dtype=np.float64)[:n].tobytes())
            with open(self._path(idx, c, 'i1'), 'ab') as f:
                f.write(np.frombuffer(kinds, dtype=np.int8)[:n].tobytes())
        self.rows[idx] = log.base + n
        log.forget_before(log.base + n)

    def column(self, idx: int, c: int) -> tuple[np.ndarray, np.ndarray]:
        """Card `idx`'s spilled values and kinds of column `c`."""
        if not self.rows.get(idx):
            return np.empty(0), np.empty(0, dtype=np.int8)
        return (np.fromfile(self._path(idx, c, 'f8'), dtype=np.float64),
                np.fromfile(self._path(idx, c, 'i1'), dtype=np.int8))


def table(logs: list[tuple[int, StepLog]], columns: list[str], spill: StepSpill | None = None) -> dict[str, np.ndarray]:
    """Every log's rows in order with its card index first (`columns[0]`), each column with the dtype
    `core.tables._array` gives the same values; rows spilled to `spill` come first."""
    def dtype_of(parts: list[np.ndarray], kinds: list[np.ndarray]) -> np.ndarray:
        values = np.concatenate(parts) if parts else np.empty(0)
        k = np.concatenate(kinds) if kinds else np.empty(0, dtype=np.int8)
        if len(k) and (k == _INT).all():
            return values.astype(np.int64)
        return values.astype(np.float64)
    if any(log.base != (0 if spill is None else spill.rows.get(idx, 0)) for idx, log in logs):
        raise ValueError('a step log with forgotten rows cannot be exported whole')
    snapshots = [(log.values, log.kinds) for _, log in logs]
    engine = [np.full(len(log), float(idx)) for idx, log in logs]
    out = {columns[0]: dtype_of(engine, [np.zeros(len(log), dtype=np.int8) for _, log in logs])}
    for c, name in enumerate(columns[1:]):
        values, kinds = [], []
        for (idx, _), (kept_values, kept_kinds) in zip(logs, snapshots):
            if spill is not None:
                v, k = spill.column(idx, c)
                values.append(v)
                kinds.append(k)
            values.append(np.frombuffer(kept_values[c], dtype=np.float64))
            kinds.append(np.frombuffer(kept_kinds[c], dtype=np.int8))
        out[name] = dtype_of(values, kinds)
    return out
