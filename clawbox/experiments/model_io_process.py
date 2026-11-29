"""One model I/O process; policy signals stay in the owning experiment worker."""
from __future__ import annotations
import asyncio
from concurrent.futures import Future
import json
import multiprocessing as mp
from pathlib import Path
from queue import SimpleQueue
import threading


def _serve(connection, configuration, credential, output, bases, trace_clusters):
    import httpx
    from .model_http_transport import ModelHTTPTransport
    from .serving_sim_diagnostics import Diagnostics
    outgoing = SimpleQueue()
    def send():
        try:
            while (item := outgoing.get()) is not None:
                connection.send(item)
        except (EOFError, OSError):
            connection.close()
    sender = threading.Thread(target=send, daemon=True, name='model-io-send')
    sender.start()

    async def run():
        loop = asyncio.get_running_loop()
        closing = asyncio.Event()
        tasks = {}
        output.mkdir(parents=True, exist_ok=True)
        diagnostics = Diagnostics(output / 'requests.jsonl')
        signals = (output / 'observations.jsonl').open('x', encoding='utf-8')
        async with httpx.AsyncClient(trust_env=False,
                headers={'Authorization': 'Bearer ' + credential} if credential else {},
                timeout=httpx.Timeout(20, read=None),
                limits=httpx.Limits(max_connections=None, max_keepalive_connections=32,
                    keepalive_expiry=float(configuration.get('serving_sim_keepalive_expiry_seconds', 2.)))) as client:
            transport = ModelHTTPTransport(configuration, client, bases, trace_clusters, diagnostics, signals)
            sampler = asyncio.create_task(diagnostics.sample_loop(
                float(configuration.get('serving_sim_diagnostic_interval_seconds', 1.))))
            async def request(args):
                rid = args[1]
                try:
                    value = await transport._read_response(*args)
                    outgoing.put((rid, value, None))
                except BaseException as exc:
                    outgoing.put((rid, None, (type(exc).__name__, str(exc),
                        getattr(exc, 'serving_sim_diagnostic', None))))
                finally:
                    tasks.pop(rid, None)
            def accept(command):
                kind, value = command
                if kind == 'close':
                    closing.set()
                elif kind == 'cancel':
                    transport.cancelled_requests.add(value)
                    if value in tasks: tasks[value].cancel()
                elif kind == 'request':
                    rid = value[1]
                    if rid in tasks or rid in transport.cancelled_requests:
                        outgoing.put((rid, None, ('RuntimeError', 'duplicate or cancelled model request', None)))
                    else:
                        tasks[rid] = asyncio.create_task(request(value))
                else:
                    raise RuntimeError('unknown model I/O command')
            def receive():
                try:
                    while True:
                        command = connection.recv()
                        loop.call_soon_threadsafe(accept, command)
                        if command[0] == 'close': return
                except (EOFError, OSError):
                    loop.call_soon_threadsafe(closing.set)
            threading.Thread(target=receive, daemon=True, name='model-io-receive').start()
            outgoing.put((None, 'ready', None))
            try:
                await closing.wait()
            finally:
                transport.stopping = True
                pending = list(tasks.values())
                for task in pending: task.cancel()
                sampler.cancel()
                await asyncio.gather(*pending, sampler, return_exceptions=True)
                signals.close()
                diagnostics.close()
    try:
        asyncio.run(run())
    finally:
        outgoing.put(None)
        sender.join(2)
        connection.close()


class ModelIOProcess:
    def __init__(self, configuration, credential, output: Path, bases, trace_clusters):
        self.lock = threading.Lock()
        self.pending = {}
        self.error = None
        self.closed = False
        self.outbox = SimpleQueue()
        self.ready = Future()
        self.connection, endpoint = mp.get_context('spawn').Pipe()
        self.process = mp.get_context('spawn').Process(target=_serve,
            args=(endpoint, configuration, credential, output, bases, trace_clusters),
            name='clawbox-model-io', daemon=True)
        self.process.start()
        endpoint.close()
        self.sender = threading.Thread(target=self._send, name='model-io-send', daemon=True)
        self.receiver = threading.Thread(target=self._receive, name='model-io-receive', daemon=True)
        self.sender.start(); self.receiver.start()
        try:
            self.ready.result(20)
        except BaseException:
            self.close()
            raise
        import psutil
        (output / 'process.json').write_text(json.dumps(dict(pid=self.process.pid,
            create_time=psutil.Process(self.process.pid).create_time(), transport='model_http_only'), indent=2))

    def _fail(self):
        with self.lock:
            if not self.closed:
                self.error = RuntimeError('model I/O process disconnected; model requests are not retried')
            error = self.error or RuntimeError('model I/O process closed')
            pending, self.pending = self.pending, {}
            if not self.ready.done(): self.ready.set_exception(error)
        for future in pending.values():
            if future.set_running_or_notify_cancel(): future.set_exception(error)

    def _send(self):
        try:
            while (command := self.outbox.get()) is not None:
                self.connection.send(command)
                if command[0] == 'close': return
        except (EOFError, OSError):
            self._fail()

    def _receive(self):
        try:
            while True:
                rid, value, error = self.connection.recv()
                if rid is None:
                    self.ready.set_result(value)
                    continue
                with self.lock:
                    future = self.pending.pop(rid, None)
                if future is None or not future.set_running_or_notify_cancel(): continue
                if error is None:
                    future.set_result(value)
                else:
                    name, message, diagnostic = error
                    exc = TimeoutError(message) if name == 'TimeoutError' else RuntimeError(f'{name}: {message}')
                    if diagnostic is not None: exc.serving_sim_diagnostic = diagnostic
                    future.set_exception(exc)
        except (EOFError, OSError):
            self._fail()

    def check(self):
        if self.error is not None: raise self.error
        if not self.process.is_alive() and not self.closed:
            self._fail()
            raise self.error

    def submit(self, sid, rid, trace_id, call_id, payload, timeout_s):
        self.check()
        future = Future()
        with self.lock:
            if self.closed: raise RuntimeError('model I/O process closed')
            if rid in self.pending: raise RuntimeError('duplicate in-flight model request')
            self.pending[rid] = future
        self.outbox.put(('request', (sid, rid, trace_id, call_id, payload, timeout_s)))
        return future

    def cancel(self, rid):
        self.outbox.put(('cancel', rid))

    def close(self):
        with self.lock:
            if self.closed: return
            self.closed = True
        self.outbox.put(('close', None))
        self.process.join(5)
        if self.process.is_alive():
            self.process.terminate(); self.process.join(3)
        if self.process.is_alive():
            self.process.kill(); self.process.join(3)
        self.connection.close()
        self.outbox.put(None)
        self.sender.join(2); self.receiver.join(2)
        self._fail()
        if self.process.is_alive(): raise RuntimeError('model I/O process cleanup failed')
