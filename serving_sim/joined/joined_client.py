"""Send ordinary agent requests to an already-running GPU service; never read traces or start servers."""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

import httpx


def merge(message: dict, delta: dict) -> None:
    for k, v in delta.items():
        if k == 'tool_calls':
            tools = message.setdefault(k, [])
            for t in v:
                i = t['index']
                while len(tools) <= i:
                    tools.append({})
                for field, value in t.items():
                    if field == 'index':
                        continue
                    if field == 'function':
                        fn = tools[i].setdefault('function', {})
                        for a, b in value.items():
                            fn[a] = fn.get(a, '') + b if a == 'arguments' else b
                    else:
                        tools[i][field] = value
        elif k == 'role':
            message[k] = v
        else:
            message[k] = message.get(k, '') + v


async def exercise(url: str, requests: list[dict], out: Path, api_key: str | None = None) -> dict:
    """Exercise chat and signal streams using caller-owned messages and identities."""
    if not requests:
        raise ValueError('provide at least one request')
    out.mkdir(parents=True, exist_ok=False)
    sessions = {body['session_id'] for body in requests}
    signals = {sid: [] for sid in sessions}
    ready = {sid: asyncio.Event() for sid in sessions}
    observations, responses = [], []
    headers = {'Authorization': 'Bearer '+api_key} if api_key else {}
    async with httpx.AsyncClient(base_url=url, timeout=1800, headers=headers) as client:
        async def watch(sid):
            async with client.stream('GET', '/request-signals/events', params={'session_id': sid}) as stream:
                stream.raise_for_status()
                ready[sid].set()
                async for line in stream.aiter_lines():
                    if line.startswith('data: '):
                        event = json.loads(line[6:])
                        if 'error' in event:
                            raise RuntimeError(event)
                        signals[sid].append(event)
        watchers = [asyncio.create_task(watch(sid)) for sid in sessions]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in ready.values())), 15)
            for body in requests:
                sid, rid = body['session_id'], body['request_id']
                message, usage, replay = {}, None, None
                observed = dict(session_id=sid, request_id=rid, send_wall_s=time.time())
                async with client.stream('POST', '/v1/chat/completions', json=body) as stream:
                    stream.raise_for_status()
                    async for line in stream.aiter_lines():
                        if not line.startswith('data: ') or line == 'data: [DONE]':
                            continue
                        chunk = json.loads(line[6:])
                        if 'error' in chunk:
                            raise RuntimeError(chunk)
                        assert chunk['id'] == rid
                        if 'replay' in chunk:
                            assert chunk['session_id'] == sid and chunk['request_id'] == rid
                            assert type(chunk['replay']['call_id']) is int
                            if replay is not None:
                                assert replay == chunk['replay']
                            replay = chunk['replay']
                        observed.setdefault('first_token_wall_s', time.time())
                        if chunk['choices'][0]['finish_reason'] is not None:
                            observed['finish_wall_s'] = time.time()
                        merge(message, chunk['choices'][0]['delta'])
                        usage = chunk.get('usage', usage)
                assert replay is not None and usage is not None and 'finish_wall_s' in observed
                assert usage['total_tokens'] == usage['prompt_tokens'] + usage['completion_tokens']
                observed['replay'] = replay
                observations.append(observed)
                responses.append(dict(session_id=sid, request_id=rid, replay=replay, message=message, usage=usage))
            await asyncio.sleep(.05)
        finally:
            for watcher in watchers:
                watcher.cancel()
            results = await asyncio.gather(*watchers, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                raise result
    expected = {body['request_id']:body['session_id'] for body in requests}
    returned = {row['request_id']:row['replay'] for row in responses}
    observed_ids = set()
    for sid, events in signals.items():
        assert events and all(event['session_id'] == sid for event in events)
        assert [event['t'] for event in events] == sorted(event['t'] for event in events)
        for event in events:
            rid = event['request_id']
            if rid in expected:
                assert sid == expected[rid] and event['replay'] == returned[rid]
                observed_ids.add(rid)
    assert set(expected) <= observed_ids, f'missing signals for {set(expected)-observed_ids}'
    (out/'client-observations.json').write_text(json.dumps(observations, indent=2))
    (out/'responses.json').write_text(json.dumps(responses, indent=2))
    (out/'signals.json').write_text(json.dumps(signals, indent=2))
    return dict(sessions=len(sessions), calls=len(responses), signal_records=sum(map(len, signals.values())))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True, help='already-running GPU service URL')
    parser.add_argument('--requests', required=True, type=Path, help='JSON list of normal chat request bodies')
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--api-key')
    args = parser.parse_args()
    print(json.dumps(asyncio.run(exercise(args.url, json.loads(args.requests.read_text()), args.out, args.api_key)), indent=2))


if __name__ == '__main__':
    main()
