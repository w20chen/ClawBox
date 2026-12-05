"""Aggregate step-composition support, read from each stack's own fit provenance.

The stored coordinates intentionally use fields retained by historical step logs.
They do not certify heterogeneous-length coverage or end-to-end accuracy.
"""
from __future__ import annotations

from bisect import bisect_right
from functools import lru_cache
import json
from pathlib import Path
from typing import Iterable

# Existing Qwen36 diagnostic context bands; a bin edge belongs to the upper bin.
CONTEXT_EDGES = (16384, 65536, 131072)


def cell(n_dec: int, n_pf: int, pt: int, dctx: float, attn: float) -> tuple[str, int, int]:
    """Step kind, mean-attention-context band and actual decode batch (no minimum support count)."""
    context = max(dctx/n_dec if n_dec else 0., attn/pt if pt else 0.)
    kind = 'mixed' if n_dec and n_pf else ('prefill' if n_pf else 'decode')
    return kind, bisect_right(CONTEXT_EDGES, context), int(n_dec)


@lru_cache(maxsize=1)
def provenance() -> dict:
    return json.loads((Path(__file__).resolve().parents[1]/'params/fit-coverage.json').read_text())


def summarize(stack: str | None, rows: Iterable[tuple], previous: dict | None = None) -> dict:
    """Rows contain n_dec, n_pf, pt, dctx, attn, elapsed simulated seconds."""
    manifest = provenance()
    key = manifest['aliases'].get(stack, stack)
    source = manifest['stacks'].get(key)
    covered = {tuple(c) for c in source['cells']} if source else set()
    previous = previous or {}
    steps = previous.get('steps', 0)
    outside = previous.get('outside_steps') or 0
    seconds = previous.get('step_time_s', 0.)
    outside_s = previous.get('outside_step_time_s') or 0.
    for nd, npf, pt, dc, at, duration in rows:
        if not (nd or npf):
            continue
        steps += 1
        seconds += duration
        if cell(int(nd), int(npf), int(pt), float(dc), float(at)) not in covered:
            outside += 1
            outside_s += duration
    return dict(stack=stack, available=source is not None, steps=steps, step_time_s=seconds,
                outside_steps=outside if source else None,
                outside_step_time_s=outside_s if source else None,
                outside_step_share=outside/steps if source and steps else (0. if source else None),
                outside_step_time_share=outside_s/seconds if source and seconds else (0. if source else None),
                source=source['source'] if source else 'No occupied fit-cell provenance available for this stack',
                context_coordinate=manifest['context_coordinate'])
