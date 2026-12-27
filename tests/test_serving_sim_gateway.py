"""Real local HTTP/SSE checks; no native simulator or VM dependencies."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from queue import Empty, Queue
import select
import socket
from threading import Event, Lock, Thread
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from trace_fixtures import llm_spans, write_spans
from test_gpu_policy import forecast

from clawbox.experiments.model_gateway import SessionGatewayState, ManagedModelGateway
from clawbox.experiments.policy import PolicyCoordinator, PolicyEventExecutor
from clawbox.experiments.serving_sim_client import (
    ServingSimClient, assign_trace_clusters, serving_sim_bases,
)
from clawbox.experiments.spec import PolicySpec
from clawbox.experiments.model_wait import ModelWait
from clawbox.experiments.session_binding import SessionResources
from clawbox.integrations.serving_sim_source import (
    SERVING_SIM_REVISION, SERVING_SIM_UPSTREAM_REVISION,
)


@contextmanager
def simulator(mode="success", *, clock_offset_s=0., info_override=None):
    state = SimpleNamespace(mode=mode, posts=[], scheduler_signals=[], signals=Queue(), started=Event(),
                            disconnected=Event(), finish=Event(), stop=Event(),
                            scheduler_latest={}, scheduler_ack_dropped=False)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def send_headers(self, content_type, length=None, status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Connection", "close")
            if length is not None:
                self.send_header("Content-Length", str(length))
            self.end_headers()
            self.wfile.flush()

        def emit(self, data):
            self.wfile.write(("data: " + json.dumps(data) + "\n\n").encode())
            self.wfile.flush()

        def do_GET(self):
            if self.path == "/v1/clawbox/simulator/info":
                now = time.time() + clock_offset_s
                body = json.dumps({"ready": True,
                    "clock": {"v0": 0., "k": 1, "wall_epoch0": now},
                    "adapter_protocol": 4,
                    "simulator_asset_revision": SERVING_SIM_REVISION,
                    "simulator_upstream_revision": SERVING_SIM_UPSTREAM_REVISION,
                    "scheduling_policy": "native",
                    "scheduler_collaboration": {"protocol": 1, "path": "/v1/scheduler/signals"},
                    "response_forecast": dict(protocol=2, interval_seconds=.5, window_seconds=5., validity_seconds=2., target="native_response_ready", output_length_source="completed_responses"),
                    "prompt_source": "actual",
                    "traces": {"trace": {"model_calls": 1,
                        "missing_reasoning_calls": int(state.mode == "no_reasoning")}},
                    "accepted_requests": 0, "catalog_digest": "catalog",
                    "service_id": "epoch", "server_wall_time": now,
                    "server_virtual_time": 0.0,
                    "signals": {"head": "epoch:0"},
                    **(info_override or {})}).encode()
                self.send_headers("application/json", len(body))
                self.wfile.write(body)
                return
            assert self.path.startswith("/request-signals/clawbox/events?")
            self.send_headers("text/event-stream")
            try:
                while not state.stop.is_set():
                    try:
                        kind, identity, record = state.signals.get(timeout=.05)
                    except Empty:
                        self.wfile.write(b": keepalive\n\n")
                    else:
                        self.wfile.write((f"event: {kind}\nid: {identity}\ndata: "
                                          + json.dumps(record) + "\n\n").encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionError):
                pass

        def do_POST(self):
            try:
                self.respond()
            except (BrokenPipeError, ConnectionError):
                # Cancellation may close the socket before the first SSE write.
                state.disconnected.set()

        def respond(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/scheduler/signals":
                state.scheduler_signals.append(body)
                if state.mode == 'scheduler_delay':
                    time.sleep(.25)
                terminal = body['event'] in {'program.finished', 'program.cancelled'}
                terminal_attempts = sum(
                    row['event'] in {'program.finished', 'program.cancelled'}
                    for row in state.scheduler_signals
                )
                if (state.mode == 'terminal_clock_conflict' and terminal
                        and terminal_attempts == 1):
                    result = json.dumps({
                        'detail': 'observed_at is ahead of the GPU service clock',
                    }).encode()
                    self.send_headers("application/json", len(result), status=409)
                    self.wfile.write(result)
                    return
                if state.mode == 'terminal_stale_conflict' and terminal:
                    result = json.dumps({'detail': 'stale revision 2; latest is 3'}).encode()
                    self.send_headers("application/json", len(result), status=409)
                    self.wfile.write(result)
                    return
                if state.mode == 'scheduler_ack_lost':
                    previous = state.scheduler_latest.get(body['program_id'])
                    if (previous is not None
                            and body['revision'] == previous['revision']
                            and body != previous):
                        result = json.dumps({'detail':
                            f"revision {body['revision']} already exists with different contents; "
                            f"latest is {previous['revision']}"}).encode()
                        self.send_headers("application/json", len(result), status=409)
                        self.wfile.write(result)
                        return
                    state.scheduler_latest[body['program_id']] = dict(body)
                    if not terminal and not state.scheduler_ack_dropped:
                        state.scheduler_ack_dropped = True
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.connection.close()
                        return
                result = json.dumps({"accepted": True, "duplicate": False,
                    "program_id": body["program_id"], "revision": body["revision"]}).encode()
                self.send_headers("application/json", len(result))
                self.wfile.write(result)
                return
            assert self.path == "/v1/chat/completions"
            state.posts.append(body)
            state.started.set()
            if state.mode == 'before_headers':
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.send_headers("text/event-stream")
            if state.mode == "error":
                self.emit({"error": "synthetic failure"})
                return
            binding = dict(id=body["request_id"], request_id=body["request_id"],
                           session_id=body["session_id"], replay=body["replay"], t=1.)
            if state.mode == "wrong_binding":
                binding["replay"] = {"trace_id": "different", "call_id": 0}
            self.wfile.write(('event: clawbox\ndata: ' + json.dumps(dict(protocol=4,
                session_id=body['session_id'], request_id=body['request_id'],
                replay=body['replay'], process_sessions={})) + '\n\n').encode())
            self.emit({**binding, "choices": [{"index": 0,
                "delta": {"content": "actual GPU output"}, "finish_reason": None}]})
            if state.mode == "truncated":
                return
            if state.mode == "incomplete_event":
                self.wfile.write(b'data: {"partial":')
                self.wfile.flush()
                return
            signal_fields = (dict(event="first_token") if state.mode == "no_reasoning"
                             else dict(event="think_end", source="trace"))
            state.signals.put(("signal", "epoch:1", dict(
                **signal_fields, role="A", engine_id="card-0",
                session_id=body["session_id"], request_id=body["request_id"],
                wall_t=time.time() + clock_offset_s, t=1.)))
            try:
                while not state.finish.wait(.01) and not state.stop.is_set():
                    readable, _, _ = select.select([self.connection], [], [], 0)
                    if readable and not self.connection.recv(1, socket.MSG_PEEK):
                        state.disconnected.set()
                        return
                if state.stop.is_set():
                    return
                self.emit({**binding, "choices": [{"index": 0, "delta": {},
                                                    "finish_reason": "stop"}]})
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionError):
                state.disconnected.set()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}/v1"
    try:
        yield state
    finally:
        state.stop.set()
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.fixture
def client_factory(monkeypatch, tmp_path):
    def make(server, *, model_process=False):
        monkeypatch.setattr("clawbox.experiments.serving_sim_inputs.load_serving_sim_manifest",
                            lambda *_args, **_kwargs: {"catalog": {"catalog_digest": "catalog"},
                                "cases": [dict(case_id='case', trace_id='trace', model_calls=1,
                                               missing_reasoning_calls=int(server.mode == "no_reasoning"))]})
        return ServingSimClient({"base_url": server.url, "model": "test-model",
            "serving_sim_model_io_process": model_process,
            "serving_sim_catalog_manifest": str(tmp_path / "manifest.json"),
            "serving_sim_launch": dict(venv='/venv',
                trace_catalog='/catalog.json', cpu_affinity=[0], cores=1,
                topology='8A')}, "", tmp_path / "client")

    return make


def complete(client, callback=None, timeout=3):
    return client.complete(session_id="session", request_id="request", trace_id="trace",
        call_id=0, payload={"messages": [{"role": "user", "content": "real prompt"}],
                            "tools": [{"type": "function", "function": {"name": "exec"}}]},
        on_signal=callback, timeout_s=timeout)


def test_managed_cluster_urls_use_consecutive_ports():
    assert serving_sim_bases({
        'base_url': 'http://127.0.0.1:18096/v1',
        'serving_sim_launch': {'cluster_count': 3},
    }) == [
        'http://127.0.0.1:18096',
        'http://127.0.0.1:18097',
        'http://127.0.0.1:18098',
    ]


def test_unique_traces_are_sticky_and_balanced_in_case_order():
    bindings = {
        'case-d': {'trace_id': 'trace-shared'},
        'case-b': {'trace_id': 'trace-b'},
        'case-a': {'trace_id': 'trace-shared'},
        'case-c': {'trace_id': 'trace-c'},
    }
    assert assign_trace_clusters(bindings, 2) == {
        'trace-shared': 0,
        'trace-b': 1,
        'trace-c': 0,
    }


def test_scheduler_collaboration_signals_are_ordered_and_routed(client_factory):
    with simulator() as server, client_factory(server) as client:
        first = client.scheduler_signal(
            trace_id='trace', program_id='session', event='turn.started', turn_id=1,
        )
        second = client.scheduler_signal(
            trace_id='trace', program_id='session', event='tool.started',
            turn_id=1, tool_call_id=1, tool_names=['exec'],
        )
    assert [first['revision'], second['revision']] == [1, 2]
    assert [row['revision'] for row in server.scheduler_signals] == [1, 2]
    assert server.scheduler_signals[0]['program_id'] == 'session'
    assert server.scheduler_signals[1]['tool_names'] == ['exec']
    assert all(row['observed_at'] >= 0 for row in server.scheduler_signals)


def test_parallel_scheduler_senders_keep_revisions_per_program_and_close(client_factory):
    with simulator() as server, client_factory(server) as client:
        pools = client.scheduler_clients
        assert len(set(pools)) > 1
        pending = [client.submit_scheduler_signal(
            trace_id='trace', program_id=f'session-{i}', event='tool.finished',
            turn_id=1, tool_call_id=step,
        ) for step in (1, 2) for i in range(12)]
        assert [f.result(8)['revision'] for f in pending] == [1]*12 + [2]*12
    assert all(pool.is_closed for pool in pools)
    for i in range(12):
        assert [row['revision'] for row in server.scheduler_signals
                if row['program_id'] == f'session-{i}'] == [1, 2]


def test_progress_preserves_both_deadlines_on_wire(client_factory):
    with simulator() as server, client_factory(server) as client:
        client.scheduler_signal(
            trace_id='trace', program_id='session', event='tool.progress',
            turn_id=1, tool_call_id=2, tool_names=['exec'],
            remaining_s=30., valid_for_s=10., max_delivery_s=2.,
        )
    message, = server.scheduler_signals
    assert message['valid_for_s'] == 10. and message['max_delivery_s'] == 2.


def test_scheduler_signal_submission_does_not_block_producer(client_factory):
    with simulator(mode='scheduler_delay') as server, client_factory(server) as client:
        started = time.monotonic()
        future = client.submit_scheduler_signal(
            trace_id='trace', program_id='session', event='tool.finished',
            turn_id=1, tool_call_id=1,
        )
        assert time.monotonic() - started < .1
        result = future.result(2)
        assert result['accepted'] is True
        timing = result['client_timing']
        assert timing['loop_queue_seconds'] >= 0
        assert timing['program_lock_wait_seconds'] >= 0
        assert timing['http_seconds'] >= .2


def test_gpu_signal_reader_and_scheduler_sender_do_not_wait_for_policy_callback(
        client_factory):
    callback_started = Event()
    callback_release = Event()
    second_callback = Event()
    records = []

    def callback(record):
        records.append(record)
        if len(records) == 1:
            callback_started.set()
            assert callback_release.wait(2)
        else:
            second_callback.set()

    with simulator() as server, client_factory(server) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(complete, client, callback)
            try:
                assert callback_started.wait(2)
                server.signals.put(("signal", "epoch:2", dict(
                    event="response_forecast", role="A", engine_id="card-0",
                    session_id="session", request_id="request",
                    wall_t=time.time(), t=1., phase="decode",
                    remaining_s=.5, valid_for_s=2.,
                )))
                async def wait_until_reader_enqueues_second_signal():
                    for _ in range(100):
                        if client._signal_queue("session").qsize() >= 1:
                            return
                        await asyncio.sleep(.01)
                    raise TimeoutError('GPU signal reader did not enqueue the second signal')

                asyncio.run_coroutine_threadsafe(
                    wait_until_reader_enqueues_second_signal(), client.loop,
                ).result(2)
                # A different session can consume its prediction before the
                # first session unblocks, even on the same simulator cluster.
                other_done = Event()
                other = client._signal_queue("other")
                assert other is not client._signal_queue("session")
                other.put((dict(session_id="other", signal_age_seconds=0.),
                           ("other", lambda _: other_done.set()), time.monotonic()))
                assert other_done.wait(1)
                sent_before = time.monotonic()
                result = client.submit_scheduler_signal(
                    trace_id='trace', program_id='session', event='tool.finished',
                    turn_id=1, tool_call_id=1, tool_names=['exec'],
                ).result(1)
                assert result['accepted'] is True
                assert time.monotonic() - sent_before < .5
                # Keep the callback blocked across coarse monotonic clock ticks.
                time.sleep(.04)
                callback_release_wall = time.time()
            finally:
                callback_release.set()
                server.finish.set()
            pending.result(timeout=2)
            assert second_callback.wait(2)
    assert len(records) == 2
    assert records[1]['received_unix_s'] <= callback_release_wall
    second = records[1]
    assert second['callback_queue_seconds'] > 0
    assert second['signal_age_seconds'] == pytest.approx(
        second['transport_age_seconds'] + second['callback_queue_seconds'])


def test_policy_callback_failure_cancels_pending_gpu_work(client_factory):
    def fail(_):
        raise ValueError("policy callback failed")

    with simulator() as server, client_factory(server) as client:
        try:
            with pytest.raises(RuntimeError, match="policy callback failed"):
                complete(client, fail)
        finally:
            server.finish.set()


@pytest.mark.parametrize('ttl,limit', [(.05, None), (10., .05)])
def test_expired_queued_forecast_is_not_retimestamped(client_factory, ttl, limit):
    with simulator(mode='scheduler_delay') as server, client_factory(server) as client:
        first = client.submit_scheduler_signal(
            trace_id='trace', program_id='session', event='tool.finished',
            turn_id=1, tool_call_id=1,
        )
        stale = client.submit_scheduler_signal(
            trace_id='trace', program_id='session', event='tool.progress',
            turn_id=1, tool_call_id=2, remaining_s=20., valid_for_s=ttl, max_delivery_s=limit,
        )
        assert first.result(2)['accepted'] is True
        result = stale.result(2)
        assert result['accepted'] is False
        assert result['reason'] == 'expired_before_send'
        assert result['client_timing']['program_lock_wait_seconds'] >= .2
        assert result['client_timing']['http_seconds'] == 0
    assert [row['event'] for row in server.scheduler_signals] == ['tool.finished']


def test_scheduler_signal_uses_conservative_clock_alignment(client_factory):
    with simulator() as server, client_factory(server) as client:
        client.clock_monotonic_anchors_s[0] = time.monotonic()
        client.clock_virtual_lower_bounds_s[0] = 10.
        client.scheduler_signal(
            trace_id='trace', program_id='session', event='turn.started', turn_id=1,
        )
    observed = server.scheduler_signals[0]['observed_at']
    assert 10. <= observed <= 10.1


def test_scheduler_signal_clock_alignment_ignores_wall_clock_jump(
        client_factory, monkeypatch):
    with simulator() as server, client_factory(server) as client:
        client.clock_monotonic_anchors_s[0] = time.monotonic()
        client.clock_virtual_lower_bounds_s[0] = 10.
        jumped_wall_time = time.time() + 3600.
        monkeypatch.setattr(
            'clawbox.experiments.serving_sim_client.time.time',
            lambda: jumped_wall_time,
        )
        client.scheduler_signal(
            trace_id='trace', program_id='session', event='program.cancelled',
            completed=False,
        )
    observed = server.scheduler_signals[0]['observed_at']
    assert 10. <= observed <= 10.1


def test_terminal_signal_retries_only_clock_conflict_with_acknowledged_time(client_factory):
    with simulator(mode='terminal_clock_conflict') as server, client_factory(server) as client:
        client.clock_monotonic_anchors_s[0] = time.monotonic()
        client.clock_virtual_lower_bounds_s[0] = 10.
        first = client.scheduler_signal(
            trace_id='trace', program_id='session', event='turn.started', turn_id=1,
        )
        client.clock_virtual_lower_bounds_s[0] = 20.
        terminal = client.scheduler_signal(
            trace_id='trace', program_id='session', event='program.cancelled',
            completed=False,
        )
    assert first['revision'] == 1 and terminal['revision'] == 2
    assert [row['revision'] for row in server.scheduler_signals] == [1, 2, 2]
    assert server.scheduler_signals[1]['observed_at'] >= 20.
    assert server.scheduler_signals[2]['observed_at'] == server.scheduler_signals[0]['observed_at']


def test_terminal_signal_does_not_swallow_other_conflicts(client_factory):
    with simulator(mode='terminal_stale_conflict') as server, client_factory(server) as client:
        with pytest.raises(httpx.HTTPStatusError) as error:
            client.scheduler_signal(
                trace_id='trace', program_id='session', event='program.cancelled',
                completed=False,
            )
    assert getattr(error.value, 'response', None).status_code == 409
    assert len(server.scheduler_signals) == 1


def test_scheduler_signal_retries_idempotently_after_ack_is_lost(client_factory):
    with simulator(mode='scheduler_ack_lost') as server, client_factory(server) as client:
        first = client.scheduler_signal(
            trace_id='trace', program_id='session', event='turn.started', turn_id=1,
        )
        terminal = client.scheduler_signal(
            trace_id='trace', program_id='session', event='program.cancelled',
            completed=False,
        )
    assert first['revision'] == 1 and terminal['revision'] == 2
    assert [row['revision'] for row in server.scheduler_signals] == [1, 1, 2]
    assert [row['event'] for row in server.scheduler_signals] == [
        'turn.started', 'turn.started', 'program.cancelled',
    ]
    records = [json.loads(line) for line in
               (client.output / 'observations.jsonl').read_text().splitlines()]
    assert records[-2]['transport_retry']['revision'] == 1
    assert records[-2]['transport_retry']['error_type'] == 'RemoteProtocolError'


@pytest.mark.parametrize("count", [None, True, 1])
def test_service_must_explicitly_confirm_no_previous_requests(client_factory, count):
    with simulator(info_override={"accepted_requests": count}) as server:
        with pytest.raises(ValueError, match="restart"):
            with client_factory(server):
                pass
        assert not server.posts


@pytest.mark.parametrize('source', ['trace', None])
def test_service_must_use_actual_agent_prompts(client_factory, source):
    with simulator(info_override={'prompt_source': source}) as server:
        with pytest.raises(ValueError, match='actual Agent prompts'):
            with client_factory(server):
                pass
        assert not server.posts


@pytest.mark.parametrize('override,reason', [
    ({'adapter_protocol': 3}, 'protocol 4'),
    ({'collaboration_stats': {'config': {'return_cache': {'budget_mib': 4096}}}},
     'return_cache differs'),
    ({'response_forecast': {}}, 'forecast configuration differs'),
    ({'response_forecast': dict(protocol=1, interval_seconds=.5, window_seconds=5.,
                               validity_seconds=2., target='native_response_ready',
                               output_length_source='recorded_current_call')},
     'forecast configuration differs'),
])
def test_forecast_contract_is_checked_before_submission(client_factory, override, reason):
    with simulator(info_override=override) as server:
        with pytest.raises(ValueError, match=reason):
            with client_factory(server):
                pass
        assert not server.posts


def test_expected_topology_is_checked_before_model_submission(client_factory):
    with simulator(info_override={"topology_digest": "actual"}) as server:
        client = client_factory(server)
        client.configuration["serving_sim_topology_digest"] = "different"
        with pytest.raises(ValueError, match="topology differs"):
            with client:
                pass
        assert not server.posts


@pytest.mark.parametrize('compact', [False, True])
def test_host_observes_think_end_while_response_stream_is_still_running(client_factory, compact):
    observed, records = Event(), []

    def callback(record):
        records.append(record)
        observed.set()

    with simulator() as server, client_factory(server) as client:
        client.compact_diagnostics = compact
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(complete, client, callback)
            try:
                assert observed.wait(2)
                assert not pending.done()
                assert records[0]["event"] == "think_end"
                assert records[0]["source"] == "trace"
                assert records[0]["signal_sequence"] == 1
                assert server.posts[0]["messages"][0]["content"] == "real prompt"
                assert server.posts[0]["tools"][0]["function"]["name"] == "exec"
                assert server.posts[0]["replay"] == {"trace_id": "trace", "call_id": 0}
                assert server.posts[0]["scheduler"] == {
                    "protocol": 1, "program_id": "session", "turn_id": 1,
                    "tool_names": [],
                }
            finally:
                server.finish.set()
            status, content_type, body = pending.result(timeout=2)
            assert status == 200 and content_type == "text/event-stream"
            assert b"actual GPU output" in body
            assert body.endswith(b"data: [DONE]\n\n")


def test_missing_reasoning_completes_without_think_end_or_cpu_trace(client_factory):
    observed, records = Event(), []

    def callback(record):
        records.append(record)
        observed.set()

    with simulator("no_reasoning") as server, client_factory(server) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(complete, client, callback)
            try:
                assert observed.wait(2)
                assert [r["event"] for r in records] == ["first_token"]
                assert not pending.done()
            finally:
                server.finish.set()
            status, _, body = pending.result(timeout=2)
            assert status == 200
            assert b"actual GPU output" in body
            assert len(server.posts) == 1


def test_policy_can_suppress_redundant_signal_timestamp_records(client_factory):
    observed = Event()

    def callback(record):
        record["_clawbox_log_signal"] = False
        observed.set()

    with simulator() as server, client_factory(server) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(complete, client, callback)
            try:
                assert observed.wait(2)
            finally:
                server.finish.set()
            pending.result(timeout=2)
        output = client.output

    rows = [json.loads(line) for line in (output / "observations.jsonl").read_text().splitlines()]
    assert [row["event"] for row in rows] == ["chat_complete"]


@pytest.mark.parametrize("clock_offset_s", [-120., 120.])
def test_gpu_signal_age_uses_measured_host_clock_offset(client_factory, clock_offset_s):
    observed, records = Event(), []

    def callback(record):
        records.append(record)
        observed.set()

    with simulator(clock_offset_s=clock_offset_s) as server, client_factory(server) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(complete, client, callback)
            try:
                assert observed.wait(2)
                assert abs(client.clock_offset_s + clock_offset_s) < 1
                assert 0 <= records[0]["signal_age_seconds"] < 1
                assert client.info["client_clock_alignment"]["uncertainty_s"] >= 0
            finally:
                server.finish.set()
            pending.result(timeout=2)


@pytest.mark.parametrize("mode, error", [
    ("error", "error event"), ("truncated", "terminal response and DONE"),
    ("incomplete_event", "incomplete event"), ("wrong_binding", "replay binding mismatch"),
])
def test_http_200_does_not_mask_failed_or_truncated_gpu_output(client_factory, mode, error):
    with simulator(mode) as server, client_factory(server) as client:
        with pytest.raises(RuntimeError, match=error):
            complete(client)
        assert len(server.posts) == 1
        failure = json.loads((client.output / 'requests.jsonl').read_text().splitlines()[-1])
        assert failure['event'] == 'request_failed'
        assert failure['http_status'] == 200 and failure['stage'] == 'first_sse'
        assert failure['error']['chain'] and failure['error']['traceback']


def test_failure_before_headers_is_distinguished_and_never_resubmitted(client_factory):
    with simulator('before_headers') as server, client_factory(server) as client:
        with pytest.raises(Exception) as caught:
            complete(client)
        detail = caught.value.serving_sim_diagnostic
        assert detail['stage'] == 'submit'
        assert 'response_headers' not in detail['times']
        assert len(server.posts) == 1
        assert len(detail['error']['chain']) >= 2
        assert 'real prompt' not in json.dumps(detail)


def test_timeout_closes_the_real_upstream_http_stream(client_factory):
    with simulator() as server, client_factory(server) as client:
        with pytest.raises(TimeoutError, match="timed out"):
            complete(client, timeout=.15)
        assert server.started.is_set()
        assert server.disconnected.wait(2)
        assert len(server.posts) == 1


def test_explicit_cancel_closes_the_real_upstream_http_stream(client_factory):
    with simulator() as server, client_factory(server) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(complete, client)
            assert server.started.wait(2)
            client.cancel("request")
            with pytest.raises(RuntimeError, match="cancelled"):
                pending.result(timeout=2)
            assert server.disconnected.wait(2)


def test_signal_history_gap_fails_the_arm_and_cancels_pending_gpu_work(client_factory):
    with simulator() as server, client_factory(server) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(complete, client)
            assert server.started.wait(2)
            server.signals.put(("gap", "epoch:2", {"error": "expired"}))
            with pytest.raises(RuntimeError, match="observation failed.*gap"):
                pending.result(timeout=2)
            assert server.disconnected.wait(2)
            with pytest.raises(RuntimeError, match="observation failed"):
                client.check()


def session_state(tmp_path, client, on_signal=None):
    return SessionGatewayState(session_id="session", token="token", store_path=tmp_path / "gateway.json",
        mode="serving_sim", trace=None, time_scale=1, upstream_base_url=None,
        upstream_api_key=None, upstream_model=None, request_timeout_s=3,
        serving_sim=client, serving_sim_trace_id="trace", serving_sim_model_calls=1,
        on_model_signal=on_signal)


def test_policy_start_failure_wakes_retries_and_never_submits_gpu(client_factory, tmp_path):
    entered, release = Event(), Event()
    def fail(event):
        entered.set()
        assert release.wait(2)
        raise ValueError('waiting registration failed')
    with simulator() as server, client_factory(server) as client:
        state = session_state(tmp_path, client)
        state.gateway.on_request_started = fail
        payload = dict(messages=[], stream=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(state.complete_http, payload, logical_request_id='same')
            assert entered.wait(2)
            retry = pool.submit(state.complete_http, payload, logical_request_id='same')
            release.set()
            for pending in (first, retry):
                with pytest.raises(RuntimeError, match='policy failed'):
                    pending.result(2)
        assert not server.posts
        assert not state.replay_completeness()['complete']
        records = state.records()
        assert len(records) == 1 and records[0]['ready'] and records[0]['error']


def test_compact_stream_assembles_fragmented_tools_and_reasoning():
    from clawbox.experiments.model_http_transport import _Message
    message = _Message()
    message.append(dict(role='assistant', reasoning_content='think', tool_calls=[dict(index=0,
        id='call', type='function', function=dict(name='process', arguments=''))]))
    arguments = '{"sessionId":"recorded-handle"}'
    for character in arguments:
        message.append(dict(tool_calls=[dict(index=0, function=dict(arguments=character))]))
    message.append(dict(content='done'))
    assert message.value() == dict(role='assistant', content='done', reasoning_content='think',
        tool_calls=[dict(index=0, id='call', type='function', function=dict(name='process', arguments=arguments))])


def test_managed_http_gateway_serves_gpu_without_cpu_trace(client_factory, tmp_path):
    import httpx
    with simulator() as server, client_factory(server) as client, ManagedModelGateway(
        advertise_host='127.0.0.1', advertised_port=0, bind_host='127.0.0.1', bind_port=0,
    ) as gateway:
        state = gateway.register(session_id='session', store_path=tmp_path / 'managed.json',
            mode='serving_sim', trace=None, serving_sim=client, serving_sim_trace_id='trace',
            serving_sim_model_calls=1, serving_sim_allow_background=True)
        server.finish.set()
        with httpx.Client(trust_env=False) as http:
            response = http.post(gateway.url + '/chat/completions',
                headers={'Authorization': 'Bearer ' + state.token, 'X-ClawBox-Request-ID': 'request-0'},
                json=dict(messages=[], stream=True))
        assert response.status_code == 200, response.text
        assert 'actual GPU output' in response.text
        assert state.drain(2)
        assert state.replay_completeness()['complete']
        assert state.gateway.actions == []
        assert state.gateway.serving_sim_allow_background is True
        assert len(server.posts) == 1


def test_checkpoint_reconnect_and_post_delivery_retry_share_one_gpu_execution(client_factory, tmp_path):
    observed = Event()
    with simulator() as server, client_factory(server) as client:
        state = session_state(tmp_path, client, lambda _record: observed.set())
        payload = {"messages": [], "stream": True}
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(state.complete_http, payload, logical_request_id="logical-1")
            try:
                assert observed.wait(2)
                generation = state.delivery_generation()
                state.invalidate_pending_delivery()
                assert not state.may_deliver(generation)
                retry = pool.submit(state.complete_http, payload, logical_request_id="logical-1")
                assert not server.disconnected.is_set()
            finally:
                server.finish.set()
            original = first.result(timeout=2)
            assert retry.result(timeout=2) == original
        state.mark_delivery(original[3], delivered=True)
        assert state.complete_http(payload, logical_request_id="logical-1") == original
        assert len(server.posts) == 1
        assert state.gateway.logical_model_steps() == 1
        record = state.records()[0]
        assert record["production_attempts"] == 1
        assert record["http_attempts"] == 3
        assert b"actual GPU output" in original[2]
        assert b"CPU recorded output" not in original[2]
        with pytest.raises(ValueError, match="different payload"):
            state.complete_http({"messages": [{"role": "user", "content": "changed"}]},
                                logical_request_id="logical-1")
        state.gateway.close()


def test_simulator_gateway_requires_explicit_logical_identity(client_factory, tmp_path):
    with simulator() as server, client_factory(server) as client:
        state = session_state(tmp_path, client)
        with pytest.raises(ValueError, match="X-ClawBox-Request-ID"):
            state.complete_http({"messages": []})
        assert not server.posts
        state.gateway.close()


def test_gateway_failure_does_not_publish_successful_response_callback(client_factory, tmp_path):
    callbacks = []
    with simulator("error") as server, client_factory(server) as client:
        state = session_state(tmp_path, client)
        state.gateway.before_response_ready = lambda *_args: callbacks.append("success") or {}
        with pytest.raises(RuntimeError, match="error event"):
            state.complete_http({"messages": []}, logical_request_id="logical-1")
        assert not callbacks
        assert state.records()[0]["error"]
        state.gateway.close()


def test_cancel_between_gateway_production_and_client_registration_never_submits_gpu(client_factory, tmp_path, monkeypatch):
    entered, release, finished = Event(), Event(), Event()
    with simulator() as server, client_factory(server) as client:
        original = client._complete
        async def delayed(*args):
            entered.set()
            assert await asyncio.to_thread(release.wait, 2)
            try:
                return await original(*args)
            finally:
                finished.set()
        monkeypatch.setattr(client, '_complete', delayed)
        state = session_state(tmp_path, client)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(state.complete_http, {"messages": []}, logical_request_id="logical-1")
            try:
                assert entered.wait(2)
                state.gateway.cancel_pending()
                with pytest.raises(RuntimeError, match="session closed"):
                    pending.result(timeout=1)
                release.set()
                assert finished.wait(1), "cancelled production must not start a GPU request"
                assert not server.posts
            finally:
                release.set()
                server.finish.set()
                finished.wait(2)
                state.gateway.close()


def worker_prewarm_environment(*, reclaim="gpu_aware_pressure", runtime_snapshot=True,
                               prewarm="eta", timing=None):
    """Run the model wait callbacks with a stub native VM boundary."""
    policy = PolicySpec(name="gpu", admission="predicted", reclamation="snapshot_pause",
                        eviction=reclaim, restore="reactive", runtime_snapshot=runtime_snapshot,
                        gpu_prewarm=prewarm, snapshot_timing=timing)
    coordinator = PolicyCoordinator(policy, budget_mib=32, emergency_free_mib=0,
                                    operation_headroom_mib=0)
    runtime, tool = SimpleNamespace(resident=False, runtime_window_delta=lambda _: {}), SimpleNamespace(resident=False)
    coordinator.register("session", tool)
    coordinator.register_runtime("session", runtime)
    coordinator.begin_model_wait("session", "request")
    events, restored = [], []
    executor = PolicyEventExecutor(workers=1, preparation_spec=timing, preparation_emit=events.append)
    wait_lock = Lock()

    def restore(_arm, _sid, vm, _coordinator, _events, *, role, speculative):
        assert environment.tool_prewarm_gate.locked() if role == 'tool' else wait_lock.locked()
        assert vm is {"runtime": runtime, "tool": tool}[role]
        restored.append(role)
        vm.resident = True

    arm = SimpleNamespace(
        policy=policy,
        resources=SimpleNamespace(lifecycle_reservation_mib=lambda amount, *, restoring: amount),
        sandbox=SimpleNamespace(memory_mib=4), runtime=SimpleNamespace(memory_mib=4),
    )
    environment = ModelWait(
        session_id="session", session=SessionResources(arm, coordinator, None),
        signals=SimpleNamespace(turn=1, publish=lambda *a, **kw: None),
        runtime_snapshot_enabled=runtime_snapshot, runtime_lifecycle=runtime, lifecycle=tool,
        session_binding=None, reconnect_relay=lambda: SimpleNamespace(exit_code=0),
        observe_openclaw_agent_pid=lambda _phase, _result: 42, timeline={}, wait_lock=wait_lock,
        tool_prewarm_gate=Lock(), wait_states={"request": {"request_id": "request"}},
        agent_pid_before_pause=42,
        restore=restore, prepare_restored_tool=Mock(), progress_event=lambda *args: None,
        events=SimpleNamespace(write=events.append), policy_events=executor,
        arm_cancel=None, prewarm_stopping=Event(),
    )
    return environment, restored, events, executor


def test_forecast_pressure_rechecks_coalesce_across_sessions_in_the_same_domain(monkeypatch):
    from dataclasses import replace
    first, _, _, executor = worker_prewarm_environment()
    second, _, _, unused = worker_prewarm_environment()
    unused.close()
    second.policy_events = executor
    entered, release = Event(), Event()
    calls = []

    def check_first():
        calls.append('first')
        if len(calls) == 1:
            entered.set()
            assert release.wait(3)
        return None

    monkeypatch.setattr(first.session.coordinator, 'blocked_demand_pressure', check_first)
    monkeypatch.setattr(second.session.coordinator, 'blocked_demand_pressure', lambda: calls.append('second'))
    for env in (first, second):
        monkeypatch.setattr(env.session.coordinator, 'observe_gpu_signal',
                            lambda *args: {'should_recheck_pressure': True, 'should_log': False})
    try:
        executor.submit_coalesced((first.session.coordinator, 'memory-pressure'), first.pause_for_model_wait, {})
        assert entered.wait(1)
        for i in range(100):
            replace(first, session_id=f'session-{i}').on_model_signal({'request_id': str(i), 'event': 'response_forecast'})
        second.on_model_signal({'request_id': 'independent', 'event': 'response_forecast'})
        assert executor.metrics()['active_keys'] == 2
    finally:
        release.set()
        executor.close()
    assert calls.count('first') == 2  # running scan plus the final updated edge
    assert calls.count('second') == 1


@pytest.mark.parametrize('with_estimate', [False, True])
@pytest.mark.parametrize('speculative', [False, True])
def test_worker_runtime_restore_publishes_runtime_cost_then_ready(with_estimate, speculative):
    from clawbox.experiments.spec import SnapshotTimingSpec
    timing = SnapshotTimingSpec(initial_checkpoint_seconds=1., initial_restore_seconds=3., initial_queue_seconds=2.,
                               prewarm_memory_budget_mib=32) if with_estimate else None
    env, restored, events, executor = worker_prewarm_environment(timing=timing)
    sent = []
    env.signals.publish = lambda kind, **fields: sent.append((kind, fields))
    try:
        with env.wait_lock:
            env.restore_runtime_locked({'request_id': 'request'}, phase='response', speculative=speculative)
        assert restored == ['runtime']
        assert [kind for kind, _ in sent] == (
            ['runtime.restore_eta', 'runtime.ready'] if with_estimate else ['runtime.ready'])
        if with_estimate:
            assert sent[0][1]['remaining_s'] == 5.
            diagnostic = next(e for e in events if e['event'] == 'runtime_restore_forecast')
            assert diagnostic['speculative'] is speculative
            assert diagnostic['seconds'] == {'queue': 2., 'restore': 3., 'ready': 0.}
    finally:
        executor.close()


@pytest.mark.parametrize('failure', ['relay', 'pid'])
def test_failed_runtime_reconnect_never_publishes_ready(failure):
    env, restored, events, executor = worker_prewarm_environment()
    env.signals.publish = Mock()
    if failure == 'relay':
        env.reconnect_relay = lambda: SimpleNamespace(exit_code=1, stderr='relay failed')
    else:
        env.observe_openclaw_agent_pid = lambda phase, result: 43
    try:
        with env.wait_lock, pytest.raises(RuntimeError, match='relay failed|PID changed'):
            env.restore_runtime_locked({'request_id': 'request'}, phase='response')
        assert restored == ['runtime']
        env.signals.publish.assert_not_called()
        assert 'runtime_restore_completed_at' not in env.wait_states['request']
    finally:
        executor.close()


def test_runtime_ready_belongs_to_destination_after_peer_restore():
    env, restored, events, executor = worker_prewarm_environment()
    source = env.session.coordinator
    destination = Mock()
    env.session_binding = SimpleNamespace(event=lambda name, **kw: dict(event=name, **kw))

    def migrate(arm, session_id, vm, coordinator, *args, **kw):
        assert coordinator is source
        vm.resident = True
        env.session.coordinator = destination

    env.restore = migrate
    try:
        with env.wait_lock:
            env.restore_runtime_locked({'request_id': 'request'}, phase='response')
        assert destination.observe_restore_ready.call_args.args[:2] == ('session', 'runtime')
        assert events[-1]['event'] == 'session_runtime_resume_ready'
    finally:
        executor.close()


@pytest.mark.parametrize("signal_event,runtime_resident,tool_resident,expected", [
    ("response_forecast", False, False, ["runtime", "tool"]),
    ("response_forecast", True, False, ["tool"]),
    ("response_forecast", False, True, ["runtime"]),
    ("response_forecast", True, True, []),
])
def test_worker_gpu_boundary_prewarms_both_vms(signal_event, runtime_resident, tool_resident, expected):
    env, restored, events, executor = worker_prewarm_environment()
    env.runtime_lifecycle.resident = runtime_resident
    env.lifecycle.resident = tool_resident
    try:
        signal = {"session_id": "session", "request_id": "request",
                  "event": signal_event, "role": "A", **forecast(), "t": 2.}
        env.on_model_signal(signal)
        env.on_model_signal(signal)  # duplicate delivery must not repeat either restore
    finally:
        executor.close()
    executor.check()
    assert restored == expected
    assert env.runtime_lifecycle.resident
    assert env.lifecycle.resident
    if tool_resident:
        env.prepare_restored_tool.assert_not_called()
    else:
        env.prepare_restored_tool.assert_called_once_with(request_id="request")
    if not tool_resident:
        assert env.wait_states["request"]["restore_request_id"] == "request"
        assert env.wait_states["request"]["restore_completed_at"] >= env.wait_states["request"]["restore_started_at"]
    if not runtime_resident:
        assert env.wait_states["request"]["runtime_restore_request_id"] == "request"
    assert any(event["event"] == "model_relay_reconnected" for event in events) is (not runtime_resident)
    ready = [event for event in events if event["event"] == "gpu_pair_prewarm_ready"]
    assert len(ready) == 1 and ready[0]["trigger"] == signal_event
    assert not env.session.coordinator._sessions["session"].tool_active
    assert not env.session.coordinator._sessions["session"].response_ready
    # The ordinary response-ready path observes the already resident Runtime.
    with env.wait_lock:
        env.restore_runtime_locked({"request_id": "request"}, phase="response")
    assert restored == expected


def test_demand_restore_failure_wakes_runtime_and_preserves_first_error():
    from clawbox.experiments.policy_control import PolicyControlSession, _Session
    from clawbox.experiments.runtime_completion import wait_runtime_completion

    env, _, _, executor = worker_prewarm_environment()
    policy = PolicyControlSession(Mock(), _Session('session', 'token', Mock(), Mock()))
    env.wake_runtime_waiters = policy.wake_runtime_waiters
    env.lifecycle.checkpoint_since = env.runtime_lifecycle.checkpoint_since = Mock(return_value=None)
    failure = RuntimeError('restore failed')
    env.restore = Mock(side_effect=failure)
    state = Mock()
    waiting = Event()

    def wait(phase, timeout):
        waiting.set()
        assert policy.wait_runtime_completion(phase, timeout)
        return True

    try:
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(wait_runtime_completion, 'agent', 'exit', wait=wait,
                                 probe=Mock(side_effect=AssertionError), interval_seconds=60,
                                 deadline=None, cancelled=lambda: env.runtime_wait_cancelled(state))
            assert waiting.wait(2)
            with pytest.raises(RuntimeError) as caught:
                env.before_model_response_ready(1, {}, {'request_id': 'request', 'request_started_at': 1})
            assert caught.value is failure
            assert env.restore.call_args.kwargs['speculative'] is False
            with pytest.raises(RuntimeError, match='Model response delivery failed') as propagated:
                future.result(timeout=2)
            assert propagated.value.__cause__ is failure
            assert policy.wait_runtime_completion('subagents', 0)
            env.progress_event = Mock(side_effect=ValueError('later'))
            with pytest.raises(ValueError, match='later'):
                env.before_model_response_ready(2, {}, {})
            with pytest.raises(RuntimeError, match='restore failed'):
                env.runtime_wait_cancelled(state)
    finally:
        executor.close()


def test_runtime_wait_checks_checkpoint_even_when_arm_cancelled():
    env, _, _, executor = worker_prewarm_environment()
    try:
        state = Mock()
        env.arm_cancel = Event()
        assert not env.runtime_wait_cancelled(state)
        env.arm_cancel.set()
        assert env.runtime_wait_cancelled(state)
        state.check_checkpoint.side_effect = RuntimeError('checkpoint failed')
        with pytest.raises(RuntimeError, match='checkpoint failed'):
            env.runtime_wait_cancelled(state)
    finally:
        executor.close()


def test_worker_tool_prewarm_readiness_failure_is_not_reported_ready():
    env, restored, events, executor = worker_prewarm_environment()
    env.wake_runtime_waiters = Mock()

    def fail_readiness(**kwargs):
        raise RuntimeError("Tool bridge unavailable")

    env.prepare_restored_tool = fail_readiness
    try:
        env.on_model_signal({**forecast(), "session_id": "session", "request_id": "request",
                               "role": "D", "t": 2.})
    finally:
        executor.close()
    with pytest.raises(RuntimeError, match="coalesced policy event failed") as failure:
        executor.check()
    assert str(failure.value.__cause__) == "Tool bridge unavailable"
    env.wake_runtime_waiters.assert_not_called()
    assert not env.runtime_wait_cancelled(Mock())
    assert restored == ["runtime", "tool"]
    assert not any(event["event"] == "gpu_pair_prewarm_ready" for event in events)


def test_worker_gpu_prewarm_defers_tool_when_restore_admission_is_blocked():
    env, restored, events, executor = worker_prewarm_environment()
    env.session.coordinator.restore_queue_observation = lambda _sid, _amount: {
        "blocked": True,
        "reasons": ["configured_memory_budget"],
        "queued_requests": 15,
        "progress_prefix_local_bytes": 4 * 1024 * 1024,
        "progress_prefix_total_bytes": 4 * 1024 * 1024,
    }
    try:
        env.on_model_signal({"session_id": "session", "request_id": "request",
                                "event": "response_forecast", "role": "A",
                                **forecast(), "t": 2.})
    finally:
        executor.close()
    executor.check()
    assert restored == ["runtime"]
    assert env.runtime_lifecycle.resident
    assert not env.lifecycle.resident
    deferred = [event for event in events if event["event"] == "gpu_tool_prewarm_deferred"]
    assert len(deferred) == 1
    assert deferred[0]["runtime_ready"] is True
    assert deferred[0]["admission"]["reasons"] == ["configured_memory_budget"]
    assert not any(event["event"] == "gpu_pair_prewarm_ready" for event in events)


def test_prewarm_releases_runtime_during_tool_bridge_setup():
    from threading import Event
    env, restored, events, executor = worker_prewarm_environment()
    started, finish = Event(), Event()
    def slow_bridge(**kw):
        started.set()
        assert finish.wait(5)
    env.prepare_restored_tool = slow_bridge
    try:
        env.on_model_signal({'session_id': 'session', 'request_id': 'request',
                                'role': 'A', 't': 2., **forecast()})
        assert started.wait(3)
        assert env.runtime_lifecycle.resident
        assert env.tool_prewarm_gate.locked()
        assert env.wait_lock.acquire(timeout=1)
        env.wait_lock.release()
    finally:
        finish.set()
        executor.close()
    executor.check()
    assert restored == ['runtime', 'tool']
    assert not env.tool_prewarm_gate.locked()


def test_worker_queued_prewarm_yields_to_an_already_generated_response():
    env, restored, events, executor = worker_prewarm_environment()
    env.wait_lock.acquire()
    try:
        env.on_model_signal({"session_id": "session", "request_id": "request",
                               "event": "response_forecast", "role": "D", **forecast(), "t": 2.})
        # This is the completion callback's ordering: publish generation before
        # waiting for the lifecycle lock so queued prewarm does not duplicate it.
        with env.generated_model_requests_lock:
            env.generated_model_requests.add("request")
        env.session.coordinator.complete_model_wait("session", "request")
    finally:
        env.wait_lock.release()
        executor.close()
    executor.check()
    assert not restored
    assert not any(event["event"] == "gpu_pair_prewarm_ready" for event in events)


def test_worker_blocked_signal_cancels_stale_prewarm():
    env, restored, events, executor = worker_prewarm_environment()
    event = dict(forecast(), session_id='session', request_id='request', t=2.)
    env.wait_lock.acquire()
    try:
        env.on_model_signal(event)
        env.on_model_signal(dict(event, remaining_s=None, phase='blocked'))
    finally:
        env.wait_lock.release()
        executor.close()
    executor.check()
    assert not restored


def test_worker_deferred_tool_prewarm_retries_on_fresh_eta():
    env, restored, events, executor = worker_prewarm_environment()
    blocked, deferred = [True], Event()
    env.session.coordinator.restore_queue_observation = lambda *_: {'blocked': blocked[0]}
    def write(event):
        events.append(event)
        if event['event'] == 'gpu_tool_prewarm_deferred':
            deferred.set()
    env.events.write = write
    event = dict(forecast(), session_id='session', request_id='request', t=2.)
    try:
        env.on_model_signal(event)
        assert deferred.wait(1)
        blocked[0] = False
        env.on_model_signal(event)
    finally:
        executor.close()
    executor.check()
    assert restored == ['runtime', 'tool']
    assert sum(e['event'] == 'gpu_pair_prewarm_ready' for e in events) == 1
