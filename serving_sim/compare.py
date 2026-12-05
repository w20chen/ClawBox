"""Strict saved-output comparison for behavior-preserving simulator changes."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np


EXECUTION_COLUMNS = {'real_steps.npz': {'sched_cpu_s', 'update_cpu_s'}}


def _same(a, b) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, float) and math.isnan(a):
        return math.isnan(b)
    return a == b


def compare(control: Path, candidate: Path) -> dict:
    """Require every scientific field, dtype and order; ignore only named host timings.

    Calls retain their existing byte contract. Other NPZ archives are compared
    column-wise because their native scheduler CPU timings legitimately differ.
    """
    names = {p.name for p in control.glob('*.npz')}
    if names != {p.name for p in candidate.glob('*.npz')} or not names:
        raise AssertionError('NPZ file set differs or is empty')
    columns, rows = 0, {}
    for name in sorted(names):
        with np.load(control/name, allow_pickle=False) as a, np.load(candidate/name, allow_pickle=False) as b:
            if a.files != b.files:
                raise AssertionError(f'{name}: columns/order differ')
            rows[name] = len(a[a.files[0]]) if a.files else 0
            for key in a.files:
                x, y = a[key], b[key]
                if x.shape != y.shape or x.dtype != y.dtype:
                    raise AssertionError(f'{name}:{key}: shape/dtype differs')
                if key in EXECUTION_COLUMNS.get(name, set()):
                    continue
                equal = np.array_equal(x, y, equal_nan=True) if x.dtype.kind in 'fc' else np.array_equal(x, y)
                if not equal:
                    raise AssertionError(f'{name}:{key}: values differ')
                columns += 1
    if (control/'calls.npz').read_bytes() != (candidate/'calls.npz').read_bytes():
        raise AssertionError('calls.npz: byte contract differs')
    for name in ('stats.json', 'validity.json', 'config.json', 'summary.json'):
        a, b = [json.loads((directory/name).read_text()) for directory in (control, candidate)]
        if name in ('stats.json', 'summary.json'):
            a.pop('wall_s', None)
            b.pop('wall_s', None)
        if not _same(a, b):
            raise AssertionError(f'{name}: scientific content differs')
    name = 'request_signals.jsonl'
    if (control/name).exists() or (candidate/name).exists():
        if (control/name).read_bytes() != (candidate/name).read_bytes():
            raise AssertionError(f'{name}: content/order differs')
    return dict(scientific_columns=columns, rows=rows, calls_byte_identical=True,
                ignored_execution_columns={k: sorted(v) for k, v in EXECUTION_COLUMNS.items()},
                control=str(control.resolve()), candidate=str(candidate.resolve()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('control', type=Path)
    parser.add_argument('candidate', type=Path)
    args = parser.parse_args(argv)
    print(json.dumps(compare(args.control, args.candidate), indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
