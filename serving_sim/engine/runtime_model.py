"""Per-model runtime storage for pure, bounded decode-cost memoization."""
from __future__ import annotations

from typing import Callable

import numpy as np


class DecodeCosts:
    """Dense finite-context memo, including the original warning sequence."""

    def __init__(self, limit: int):
        if limit <= 0:
            raise ValueError('positive physical context limit required')
        self.limit = limit
        self.values = np.empty((2, limit+1), dtype=np.float64)
        self.codes = np.zeros((2, limit+1), dtype=np.uint32)
        self.messages: list[tuple[str, ...]] = [()]
        self.message_ids = {(): 1}
        self.hits = self.misses = 0

    def get(self, context: int, verify: bool, compute: Callable[[], float]) -> float:
        from serving_sim.engine.validity import current, note
        if not 1 <= context <= self.limit:
            raise ValueError('context outside physical memo domain')
        row = int(verify)
        code = int(self.codes[row, context])
        if code:
            self.hits += 1
            for message in self.messages[code-1]:
                note(message)
            return float(self.values[row, context])
        self.misses += 1
        record = {'warnings': []}
        token = current.set(record)
        try:
            value = float(compute())
        finally:
            current.reset(token)
            for message in record['warnings']:
                note(message)
        messages = tuple(record['warnings'])
        code = self.message_ids.get(messages)
        if code is None:
            self.messages.append(messages)
            code = len(self.messages)
            self.message_ids[messages] = code
        self.values[row, context] = value
        self.codes[row, context] = code
        return value

    def stats(self) -> dict:
        return dict(context_limit=self.limit, dense_bytes=self.values.nbytes+self.codes.nbytes,
                    hits=self.hits, misses=self.misses, warning_sequences=len(self.messages),
                    scope='pure decode-only single-context, no-maintenance cost; counts over whole replay')


class RuntimeModel(dict):
    """Engine parameter copy sharing only immutable math and its pure memo."""

    def __init__(self, model: dict, tables: dict):
        super().__init__(model, tables=tables)
        geometry = model.get('xqa_sharing')
        self.decode_costs = DecodeCosts(geometry['max_seq_len']) if geometry is not None else None

    def copy(self) -> RuntimeModel:
        result = dict.__new__(type(self))
        dict.__init__(result, self)
        result.decode_costs = self.decode_costs
        return result
