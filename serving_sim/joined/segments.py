"""Exact reuse of a session's tokenized prompt pieces between added tokens.

A Hugging Face fast tokenizer first splits text at its added tokens (`<|im_start|>`, `<|im_end|>`, ...),
then normalizes, pre-tokenizes and BPE-encodes each remaining piece independently. When no added token
strips or normalizes its neighbours, a text's ids are therefore the concatenation of its pieces' ids.
A chat template wraps every message in added tokens, so consecutive calls of one session share nearly
all pieces; only pieces absent from the session's previous call are encoded.

SERVING_SIM_PROMPT_TOKENIZE selects `segments` (default), `verify` (also encode the whole text and
require equal ids) or `full` (vLLM's whole-text tokenization only).
"""
from __future__ import annotations

import os
import re
from typing import Any

import numpy as np

MODES = ('segments', 'verify', 'full')


def mode() -> str:
    value = os.environ.get('SERVING_SIM_PROMPT_TOKENIZE', 'segments')
    if value not in MODES:
        raise ValueError(f'SERVING_SIM_PROMPT_TOKENIZE must be one of {MODES}')
    return value


class SegmentTokenizer:
    """Encode rendered prompts piecewise, reusing the pieces of one session's previous call."""

    def __init__(self, tokenizer: Any):
        added = tokenizer.added_tokens_decoder
        if (not added or getattr(tokenizer, 'split_special_tokens', False)
                or any(t.lstrip or t.rstrip or t.single_word or t.normalized for t in added.values())):
            raise ValueError('added tokens do not split text into independently encoded pieces')
        self.tokenizer = tokenizer
        self.added = {t.content: np.array([i], dtype=np.uint32) for i, t in added.items()}
        # Leftmost-longest matching, as the tokenizer's added-vocabulary split.
        self.pattern = re.compile('(' + '|'.join(map(re.escape, sorted(self.added, key=len, reverse=True))) + ')')
        self.tokens = self.encoded_tokens = 0

    def encode(self, text: str, previous: dict[str, np.ndarray]) -> tuple[list[int], dict[str, np.ndarray]]:
        """(ids of `text`, its pieces' ids as uint32 arrays for the session's next call)."""
        parts = self.pattern.split(text)                  # odd positions are added tokens
        pieces = {part: previous.get(part) for part in parts[::2] if part}
        missing = [part for part, ids in pieces.items() if ids is None]
        if missing:
            for part, ids in zip(missing, self.tokenizer(missing, add_special_tokens=False)['input_ids']):
                pieces[part] = np.asarray(ids, dtype=np.uint32)
                self.encoded_tokens += len(ids)
        chunks = [self.added[part] if i % 2 else pieces[part] for i, part in enumerate(parts) if i % 2 or part]
        out = np.concatenate(chunks).tolist() if chunks else []
        self.tokens += len(out)
        return out, pieces

    def stats(self) -> dict:
        """Execution-only counts, separate from scientific outputs."""
        return dict(mode=mode(), tokens=self.tokens, encoded_tokens=self.encoded_tokens)
