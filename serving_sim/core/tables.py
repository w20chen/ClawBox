"""Native simulation interface."""
from __future__ import annotations

from pathlib import Path

import numpy as np

Table = dict[str, list]


def from_rows(rows: list, columns: list[str]) -> Table:
    """Rows (tuples in `columns` order) to a table."""
    out: Table = {c: [] for c in columns}
    for row in rows:
        if len(row) != len(columns):
            raise ValueError(f"row of {len(row)} values for columns {columns}")
        for c, v in zip(columns, row):
            out[c].append(v)
    return out


def from_records(records: list[dict]) -> Table:
    """Dict records with identical keys to a table (column order: the first record's)."""
    if not records:
        return {}
    columns = list(records[0])
    out: Table = {c: [] for c in columns}
    for r in records:
        if list(r) != columns:
            raise ValueError(f"record keys {list(r)} differ from {columns}")
        for c in columns:
            out[c].append(r[c])
    return out


def _array(values: list) -> np.ndarray:
    """One column as a numpy array: bool, int64, float64 (None -> NaN) or unicode. Mixed kinds fail."""
    if isinstance(values, np.ndarray):              # already typed by its producer (core.steplog.table)
        return values
    if all(isinstance(v, (bool, np.bool_)) for v in values) and values:
        return np.array(values, dtype=bool)
    if all(isinstance(v, (int, np.integer)) and not isinstance(v, (bool, np.bool_)) for v in values) and values:
        return np.array(values, dtype=np.int64)
    if all(v is None or (isinstance(v, (int, float, np.integer, np.floating)) and not isinstance(v, (bool, np.bool_)))
           for v in values):
        return np.array([np.nan if v is None else v for v in values], dtype=np.float64)
    if all(isinstance(v, str) for v in values):
        return np.array(values, dtype=str)
    raise TypeError(f"column of mixed kinds: {sorted({type(v).__name__ for v in values})}")


def save(t: Table, path: Path) -> None:
    np.savez(path, **{c: _array(v) for c, v in t.items()})
