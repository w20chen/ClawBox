"""CPU-side load for the joined service from the TraceLab development workload (wall-paced capacity checks).

The public TraceLab source has seeded token ids, not text. Every id maps deterministically to one
space-prefixed lowercase word that the pinned tokenizer encodes as exactly one token, so a call's
message tokenizes to a sequence with the offline prompt's equality structure: equal ids give equal
words, and prompts sharing a prefix share it after rendering. Messages follow the conversation as an
agent appends to it (`conversation`): a call keeps the previous call's messages inside the prefix the two
prompts share, cuts a message crossing that boundary, and appends the rest as one new user message. The
chat template adds about five tokens per message. Sessions arrive, start, wait their
recorded tool gaps and stop exactly as the offline open-loop client (client.Sim) does. The catalog
records only output lengths; the service never sees TraceLab tokens.

    python -m serving_sim.joined.tracelab_load catalog --source S.npz --tokenizer-dir D --out C
    python -m serving_sim.joined.tracelab_load drive --url http://127.0.0.1:8000 --catalog C --out O \
        --clock GPU_OUT/validity.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
import zlib
from pathlib import Path

import numpy as np

WORD = re.compile(r'^ [a-z]{3,12}$')
_MIX = np.uint64(0x9E3779B97F4A7C15)


def word_table(tokenizer_dir: Path) -> list[str]:
    """Words that encode to one token alone and keep their tokens when concatenated."""
    from vllm.tokenizers import get_tokenizer
    tok = get_tokenizer(str(tokenizer_dir), local_files_only=True)
    words = []
    for i in range(len(tok)):
        text = tok.decode([i])
        if WORD.match(text) and tok.encode(text, add_special_tokens=False) == [i]:
            words.append(text)
    sample = np.random.default_rng(0).integers(0, len(words), 20000)
    if tok.encode(''.join(words[j] for j in sample), add_special_tokens=False) != [tok.encode(words[j], add_special_tokens=False)[0] for j in sample]:
        raise ValueError('word table does not round-trip under concatenation')
    return words


def text(ids: np.ndarray, words: np.ndarray) -> str:
    """One word per TraceLab token id; equal ids give equal words."""
    with np.errstate(over='ignore'):
        index = ((np.asarray(ids, dtype=np.uint64) * _MIX) >> np.uint64(20)) % np.uint64(len(words))
    return ''.join(words[index.astype(np.int64)])


def conversation(ids: np.ndarray, previous: tuple[np.ndarray, list[tuple[int, int]], dict] | None,
                 words: np.ndarray) -> tuple[list[dict], tuple[np.ndarray, list[tuple[int, int]], dict]]:
    """(messages for prompt `ids`, state for the session's next call); message texts are reused."""
    bounds: list[tuple[int, int]] = []
    texts: dict = {}
    shared = 0
    if previous is not None:
        old, old_bounds, old_texts = previous
        n = min(len(ids), len(old))
        changed = np.flatnonzero(ids[:n] != old[:n])
        shared = int(changed[0]) if len(changed) else n
        bounds = [b for b in old_bounds if b[1] <= shared]
        texts = {b: old_texts[b] for b in bounds}
        end = bounds[-1][1] if bounds else 0
        if end < shared:
            bounds.append((end, shared))
    if shared < len(ids):
        bounds.append((shared, len(ids)))
    for b in bounds:
        if b not in texts:
            texts[b] = text(ids[b[0]:b[1]], words)
    return [dict(role='user', content=texts[b]) for b in bounds], (ids, bounds, texts)


def tracelab_messages(catalog_dir: Path):
    """(trace, call) -> the messages `drive` sends for that call, for prompts.prepare (calls of a trace in
    order). A session starts at its task's start_call; earlier calls are never sent."""
    load = json.loads((catalog_dir / 'load.json').read_text())
    wl = load_workload(load['workload'])
    words = np.asarray(load['words'], dtype=object)
    tasks = {task.task: task for task in wl.tasks}
    state: dict[str, tuple] = {}

    def messages(trace: str, call: int) -> list[dict]:
        task = tasks[trace]
        if call < task.start_call:
            return [dict(role='user', content=' unsent')]
        salt = zlib.crc32(task.task.encode()) if task.copy else None
        out, state[trace] = conversation(wl.tokens_for(task, call, salt),
                                         None if call == task.start_call else state[trace], words)
        return out
    return messages


def load_workload(spec: dict):
    from serving_sim.workload import tracelab_replay
    if 'exclude_timingless_sessions' not in spec:
        raise ValueError('catalog written before timing-less exclusion and history seeding; write it again')
    return tracelab_replay.open_loop(Path(spec['source']), spec['rate'], spec['seed'], spec['stop_s'],
                                     spec['exclude_timingless_sessions'])


def write_catalog(source: Path, tokenizer_dir: Path, out: Path, rate: float, seed: int, stop_s: float,
                  exclude_timingless_sessions: bool = True) -> None:
    out.mkdir(parents=True, exist_ok=False)
    (out / 'traces').mkdir()
    spec = dict(source=str(source.resolve()), rate=rate, seed=seed, stop_s=stop_s,
                exclude_timingless_sessions=exclude_timingless_sessions)
    wl = load_workload(spec)
    words = word_table(tokenizer_dir)
    traces = []
    for task in wl.tasks:
        rows = [dict(type='trace_metadata', trace_format_version=5, scaffold='tracelab-synthetic', model='tracelab',
                     instance_id=task.task)]
        for i, st in enumerate(task.steps):
            message = dict(role='assistant', content=' synthetic output')
            if st.func:
                message['tool_calls'] = [dict(id=f'tool-{i}', type='function',
                                              function=dict(name=st.func, arguments='{}'))]
            data = dict(messages_in=[dict(role='user', content=' preprocessing warmup')], completion_tokens=st.output_tokens,
                        raw_response=dict(choices=[dict(message=message, finish_reason='stop')], usage={}))
            if st.reasoning_output_tokens is not None:
                data['reasoning_output_tokens'] = st.reasoning_output_tokens
            data['history_tokens'] = st.history_tokens
            rows.append(dict(type='action', action_type='llm_call', action_id=f'{task.task}#{i}', agent_id='tracelab',
                             iteration=i, ts_start=float(i), data=data))
        path = out / 'traces' / f'{task.manifest_index:05d}.jsonl'
        path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        traces.append(dict(trace_id=task.task, path=str(path.relative_to(out))))
    (out / 'catalog.json').write_text(json.dumps(dict(traces=traces), indent=1))
    (out / 'load.json').write_text(json.dumps(dict(workload=spec, words=words), indent=1))


def service_clock(validity: Path):
    """The service's paced clock (validity.json `clock`); its origin is time.monotonic() on this host."""
    from serving_sim.joined.joined import PacedClock
    c = json.loads(validity.read_text())['clock']
    if not 0 <= time.monotonic() - c['monotonic_w0'] < 86400:
        raise ValueError(f'{validity}: the service clock does not belong to this host')
    return PacedClock(c['v0'], c['k'], c['monotonic_w0'], c['warmup_k'], c['warmup_until'])


async def drive(url: str, catalog: Path, out: Path, clock, model: str, stop_s: float | None = None) -> None:
    """Run every session against `url`, timing arrivals and tool gaps on `clock` (virtual seconds)."""
    import httpx
    from serving_sim.engine.config import load_params
    from serving_sim.engine.topology import configure, standard
    out.mkdir(parents=True, exist_ok=False)
    load = json.loads((catalog / 'load.json').read_text())
    wl = load_workload(load['workload'])
    words = np.asarray(load['words'], dtype=object)
    cfg = configure(standard('8A'))
    overhead = cfg.get('client_call_overhead_s', load_params(cfg)['client_call_overhead_s'])
    stop_s = load['workload']['stop_s'] if stop_s is None else stop_s
    observations = []

    async def until(virtual: float) -> None:
        delay = clock.wall(virtual) - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)

    async def session(client, task) -> None:
        if task.arrival_s > stop_s:
            return
        await until(task.arrival_s)
        salt = zlib.crc32(task.task.encode()) if task.copy else None
        state = None
        revision = 0

        async def signal(event: str, turn: int, **fields) -> None:
            nonlocal revision
            revision += 1
            body = dict(protocol=1, event=event, program_id=task.task, turn_id=turn,
                        revision=revision, observed_at=clock.virtual(time.monotonic()), **fields)
            response = await client.post('/v1/scheduler/signals', json=body)
            response.raise_for_status()

        for step in range(task.start_call, len(task.steps)):
            messages, state = conversation(wl.tokens_for(task, step, salt), state, words)
            tools = [task.steps[step].func] if task.steps[step].func else []
            final = step + 1 == len(task.steps)
            await signal('turn.started', step + 1)
            body = dict(model=model, session_id=task.task, request_id=f'{task.task}#{step}', stream=True,
                        messages=messages, replay=dict(trace_id=task.task, call_id=step),
                        scheduler=dict(protocol=1, program_id=task.task, turn_id=step + 1,
                                       final=final, tool_names=tools))
            # Observation times are time.monotonic(): clock.wall(virtual) gives each one's due time.
            row = dict(session_id=task.task, request_id=body['request_id'], call_id=step,
                       send_monotonic_s=time.monotonic())
            async with client.stream('POST', '/v1/chat/completions', json=body) as stream:
                stream.raise_for_status()
                async for line in stream.aiter_lines():
                    if not line.startswith('data: ') or line == 'data: [DONE]':
                        continue
                    chunk = json.loads(line[6:])
                    if 'error' in chunk:
                        raise RuntimeError(chunk)
                    row.setdefault('first_chunk_monotonic_s', time.monotonic())
                    if chunk['choices'][0]['finish_reason'] is not None:
                        row['finish_monotonic_s'] = time.monotonic()
                        row['usage'] = chunk.get('usage')
            observations.append(row)
            if final:
                await signal('program.finished', step + 1, completed=True)
                return
            if tools:
                await signal('tool.started', step + 1, tool_call_id=step + 1, tool_names=tools)
            due = clock.virtual(time.monotonic()) + task.steps[step].gap_s / cfg['tool_speed'] + overhead
            if due > stop_s:
                return
            await until(due)
            if tools:
                await signal('tool.finished', step + 1, tool_call_id=step + 1, tool_names=tools)

    # Expire idle connections before uvicorn's 5 s keep-alive timeout: with equal timeouts a request sent as the
    # server closes the connection fails with ReadError (seen during a k=4 warm-up).
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=None, keepalive_expiry=2.)
    async with httpx.AsyncClient(base_url=url, timeout=None, limits=limits) as client:
        try:
            await asyncio.gather(*(session(client, task) for task in wl.tasks))
        finally:
            (out / 'client-observations.json').write_text(json.dumps(observations, indent=1))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='command', required=True)
    cat = sub.add_parser('catalog')
    cat.add_argument('--source', type=Path, required=True)
    cat.add_argument('--tokenizer-dir', type=Path, required=True)
    cat.add_argument('--out', type=Path, required=True)
    cat.add_argument('--rate', type=float, default=.0298)
    cat.add_argument('--seed', type=int, default=0)
    cat.add_argument('--stop-s', type=float, default=9000.)
    drv = sub.add_parser('drive')
    drv.add_argument('--url', required=True)
    drv.add_argument('--catalog', type=Path, required=True)
    drv.add_argument('--out', type=Path, required=True)
    drv.add_argument('--clock', type=Path, help="the service's validity.json: share its paced clock (same host)")
    drv.add_argument('--k', type=float, default=1., help='without --clock: own clock at this pace, starting now')
    drv.add_argument('--model', default='qwen36-r2')
    drv.add_argument('--stop-s', type=float, help='send no call after this virtual time (default: the catalog horizon)')
    args = ap.parse_args(argv)
    if args.command == 'catalog':
        write_catalog(args.source, args.tokenizer_dir, args.out, args.rate, args.seed, args.stop_s)
    else:
        if args.clock is not None:
            clock = service_clock(args.clock)
        else:
            from serving_sim.joined.joined import PacedClock
            clock = PacedClock(0., args.k, time.monotonic())
        asyncio.run(drive(args.url, args.catalog, args.out, clock, args.model, args.stop_s))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
