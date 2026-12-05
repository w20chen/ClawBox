"""Validated model HTTP transport, independent of policy signal callbacks."""
from __future__ import annotations
import asyncio
import json
import time
from clawbox.replay.process_sessions import rebind_process_sessions
from .serving_sim_diagnostics import exception_record

class _Message:
    """Retain output text once, not one JSON envelope per simulated token."""

    def __init__(self):
        self.text = {}
        self.tools = {}
        self.role = 'assistant'

    def append(self, delta):
        self.role = delta.get('role', self.role)
        for key in ('content', 'reasoning', 'reasoning_content'):
            value = delta.get(key)
            if value is not None:
                if not isinstance(value, str):
                    raise RuntimeError(f'simulator {key} delta must be text')
                self.text.setdefault(key, []).append(value)
        for item in delta.get('tool_calls') or []:
            target = self.tools.setdefault(item['index'], dict(id=[], type='function', name=[], arguments=[]))
            if item.get('id'):
                target['id'].append(item['id'])
            if item.get('type'):
                target['type'] = item['type']
            for key, value in (item.get('function') or {}).items():
                if key in ('name', 'arguments') and value is not None:
                    target[key].append(value)

    def value(self):
        result = dict(role=self.role, **{k: ''.join(v) for k, v in self.text.items()})
        if self.tools:
            result['tool_calls'] = [dict(index=i, id=''.join(t['id']), type=t['type'],
                function=dict(name=''.join(t['name']), arguments=''.join(t['arguments'])))
                for i, t in sorted(self.tools.items())]
        return result


async def sse_events(response):
    data, event, identity = [], "message", ""
    yield_after = time.monotonic() + .005
    async for line in response.aiter_lines():
        if not line:
            if data:
                yield event, identity, "\n".join(data)
                # An async iterator can return every buffered line without
                # suspending. Include the consumer's callback/parse time in
                # this budget so a busy signal feed cannot starve model socket
                # connects, reads, cancellation and the other cluster feeds.
                if time.monotonic() >= yield_after:
                    await asyncio.sleep(0)
                    yield_after = time.monotonic() + .005
            data, event, identity = [], "message", ""
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("id:"):
            identity = line[3:].strip()
    if data:
        raise RuntimeError("simulator SSE ended in an incomplete event")


