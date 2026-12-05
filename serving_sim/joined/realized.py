"""Realized inputs of the joined service, written once per call as a delta on the session's previous call.

An agent resends its whole conversation on every call, so storing each call's messages and token ids in
full grows with prompt length times call count (11 GB for one cluster over 2.6 hours). Each call stores
only what differs from the same session's previous call:

- `realized-inputs.jsonl`: one line per call, `base` (the previous call's index or null), `keep` (leading
  messages equal to the base call's) and `messages` (the rest), plus tools and chat-template arguments;
- `realized-tokens.bin`: uint32 token ids; the call's record holds `token_base`, `token_keep` (leading
  ids equal to the base call's) and the new ids at `token_offset` (`token_new` of them).

`read` reconstructs every call's full ids (and messages) in acceptance order.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np


class RealizedInputs:
    """Append-only writer; keeps each live session's last messages and ids until its last call."""

    def __init__(self, out: Path):
        self.inputs = (out/'realized-inputs.jsonl').open('w')
        self.tokens = (out/'realized-tokens.bin').open('wb')
        self.last: dict[str, tuple[int, list, np.ndarray]] = {}

    def add(self, index: int, session: str, request_id: str, body: dict, ids: np.ndarray) -> dict:
        """Write call `index`; returns the token fields of its realized record."""
        messages = body['messages']
        base, keep, token_keep = None, 0, 0
        if session in self.last:
            base, old_messages, old_ids = self.last[session]
            while keep < min(len(messages), len(old_messages)) and messages[keep] == old_messages[keep]:
                keep += 1
            n = min(len(ids), len(old_ids))
            changed = np.flatnonzero(ids[:n] != old_ids[:n])
            token_keep = int(changed[0]) if len(changed) else n
        self.inputs.write(json.dumps(dict(index=index, request_id=request_id, base=base, keep=keep,
                                          messages=messages[keep:], tools=body.get('tools'),
                                          chat_template_kwargs=body.get('chat_template_kwargs', {}))) + '\n')
        record = dict(token_base=base, token_keep=token_keep, token_offset=self.tokens.tell() // 4,
                      token_new=len(ids) - token_keep)
        self.tokens.write(np.asarray(ids[token_keep:], dtype='<u4').tobytes())
        self.last[session] = index, messages, ids
        return record

    def release(self, session: str) -> None:
        """The session's last call: no later call uses it as a base."""
        self.last.pop(session, None)

    def flush(self) -> None:
        self.inputs.flush()
        self.tokens.flush()

    def close(self) -> None:
        self.inputs.close()
        self.tokens.close()


def read(path: Path, records: list[dict], messages: bool = False):
    """Yield (index, token ids, messages or None) of every call in acceptance order. A base is always its
    session's previous call, so only each live session's latest call is held."""
    tokens = np.fromfile(path/'realized-tokens.bin', dtype='<u4')
    lines = (path/'realized-inputs.jsonl').open() if messages else None
    latest: dict[int, tuple[np.ndarray, list | None]] = {}
    try:
        for index, record in enumerate(records):
            base = record['token_base']
            old_ids, old_messages = latest.pop(base) if base is not None else (None, None)
            new = tokens[record['token_offset']:record['token_offset'] + record['token_new']]
            ids = np.concatenate([old_ids[:record['token_keep']], new]) if base is not None else new
            full = None
            if lines is not None:
                row = json.loads(next(lines))
                if row['index'] != index or row['base'] != base:
                    raise ValueError(f'{path}: realized inputs and records disagree at call {index}')
                full = (old_messages[:row['keep']] if base is not None else []) + row['messages']
            latest[index] = ids, full
            yield index, ids, full
    finally:
        if lines is not None:
            lines.close()
