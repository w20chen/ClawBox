"""Prepared prompt token ids of every recorded call, for the joined service's trace-prompt mode.

In replay the GPU side already answers from the recorded trace; `serve --prompt-source trace` also takes each
call's prompt from it, so the service never renders or tokenizes at runtime. `prepare` renders each recorded
call's messages once through the same vLLM path as the service (`joined.render_session_prompt`) and stores the
ids per trace as deltas on the previous call:

- `prompts.bin`: uint32 ids; `prompts.json`: {trace_id: [[keep, offset, new], ...]} per call id, where the call's
  ids are the previous call's first `keep` ids followed by `new` ids at `offset`.

    python -m serving_sim.joined.prompts prepare --catalog C/catalog.json --tokenizer-dir D [--tracelab]
"""
from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterable
from pathlib import Path

import numpy as np


def write(directory: Path, calls: Iterable[tuple[str, int, np.ndarray]]) -> None:
    """Store (trace id, call id, ids) given trace by trace in call order."""
    index: dict[str, list[list[int]]] = {}
    previous: dict[str, np.ndarray] = {}
    with (directory/'prompts.bin').open('wb') as out:
        offset = 0
        for trace, call, ids in calls:
            rows = index.setdefault(trace, [])
            if call != len(rows):
                raise ValueError(f'{trace}: call {call} out of order')
            old = previous.get(trace, np.empty(0, dtype=np.uint32))
            n = min(len(old), len(ids))
            changed = np.flatnonzero(old[:n] != ids[:n])
            keep = int(changed[0]) if len(changed) else n
            new = np.asarray(ids[keep:], dtype='<u4')
            out.write(new.tobytes())
            rows.append([keep, offset, len(new)])
            offset += len(new)
            previous[trace] = np.asarray(ids, dtype=np.uint32)
    (directory/'prompts.json').write_text(json.dumps(index))


class TracePrompts:
    """Each recorded call's ids; a session's consecutive calls rebuild from its previous one."""

    def __init__(self, directory: Path):
        self.index = json.loads((directory/'prompts.json').read_text())
        self.tokens = np.memmap(directory/'prompts.bin', dtype='<u4', mode='r')
        self.last: dict[str, tuple[int, np.ndarray]] = {}

    def ids(self, trace: str, call: int, session: str) -> np.ndarray:
        rows = self.index[trace]
        start, ids = self.last.get(session, (-1, np.empty(0, dtype=np.uint32)))
        if start > call:
            start, ids = -1, np.empty(0, dtype=np.uint32)
        for i in range(start + 1, call + 1):
            keep, offset, new = rows[i]
            ids = np.concatenate([ids[:keep], self.tokens[offset:offset + new]])
        self.last[session] = call, ids
        return ids

    def release(self, session: str) -> None:
        self.last.pop(session, None)


def renderer(tokenizer_dir: Path):
    """vLLM's renderer for the standard stack's model, without building a simulated cluster."""
    from vllm.config import DeviceConfig, ModelConfig, VllmConfig
    from vllm.renderers.hf import HfRenderer
    from vllm.tokenizers import get_tokenizer
    from serving_sim.engine.stack import load_stack
    from serving_sim.engine.engine_real import SUPPORTED
    from serving_sim.engine.topology import configure, standard
    model = load_stack(configure(standard('8A'))['stack'], SUPPORTED).descriptor['model']
    config = ModelConfig(model=str(Path(__file__).parent.parent/'params'/'hf'/model.split('/')[-1]),
                         tokenizer=str(tokenizer_dir), dtype='bfloat16', language_model_only=True)
    tokenizer = get_tokenizer(str(tokenizer_dir), local_files_only=True)
    return HfRenderer(VllmConfig(model_config=config, device_config=DeviceConfig('cpu')), tokenizer), tokenizer


def prepare(catalog: Path, tokenizer_dir: Path,
            messages: Callable[[str, int], list[dict]] | None = None) -> None:
    """Render every catalog call (recorded messages_in, or `messages(trace, call)`) into prompts.bin/json."""
    from serving_sim.joined.joined import render_session_prompt
    from serving_sim.joined.segments import SegmentTokenizer
    from serving_sim.workload.trace_reference import TraceCatalog
    refs = TraceCatalog.load(catalog)
    render, tokenizer = renderer(tokenizer_dir)
    encoder = SegmentTokenizer(tokenizer)

    def calls():
        for trace, recorded in refs.traces.items():
            pieces = {}
            for ref in recorded:
                body = dict(messages=messages(trace, ref.call_id) if messages else ref.messages)
                ids, pieces = render_session_prompt(render, body, encoder, pieces)
                yield trace, ref.call_id, np.asarray(ids, dtype=np.uint32)
    try:
        write(catalog.parent, calls())
    finally:
        render.shutdown()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='command', required=True)
    prep = sub.add_parser('prepare')
    prep.add_argument('--catalog', type=Path, required=True)
    prep.add_argument('--tokenizer-dir', type=Path, required=True)
    prep.add_argument('--tracelab', action='store_true',
                      help="the catalog's calls are tracelab_load conversations, not recorded messages_in")
    args = ap.parse_args(argv)
    messages = None
    if args.tracelab:
        from serving_sim.joined.tracelab_load import tracelab_messages
        messages = tracelab_messages(args.catalog.parent)
    prepare(args.catalog, args.tokenizer_dir, messages)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
