"""GPU-owned canonical traces and per-session replay selections."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RecordedCall:
    trace_id: str
    call_id: int
    action_id: str
    messages: list
    message: dict
    output_tokens: int
    reasoning_tokens: int | None
    finish_reason: str
    history_tokens: int = 0     # prompt tokens computed by rounds absent from the trace (kv_pool/history.py)


class TraceCatalog:
    """Load each selected trajectory once; runtime GUIDs never own trace data."""

    def __init__(self, traces: list[dict], base: Path = Path('.')):
        if not isinstance(traces, list) or not traces:
            raise ValueError('trace catalog requires a nonempty traces list')
        self.traces: dict[str, tuple[RecordedCall, ...]] = {}
        self.sources: list[dict] = []
        for spec in traces:
            tid = spec['trace_id']
            if not isinstance(tid, str) or not tid:
                raise ValueError('trace_id must be a nonempty string')
            if tid in self.traces:
                raise ValueError(f'duplicate trace_id {tid!r}')
            path = (base / Path(spec['path']).expanduser()).resolve()
            records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
            meta = [r for r in records if r['type'] == 'trace_metadata']
            if len(meta) != 1 or meta[0].get('trace_format_version') != 5:
                raise ValueError(f'{path}: expected canonical trace format 5')
            actions = [r for r in records if r['type'] == 'action']
            # A TraceLab catalog states every call's history; one written before history seeding fails here.
            tracelab = meta[0].get('scaffold') == 'tracelab-synthetic'
            actions = [r for r in actions if r['action_type'] == 'llm_call']
            if 'agent_id' not in spec and len({r['agent_id'] for r in actions}) > 1:
                raise ValueError(f'{path}: multiple agents; select agent_id explicitly')
            actions = sorted((r for r in actions if 'agent_id' not in spec or r['agent_id'] == spec['agent_id']),
                             key=lambda r: (r['iteration'], r['ts_start']))
            calls = []
            for i, row in enumerate(actions):
                data = row['data']
                raw = data['raw_response']
                if isinstance(raw, str):
                    raw = json.loads(raw)
                choice = raw['choices'][0]
                usage = raw.get('usage', {})
                n = int(data['completion_tokens'])
                reasoning = data.get('reasoning_output_tokens', (usage.get('completion_tokens_details') or {}).get('reasoning_tokens'))
                if n <= 0 or reasoning is not None and (type(reasoning) is not int or not 0 <= reasoning <= n):
                    raise ValueError(f'{path}:{row["action_id"]}: invalid recorded decode lengths')
                if tracelab and 'history_tokens' not in data:
                    raise ValueError(f'{path}: TraceLab catalog without history_tokens; write it again')
                calls.append(RecordedCall(tid, i, row['action_id'], data['messages_in'], choice['message'],
                                          n, reasoning, choice['finish_reason'], int(data.get('history_tokens', 0))))
            if not calls:
                raise ValueError(f'{path}: no llm_call actions for trace {tid}')
            self.traces[tid] = tuple(calls)
            self.sources.append(dict(spec, path=str(path)))

    @classmethod
    def load(cls, path: Path) -> TraceCatalog:
        path = path.expanduser().resolve()
        return cls(json.loads(path.read_text())['traces'], path.parent)

    def get(self, trace_id: str, call_id: int) -> RecordedCall:
        return self.traces[trace_id][call_id]

    def first(self) -> RecordedCall:
        return next(iter(self.traces.values()))[0]


class ReplayError(ValueError):
    def __init__(self, status_code: int, detail: dict):
        super().__init__(detail['error'])
        self.status_code, self.detail = status_code, detail


@dataclass
class ReplaySession:
    trace_id: str
    next_call_id: int = 0


@dataclass
class RequestBinding:
    session_id: str
    request_id: str
    ref: RecordedCall
    state: str = 'in_flight'

    def metadata(self) -> dict:
        return dict(session_id=self.session_id, request_id=self.request_id,
                    replay=dict(trace_id=self.ref.trace_id, call_id=self.ref.call_id))


class ReplayRegistry:
    """Select then commit synchronously, after input validation and before submission.

    No await is permitted between prepare and accept on the service event loop.
    Bindings survive completion/abort, so late events and duplicate requests keep
    their original identity even after a later seek.
    """

    def __init__(self, catalog: TraceCatalog):
        self.catalog = catalog
        self.sessions: dict[str, ReplaySession] = {}
        self.requests: dict[str, RequestBinding] = {}

    def check_duplicate(self, request_id: object) -> None:
        if isinstance(request_id, str) and request_id in self.requests:
            old = self.requests[request_id]
            raise ReplayError(409, dict(error='duplicate_request', state=old.state, **old.metadata()))

    def prepare(self, body: dict) -> RequestBinding:
        sid, rid = body.get('session_id'), body.get('request_id')
        if not isinstance(sid, str) or not sid or not isinstance(rid, str) or not rid:
            raise ReplayError(400, dict(error='session_id and request_id must be nonempty strings'))
        self.check_duplicate(rid)
        replay = body.get('replay', {})
        if not isinstance(replay, dict) or set(replay) - {'trace_id', 'call_id'}:
            raise ReplayError(400, dict(error='replay accepts only trace_id and call_id'))
        tid = replay.get('trace_id')
        session = self.sessions.get(sid)
        if tid is not None and (not isinstance(tid, str) or not tid):
            raise ReplayError(400, dict(error='trace_id must be a nonempty string'))
        if session is None and tid is None:
            raise ReplayError(400, dict(error='first request for a session requires replay.trace_id'))
        if session is not None:
            if tid is not None and tid != session.trace_id:
                raise ReplayError(409, dict(error='session_trace_conflict'))
            tid = session.trace_id
        if tid not in self.catalog.traces:
            raise ReplayError(404, dict(error='unknown_trace', trace_id=tid))
        index = replay.get('call_id')
        if index is None:
            index = session.next_call_id if session is not None else 0
        if type(index) is not int or not 0 <= index < len(self.catalog.traces[tid]):
            raise ReplayError(400, dict(error='call_id is outside the trace LLM sequence', trace_id=tid, call_id=index))
        return RequestBinding(sid, rid, self.catalog.get(tid, index))

    def accept(self, binding: RequestBinding) -> None:
        session = self.sessions.setdefault(binding.session_id, ReplaySession(binding.ref.trace_id))
        session.next_call_id = binding.ref.call_id + 1
        self.requests[binding.request_id] = binding
