"""In-process simulator request status and resumable SSE delivery."""
from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from typing import Any

from fastapi import HTTPException


class SignalHTTPError(HTTPException):
    """Keep cursor metadata intact even under the native API's error formatter."""


class CursorError(ValueError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


class Feed:
    def __init__(self) -> None:
        self.events: deque = deque(maxlen=100000)
        self.latest: dict[tuple,dict]={}
        self.sequence=0
        self.epoch=str(time.time_ns())
        self.changed=asyncio.Event()
        self.delivery=None

    def publish(self, record: dict) -> None:
        self.sequence += 1
        self.events.append((self.sequence, record))
        key = record['engine_id'], record['request_id']
        if key not in self.latest and len(self.latest) >= 20000:
            del self.latest[next(iter(self.latest))]
        self.latest[key] = record
        self.changed.set()

    def cursor(self, sequence: int | None = None) -> str:
        return f'{self.epoch}:{self.sequence if sequence is None else sequence}'

    def head(self) -> dict:
        return dict(epoch=self.epoch, head=self.cursor(), head_sequence=self.sequence)

    def parse_cursor(self, value: str | int | None) -> int:
        if value is None:
            return self.sequence
        text = str(value)
        if ':' in text:
            epoch, text = text.rsplit(':', 1)
            if epoch != self.epoch:
                raise CursorError(409, 'cursor belongs to another process or feed epoch')
        elif text != '0':
            # A nonzero reconnect must carry the epoch that was actually observed.
            try:
                n = int(text)
            except ValueError:
                raise CursorError(400, 'malformed signal cursor') from None
            if n > self.sequence:
                raise CursorError(400, 'signal cursor is ahead of the head')
            raise CursorError(400, 'use the complete epoch:sequence event id')
        try:
            n = int(text)
        except ValueError:
            raise CursorError(400, 'malformed signal cursor') from None
        self.matching(n, None, None)
        return n

    def matching(self, after: int, request_id: str | None, session_id: str | None) -> list:
        if after < 0 or after > self.sequence:
            raise CursorError(400, 'signal cursor must be between zero and the head')
        if self.events and after < self.events[0][0]-1:
            raise CursorError(409, 'signal cursor expired; resume from the reported head')
        return [(n,r) for n,r in self.events if n>after and
                (request_id is None or r['request_id']==request_id or r.get('agent_request_id')==request_id) and
                (session_id is None or r['session_id']==session_id)]


class SignalAccess:
    """Authorize API paths and validate request-signal metadata in POST bodies.

    A pure ASGI middleware: Starlette's BaseHTTPMiddleware (`app.middleware('http')`) would pass every
    streamed response chunk through an extra memory stream. The validated JSON is shared in request
    state; the original body is replayed for applications that read it.
    """

    def __init__(self, app: Any, api_keys: list[str] | None = None):
        self.app, self.api_keys = app, api_keys

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        import secrets
        from fastapi.responses import JSONResponse
        path = scope['path']
        if path.startswith(('/request-signals', '/v1')) and self.api_keys:
            supplied = next((v.decode('latin-1') for k, v in scope['headers'] if k == b'authorization'), '')
            if not any(secrets.compare_digest(supplied, 'Bearer ' + key) for key in self.api_keys):
                return await JSONResponse({'error': 'Unauthorized'}, status_code=401)(scope, receive, send)
        if scope['method'] != 'POST' or not path.startswith(('/v1/', '/inference')):
            return await self.app(scope, receive, send)
        from serving_sim.signals.request_signals import validate_metadata
        from serving_sim.signals.request_signals import METADATA_KEYS
        chunks, message = [], {'more_body': True}
        while message.get('more_body'):
            message = await receive()
            if message['type'] != 'http.request':
                return await self.app(scope, receive, send)      # client gone: the app sees the disconnect
            chunks.append(message.get('body', b''))
        body = b''.join(chunks)
        try:
            data = json.loads(body)
            for key in ('vllm_xargs', 'extra_args'):
                extra = data.get(key) or {}
                for field in (*METADATA_KEYS, 'request_signals'):
                    if field in extra:
                        validate_metadata(extra[field])
            for annotation in (data.get('nvext') or {}).get('annotations', []) or []:
                if annotation.partition(':')[0] in METADATA_KEYS:
                    validate_metadata(annotation.split(':', 1)[1])
        except (ValueError, TypeError, AttributeError) as exc:
            return await JSONResponse({'error': str(exc)}, status_code=400)(scope, receive, send)
        scope.setdefault('state', {})['request_signal_body'] = data
        replayed = False

        async def replay() -> dict:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {'type': 'http.request', 'body': body, 'more_body': False}
        await self.app(scope, replay, send)


def attach_routes(app: Any, api_keys: list[str] | None = None) -> None:
    """Mount simulator observations beside chat on the same authenticated HTTP/TLS listener."""
    from fastapi import HTTPException, Request
    from fastapi.responses import StreamingResponse
    feed=Feed()
    from fastapi.responses import JSONResponse
    @app.exception_handler(SignalHTTPError)
    async def signal_error(request, exc):
        return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
    app.add_middleware(SignalAccess, api_keys=api_keys)


    async def status(request_id: str) -> dict:
        rows=[r for r in feed.latest.values() if request_id in (r['request_id'],r.get('agent_request_id'),r.get('session_id'))]
        if not rows:
            raise SignalHTTPError(404, dict(error='untracked (not proof of completion)', **feed.head()))
        return dict(schema_version=1,request_id=request_id,engines=rows,**feed.head())

    async def events(request: Any, request_id: str | None = None, session_id: str | None = None,
                     after: str | None = None) -> StreamingResponse:
        if request_id is None and session_id is None:
            raise HTTPException(422,'request_id or session_id is required')
        try:
            start=feed.parse_cursor(after)
        except CursorError as exc:
            raise SignalHTTPError(exc.status_code, dict(error=str(exc), **feed.head())) from exc
        async def stream():
            cursor=start
            while not await request.is_disconnected():
                try:
                    rows=feed.matching(cursor,request_id,session_id)
                    head=feed.sequence  # same synchronous snapshot; no await before capturing head
                except CursorError as exc:
                    yield 'event: gap\ndata: '+json.dumps(dict(error=str(exc), **feed.head()))+'\n\n'
                    return
                feed.changed.clear()
                for n,r in rows:
                    yield f'id: {feed.cursor(n)}\nevent: signal\ndata: '+json.dumps(r,allow_nan=False)+'\n\n'
                    if feed.delivery is not None:
                        feed.delivery(r)
                # Skip only nonmatching events included in the captured batch. Events appended
                # while a yield was suspended have larger ids and remain visible next time.
                cursor=head
                if not rows:
                    yield ': keepalive\n\n'
                try:
                    await asyncio.wait_for(feed.changed.wait(), .01)
                except TimeoutError:
                    pass
        return StreamingResponse(stream(),media_type='text/event-stream',headers={'Cache-Control':'no-store'})
    events.__annotations__['request']=Request
    events.__annotations__['return']=StreamingResponse
    app.add_api_route('/request-signals/requests/{request_id}',status,methods=['GET'])
    app.add_api_route('/request-signals/events',events,methods=['GET'])
    return feed