class ModelHTTPTransport:
    def __init__(self, configuration, client, bases, trace_clusters, diagnostics, signal_log):
        self.configuration, self.client = configuration, client
        self.bases, self.trace_clusters = bases, trace_clusters
        self.diagnostics, self.signal_log = diagnostics, signal_log
        self.error = None
        self.stopping = False
        self.cancelled_requests = set()

    def check(self):
        if self.error is not None:
            raise RuntimeError('model HTTP transport failed') from self.error

    async def _read_response(self, sid, rid, trace_id, call_id, payload, timeout_s):
        expected = dict(trace_id=trace_id, call_id=call_id)
        cluster_id = self.trace_clusters.get(trace_id)
        if cluster_id is None:
            raise RuntimeError(f"serving_sim trace has no cluster assignment: {trace_id}")
        base = self.bases[cluster_id]
        forwarded = {**payload, "stream": True, "session_id": sid, "request_id": rid,
                     "replay": expected, "model": self.configuration["model"]}
        message, finished, done, first = _Message(), False, False, None
        mapping = None
        diagnostic = dict(session_id=sid, request_id=rid, trace_id=trace_id, call_id=call_id,
                          cluster_id=cluster_id,
                          stage='submit', times={'submit': time.time()})
        self.diagnostics.write('request_submitted', **diagnostic)
        def stage(name):
            diagnostic['stage'] = name
            diagnostic['times'][name] = time.time()
        try:
            async with asyncio.timeout(timeout_s):
                async with self.client.stream("POST", base + "/v1/chat/completions", json=forwarded) as response:
                    stage('response_headers')
                    diagnostic['http_status'] = response.status_code
                    if response.status_code != 200:
                        raise RuntimeError(f"serving_sim rejected model request with HTTP {response.status_code}; no automatic reexecution")
                    if "text/event-stream" not in response.headers.get("content-type", ""):
                        raise RuntimeError("serving_sim did not return SSE")
                    async for kind, _, data in sse_events(response):
                        if 'first_sse' not in diagnostic['times']:
                            stage('first_sse')
                        if data == "[DONE]":
                            done = True
                            stage('done')
                            break
                        chunk = json.loads(data)
                        if kind == 'clawbox':
                            if (mapping is not None or chunk.get('protocol') != 4
                                    or chunk.get('session_id') != sid or chunk.get('request_id') != rid
                                    or chunk.get('replay') != expected):
                                raise RuntimeError('simulator adapter identity metadata mismatch')
                            mapping = chunk.get('process_sessions')
                            if not isinstance(mapping, dict) or any(
                                not isinstance(key, str) or not isinstance(value, dict)
                                or any(not isinstance(value.get(k), str) for k in ('session_id', 'pid', 'recorded_pid'))
                                for key, value in mapping.items()):
                                raise RuntimeError('simulator adapter process mapping is invalid')
                            continue
                        if chunk.get("error") is not None:
                            raise RuntimeError("serving_sim returned an error event")
                        if chunk.get("id") != rid:
                            raise RuntimeError("simulator response request identity mismatch")
                        if "replay" in chunk:
                            replay = chunk["replay"]
                            if (chunk.get("session_id") != sid or chunk.get("request_id") != rid
                                    or any(replay.get(k) != v for k, v in expected.items())):
                                raise RuntimeError("simulator response replay binding mismatch")
                        choices = chunk.get("choices")
                        if not isinstance(choices, list) or len(choices) != 1:
                            raise RuntimeError("simulator response requires one choice")
                        reason = choices[0].get("finish_reason")
                        if reason is not None:
                            if "replay" not in chunk:
                                raise RuntimeError("simulator terminal output lacks replay identity")
                            if reason not in {"stop", "tool_calls", "length", "content_filter", "function_call"}:
                                raise RuntimeError("simulator response has an invalid finish reason")
                            finished = True
                            stage('terminal')
                        elif first is None:
                            if "replay" not in chunk:
                                raise RuntimeError("simulator first output lacks replay identity")
                            first = dict(received_unix_s=time.time(), virtual_s=chunk.get("t"))
                        message.append(choices[0].get('delta') or {})
                    if not done or not finished:
                        raise RuntimeError("simulator output ended without a successful terminal response and DONE")
                    if mapping is None:
                        raise RuntimeError('simulator output lacks ClawBox identity metadata')
            self.check()
            self.signal_log.write(json.dumps(dict(event="chat_complete", session_id=sid, request_id=rid,
                cluster_id=cluster_id,
                first_output=first, received_unix_s=time.time(), replay=expected,
                finish_virtual_s=chunk.get("t"), usage=chunk.get("usage"),
                finish_reason=chunk["choices"][0]["finish_reason"])) + "\n")
            # Guests already wait for the completed response in the host gateway.
            # Compact only the delivered representation; GPU pacing and signals
            # continue to be consumed at their original times.
            chunk['choices'][0]['delta'] = rebind_process_sessions(message.value(), mapping)
            self.diagnostics.write('request_completed', **diagnostic)
            return 200, "text/event-stream", ('data: ' + json.dumps(chunk, ensure_ascii=False)
                + '\n\ndata: [DONE]\n\n').encode()
        except BaseException as exc:
            diagnostic['error'] = exception_record(exc)
            diagnostic['cancelled'] = isinstance(exc, asyncio.CancelledError)
            if diagnostic['cancelled']:
                diagnostic['cancellation_reason'] = ('observation_failure' if self.error else
                    'session_cleanup' if rid in self.cancelled_requests else
                    'client_close' if self.stopping else 'caller_cancelled')
            self.diagnostics.write('request_failed', **diagnostic)
            exc.serving_sim_diagnostic = diagnostic
            if isinstance(exc, TimeoutError):
                error = TimeoutError('serving_sim model request timed out; GPU stream cancelled')
                error.serving_sim_diagnostic = diagnostic
                raise error from exc
            raise
