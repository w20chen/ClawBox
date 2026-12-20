"""Host-owned model streams and one shared GPU observation stream per experiment arm."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import math
import queue
import re
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

import httpx

from clawbox.integrations import response_forecast

from .serving_sim_diagnostics import Diagnostics, exception_record
from .spec import ServingSimLaunchSpec
from .model_http_transport import ModelHTTPTransport, sse_events




def serving_sim_bases(configuration: dict) -> list[str]:
    """Expand one managed base port into the configured independent clusters."""
    raw = str(configuration["base_url"]).rstrip("/")
    if raw.endswith("/v1"):
        raw = raw[:-3]
    parsed = urlsplit(raw)
    count = int((configuration.get("serving_sim_launch") or {}).get(
        "cluster_count", 1,
    ))
    port = parsed.port or 80
    return [
        urlunsplit((parsed.scheme, f"{parsed.hostname}:{port + index}", "", "", ""))
        for index in range(count)
    ]


def assign_trace_clusters(case_bindings: dict, cluster_count: int) -> dict[str, int]:
    """Assign each unique trace once while preserving deterministic case order."""
    assignments = {}
    for case_id in sorted(case_bindings):
        trace_id = case_bindings[case_id]['trace_id']
        if trace_id not in assignments:
            assignments[trace_id] = len(assignments) % cluster_count
    return assignments


class ServingSimClient(ModelHTTPTransport):
    def __init__(self, configuration: dict, credential: str, output: Path, *,
                 response_forecast_source: str = 'gpu', response_information: str = 'all'):
        if response_forecast_source not in {'gpu', 'history'}:
            raise ValueError('response forecast source must be gpu or history')
        self.response_forecast_source = response_forecast_source
        if response_information not in {'all', 'no_queue', 'no_decode'}:
            raise ValueError('invalid GPU response information mode')
        if response_information != 'all' and response_forecast_source != 'gpu':
            raise ValueError('GPU phase ablations require GPU response forecasts')
        self.response_information = response_information
        self.filtered_forecast_phase = {'no_queue': 'queued', 'no_decode': 'decoding'}.get(response_information)
        self.history_forecasts = None
        self.configuration = configuration
        self.bases = serving_sim_bases(configuration)
        self.base = self.bases[0]
        self.credential, self.output = credential, output
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="serving-sim", daemon=True)
        self.scheduler_loop = asyncio.new_event_loop()
        self.scheduler_thread = threading.Thread(
            target=self.scheduler_loop.run_forever,
            name="serving-sim-scheduler", daemon=True,
        )
        # Preserve per-session ordering without serializing unrelated sessions
        # behind a single policy callback or a network loop round trip.
        self.signal_queues = [queue.SimpleQueue() for _ in range(8)]
        self.callback_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=len(self.signal_queues), thread_name_prefix="serving-sim-callback",
        )
        self.callbacks = {}
        self.requests = {}
        self.cancelled_requests = set()
        self.error = None
        self.stopping = False
        self.model_io = None
        self.scheduler_signal_futures: set[concurrent.futures.Future] = set()
        self.scheduler_signal_futures_lock = threading.Lock()
        self.signal_log_lock = threading.Lock()
        self.compact_diagnostics = configuration.get('serving_sim_diagnostic_detail') == 'compact'

    def __enter__(self):
        self.output.mkdir(parents=True, exist_ok=True)
        self.thread.start()
        self.scheduler_thread.start()
        try:
            asyncio.run_coroutine_threadsafe(self._start(), self.loop).result(30)
            asyncio.run_coroutine_threadsafe(
                self._start_scheduler(), self.scheduler_loop,
            ).result(30)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    async def _start(self):
        from clawbox.integrations.serving_sim_source import (
            SERVING_SIM_REVISION, SERVING_SIM_UPSTREAM_REVISION,
        )
        self.diagnostics = Diagnostics(self.output / 'requests.jsonl')
        self.sample_task = asyncio.create_task(self.diagnostics.sample_loop(
            float(self.configuration.get('serving_sim_diagnostic_interval_seconds', 1.))))
        self.client = httpx.AsyncClient(trust_env=False,
            headers={"Authorization": "Bearer " + self.credential} if self.credential else {},
            timeout=httpx.Timeout(20, read=None),
            # Uvicorn closes idle sockets after 5 s. Expire ours first to avoid
            # racing that close (the native load client uses the same 2 s bound).
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=32,
                keepalive_expiry=float(self.configuration.get('serving_sim_keepalive_expiry_seconds', 2.))))
        from .serving_sim_inputs import load_serving_sim_manifest
        manifest = load_serving_sim_manifest(Path(self.configuration["serving_sim_catalog_manifest"]), verify=True)
        self.case_bindings = {row['case_id']: row for row in manifest['cases']}
        self.infos = []
        self.clock_offsets_s = []
        self.clock_uncertainties_s = []
        self.clock_monotonic_anchors_s = []
        self.clock_virtual_lower_bounds_s = []
        expected_topology = self.configuration.get("serving_sim_topology_digest")
        launch = ServingSimLaunchSpec.model_validate(
            self.configuration["serving_sim_launch"]
        )
        for cluster_id, base in enumerate(self.bases):
            sent = time.time()
            response = await self.client.get(
                base + "/v1/clawbox/simulator/info", timeout=20,
            )
            received_monotonic = time.monotonic()
            received = time.time()
            response.raise_for_status()
            info = response.json()
            if info.get('adapter_protocol') != 4:
                raise ValueError(
                    f'serving_sim cluster {cluster_id} requires ClawBox adapter protocol 4; restart with the current ClawBox serve command'
                )
            if (info.get('simulator_asset_revision') != SERVING_SIM_REVISION
                    or info.get('simulator_upstream_revision') != SERVING_SIM_UPSTREAM_REVISION):
                raise ValueError(
                    f'serving_sim cluster {cluster_id} source identity differs from ClawBox'
                )
            if info.get('scheduling_policy') != launch.scheduling_policy:
                raise ValueError(
                    f'serving_sim cluster {cluster_id} scheduling policy differs from experiment'
                )
            if info.get('collaboration_policy', 'off') != launch.collaboration_policy:
                raise ValueError(
                    f'serving_sim cluster {cluster_id} collaboration policy differs from experiment'
                )
            cpu_kv = (info.get('collaboration_stats') or {}).get('config', {}).get('cpu_kv')
            if cpu_kv != launch.model_dump()['cpu_kv']:
                raise ValueError(f'serving_sim cluster {cluster_id} cpu_kv differs from experiment')
            effective = (info.get('collaboration_stats') or {}).get('config', {}).get('return_cache')
            if effective != launch.model_dump()['return_cache']:
                raise ValueError(f'serving_sim cluster {cluster_id} return_cache differs from experiment')
            if info.get('scheduler_collaboration') != {
                'protocol': 1, 'path': '/v1/scheduler/signals',
            }:
                raise ValueError(
                    f'serving_sim cluster {cluster_id} lacks scheduler collaboration protocol 1'
                )
            forecast = info.get('response_forecast', {})
            expected_forecast = dict(protocol=response_forecast.PROTOCOL, interval_seconds=launch.forecast_interval_seconds,
                window_seconds=launch.forecast_window_seconds, validity_seconds=launch.forecast_validity_seconds,
                target='native_response_ready', output_length_source=response_forecast.LENGTH_SOURCE)
            if forecast != expected_forecast:
                raise ValueError(f'serving_sim cluster {cluster_id} response forecast configuration differs from experiment')
            offset = (sent + received) / 2 - float(info["server_wall_time"])
            uncertainty = max(0., received - sent) / 2
            info["client_clock_alignment"] = dict(
                offset_s=offset, uncertainty_s=uncertainty,
                method="HTTP request midpoint",
            )
            if not info.get("ready") or info.get("clock", {}).get("k") != 1:
                raise ValueError(
                    f"serving_sim cluster {cluster_id} requires a ready k=1 service"
                )
            server_virtual_time = info.get("server_virtual_time")
            if (isinstance(server_virtual_time, bool)
                    or not isinstance(server_virtual_time, (int, float))
                    or not math.isfinite(server_virtual_time)
                    or server_virtual_time < 0):
                raise ValueError(
                    f"serving_sim cluster {cluster_id} lacks a valid server_virtual_time; "
                    "restart it with the current ClawBox serve command"
                )
            if info.get('prompt_source') != 'actual':
                raise ValueError(
                    f'serving_sim cluster {cluster_id} requires actual Agent prompts'
                )
            if type(info.get("accepted_requests")) is not int or info["accepted_requests"] != 0:
                raise ValueError(
                    f"serving_sim cluster {cluster_id} already contains requests; "
                    "restart it with a new output directory for this arm"
                )
            if expected_topology is not None and info.get("topology_digest") != expected_topology:
                raise ValueError(
                    f"serving_sim cluster {cluster_id} topology differs from the experiment"
                )
            if info.get("catalog_digest") != manifest["catalog"]["catalog_digest"]:
                raise ValueError(
                    f"serving_sim cluster {cluster_id} catalog differs from the CPU manifest"
                )
            for row in self.case_bindings.values():
                actual = info.get('traces', {}).get(row['trace_id'], {})
                if any(actual.get(k) != row[k]
                       for k in ('model_calls', 'missing_reasoning_calls')):
                    raise ValueError(
                        f"{row['case_id']}: simulator cluster {cluster_id} trace counts "
                        "differ from the CPU manifest; prepare a new bundle"
                    )
            self.infos.append(info)
            self.clock_offsets_s.append(offset)
            self.clock_uncertainties_s.append(uncertainty)
            # The info value was sampled before this response reached us, so
            # pairing it with receipt monotonic time is a conservative lower
            # bound on the service clock.  Advancing this pair with monotonic
            # time is immune to NTP or administrator wall-clock corrections.
            self.clock_monotonic_anchors_s.append(received_monotonic)
            self.clock_virtual_lower_bounds_s.append(float(server_virtual_time))
        self.info = self.infos[0]
        self.clock_offset_s = self.clock_offsets_s[0]
        self.clock_uncertainty_s = self.clock_uncertainties_s[0]
        self.epochs = [info["service_id"] for info in self.infos]
        self.epoch = self.epochs[0]
        self.trace_clusters = assign_trace_clusters(
            self.case_bindings, len(self.bases),
        )
        service_document = (
            self.info if len(self.infos) == 1 else {
                "adapter": "clawbox-pool",
                "cluster_count": len(self.infos),
                "routing": "sticky_balanced_by_case",
                "clusters": [
                    {**info, "cluster_id": index, "base_url": self.bases[index]}
                    for index, info in enumerate(self.infos)
                ],
            }
        )
        (self.output / "service.json").write_text(
            json.dumps(service_document, indent=2), encoding="utf-8",
        )
        self.signal_log = (self.output / "observations.jsonl").open("a", encoding="utf-8")
        self.scheduler_revisions: dict[tuple[int, str], int] = {}
        self.scheduler_observed_at: dict[tuple[int, str], float] = {}
        self.scheduler_signal_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self.signal_callback_tasks = [
            asyncio.create_task(self._signal_callbacks(inbox)) for inbox in self.signal_queues
        ]
        if self.response_forecast_source == 'history':
            from .response_history import ResponseHistoryForecasts
            self.history_forecasts = ResponseHistoryForecasts(
                interval=launch.forecast_interval_seconds, validity=launch.forecast_validity_seconds,
                clock=time.monotonic, publish=self._publish_history, clusters=len(self.bases))
            self.history_task = asyncio.create_task(self._history_loop())
        self.signal_ready = [asyncio.Event() for _ in self.bases]
        self.signal_tasks = [
            asyncio.create_task(self._signals(cluster_id))
            for cluster_id in range(len(self.bases))
        ]
        self.signal_task = self.signal_tasks[0]
        await asyncio.wait_for(asyncio.gather(*(
            ready.wait() for ready in self.signal_ready
        )), 20)
        self.check()
        if self.configuration.get('serving_sim_model_io_process', True):
            from .model_io_process import ModelIOProcess
            self.model_io = ModelIOProcess(self.configuration, self.credential,
                self.output / 'model-io', self.bases, self.trace_clusters)

    async def _start_scheduler(self):
        """Own outbound collaboration HTTP on a loop independent of GPU SSE."""
        self.scheduler_client = httpx.AsyncClient(
            trust_env=False,
            headers={"Authorization": "Bearer " + self.credential}
            if self.credential else {},
            timeout=httpx.Timeout(20, read=None),
            limits=httpx.Limits(
                max_connections=64, max_keepalive_connections=32,
                keepalive_expiry=float(self.configuration.get(
                    'serving_sim_keepalive_expiry_seconds', 2.,
                )),
            ),
        )

    def _publish_history(self, event):
        event['received_unix_s'] = time.time()
        self._signal_queue(event['session_id']).put((
            event, self.callbacks.get(event['request_id']), time.monotonic()))

    async def _history_loop(self):
        try:
            while not self.stopping:
                self.history_forecasts.tick()
                await asyncio.sleep(self.history_forecasts.interval)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = exc
            self.diagnostics.write('history_forecast_failure', error=exception_record(exc))
            for task in list(self.requests.values()):
                task.cancel()

    def _write_signal_log(self, record: dict[str, Any]) -> None:
        encoded = json.dumps(record, separators=(",", ":")) + "\n"
        with self.signal_log_lock:
            self.signal_log.write(encoded)

    def _signal_queue(self, session_id):
        return self.signal_queues[zlib.crc32(str(session_id).encode()) % len(self.signal_queues)]

    def _drain_signals(self, inbox):
        while (item := inbox.get()) is not None:
            record, binding, queued_at = item
            callback_error = None
            record['callback_queue_seconds'] = 0.
            record['callback_seconds'] = 0.
            if binding:
                session_id, callback = binding
                if record.get("session_id") != session_id:
                    raise RuntimeError("simulator signal session identity mismatch")
                if callback is not None:
                    started = time.monotonic()
                    delay = max(0., started - queued_at)
                    record['callback_queue_seconds'] = delay
                    record['transport_age_seconds'] = record['signal_age_seconds']
                    record['signal_age_seconds'] += delay
                    try:
                        # Preserve transport, timestamps, logging and native
                        # lifecycle facts. Only the selected numerical forecast
                        # is unavailable to the VM policy in an ablation.
                        phase = self.filtered_forecast_phase
                        if (phase is not None and record.get('event') == 'response_forecast'
                                and record.get('phase') == phase
                                and record.get('remaining_s') is not None):
                            record['forecast_information_filtered'] = self.response_information
                        else:
                            callback(record)
                    except Exception as exc:
                        callback_error = exc
                    record['callback_seconds'] = time.monotonic() - started
            log_signal = bool(record.pop("_clawbox_log_signal", True))
            suppressed = record.pop(
                "_clawbox_queued_observations_suppressed", 0,
            )
            logged = ({k: record[k] for k in (
                'event', 'session_id', 'request_id', 'cluster_id', 'engine_id', 'role', 'source',
                'signal_sequence', 't', 'wall_t', 'queued_since', 'est_wait_s', 'layer',
                'forecast_protocol', 'phase', 'remaining_s', 'valid_for_s', 'unavailable_reason',
                'target', 'output_length_source', 'output_tokens', 'rate_s_per_token',
                'estimated_tokens_left', 'history_samples', 'estimated_queue_s', 'remaining_p25_s',
                'history_group', 'elapsed_seconds', 'forecast_information_filtered',
                'adapter_emit_unix_s', 'received_unix_s', 'signal_age_seconds',
                'transport_age_seconds', 'callback_queue_seconds', 'callback_seconds')
                if k in record} if self.compact_diagnostics else record)
            if log_signal:
                if suppressed:
                    logged["queued_observations_suppressed"] = int(suppressed)
                self._write_signal_log(logged)
            if callback_error is not None:
                raise callback_error

    async def _signal_callbacks(self, inbox):
        try:
            await asyncio.get_running_loop().run_in_executor(
                self.callback_executor, self._drain_signals, inbox,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = exc
            self.diagnostics.write(
                'signal_callback_failure', error=exception_record(exc),
            )
            for task in list(self.requests.values()):
                task.cancel()

    async def _signals(self, cluster_id: int):
        base = self.bases[cluster_id]
        info = self.infos[cluster_id]
        epoch = self.epochs[cluster_id]
        try:
            cursor = info["signals"]["head"]
            async with self.client.stream("GET", base + "/request-signals/clawbox/events",
                    params={"after": cursor}) as response:
                response.raise_for_status()
                self.signal_ready[cluster_id].set()
                async for kind, identity, data in sse_events(response):
                    if kind == "gap":
                        raise RuntimeError("simulator signal history has a gap; the signal-driven arm cannot continue")
                    record = json.loads(data)
                    if not identity.startswith(epoch + ":"):
                        raise RuntimeError("simulator signal epoch changed")
                    received = time.time()
                    record.update(cluster_id=cluster_id,
                                  signal_sequence=int(identity.rsplit(":", 1)[1]),
                                  received_unix_s=received,
                                  signal_age_seconds=max(0., received - float(record["wall_t"])
                                      - self.clock_offsets_s[cluster_id]
                                      + self.clock_uncertainties_s[cluster_id]))
                    binding = self.callbacks.get(record.get("request_id"))
                    if self.history_forecasts is not None:
                        binding = None
                        record['_clawbox_log_signal'] = self.history_forecasts.log_native(
                            record.get('request_id'), record.get('event'), record.get('engine_id'))
                    self._signal_queue(record.get("session_id")).put((
                        record, binding, time.monotonic(),
                    ))
                if not self.stopping:
                    raise RuntimeError("simulator signal stream disconnected")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = exc
            self.diagnostics.write(
                'signal_failure', cluster_id=cluster_id, error=exception_record(exc),
            )
            for task in list(self.requests.values()):
                task.cancel()
        finally:
            self.signal_ready[cluster_id].set()

    def check(self):
        if self.model_io is not None:
            self.model_io.check()
        if self.error is not None:
            raise RuntimeError(f"serving_sim observation failed: {self.error}") from self.error

    def submit(self, *, session_id: str, request_id: str, trace_id: str, call_id: int,
               payload: dict, on_signal: Callable | None, timeout_s: float):
        self.check()
        return asyncio.run_coroutine_threadsafe(self._complete(
            session_id, request_id, trace_id, call_id, payload, on_signal, timeout_s), self.loop)

    def complete(self, *, timeout_s: float, **request):
        future = self.submit(timeout_s=timeout_s, **request)
        try:
            return future.result(timeout_s + 1)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError("serving_sim model request timed out; GPU stream cancelled") from None
        except concurrent.futures.CancelledError:
            self.check()
            raise RuntimeError("serving_sim model request cancelled") from None

    async def _complete(self, sid, rid, trace_id, call_id, payload, on_signal, timeout_s):
        if rid in self.cancelled_requests:
            raise asyncio.CancelledError()
        self.check()
        self.callbacks[rid] = sid, on_signal
        self.requests[rid] = asyncio.current_task()
        history = self.history_forecasts
        successful = False
        if history is not None:
            history.begin(sid, rid, self.trace_clusters[trace_id], call_id == 0)
        try:
            payload = {**payload, 'scheduler': dict(
                protocol=1, program_id=sid, turn_id=call_id + 1, tool_names=[],
            )}
            if self.model_io is not None:
                result = await asyncio.wrap_future(self.model_io.submit(
                    sid, rid, trace_id, call_id, payload, timeout_s))
                self.check()
            else:
                result = await self._read_response(sid, rid, trace_id, call_id, payload, timeout_s)
            successful = True
            return result
        except asyncio.CancelledError:
            if self.model_io is not None:
                self.model_io.cancel(rid)
            raise
        finally:
            if history is not None:
                history.finish(rid, successful=successful)
            self.callbacks.pop(rid, None)
            self.requests.pop(rid, None)

    def cancel(self, request_id: str):
        def cancel():
            self.cancelled_requests.add(request_id)
            task = self.requests.get(request_id)
            if task:
                task.cancel()
        if self.loop.is_running():
            self.loop.call_soon_threadsafe(cancel)

    def validate_tool_outcomes(self, *, session_id, trace_id, spans, reported_failures):
        self.check()
        cluster_id = self.trace_clusters.get(trace_id)
        if cluster_id is None:
            raise RuntimeError(f"serving_sim trace has no cluster assignment: {trace_id}")
        failed = [s for s in spans if s.get('session_id') == session_id
                  and (s.get('status', {}).get('code') != 'ok'
                       or (s.get('output') or {}).get('exit_code') not in (None, 0))]
        async def validate():
            response = await self.client.post(
                self.bases[cluster_id] + '/v1/clawbox/simulator/tool-outcomes',
                json=dict(session_id=session_id, trace_id=trace_id, spans=failed,
                          reported_failures=reported_failures), timeout=60)
            response.raise_for_status()
            result = response.json()
            if result.get('session_id') != session_id or result.get('trace_id') != trace_id:
                raise RuntimeError('simulator tool validation identity mismatch')
            return result
        future = asyncio.run_coroutine_threadsafe(validate(), self.loop)
        try:
            return future.result(61)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError('simulator Tool outcome audit timed out') from None

    def submit_scheduler_signal(
        self, *, trace_id: str, program_id: str, event: str,
        turn_id: int | None = None, tool_call_id: int | None = None,
        tool_names: list[str] | None = None, remaining_s: float | None = None,
        valid_for_s: float | None = None, completed: bool | None = None,
        timeout_s: float = 10.,
        fatal: bool = True,
    ) -> concurrent.futures.Future:
        """Queue one ordered CPU-to-GPU event without blocking its producer."""
        self.check()
        submitted_monotonic = time.monotonic()
        cluster_id = self.trace_clusters.get(trace_id)
        if cluster_id is None:
            raise RuntimeError(f'serving_sim trace has no cluster assignment: {trace_id}')
        clock = self.infos[cluster_id]['clock']
        observed_at = self.clock_virtual_lower_bounds_s[cluster_id] + max(
            0., submitted_monotonic-self.clock_monotonic_anchors_s[cluster_id],
        ) * float(clock['k'])

        async def publish():
            coroutine_started = time.monotonic()
            key = (cluster_id, program_id)
            lock = self.scheduler_signal_locks.setdefault(key, asyncio.Lock())
            lock_started = time.monotonic()
            async with lock:
                lock_acquired = time.monotonic()
                client_timing = dict(
                    loop_queue_seconds=coroutine_started-submitted_monotonic,
                    program_lock_wait_seconds=lock_acquired-lock_started,
                    http_seconds=0.,
                )
                current = self.clock_virtual_lower_bounds_s[cluster_id] + max(
                    0., time.monotonic()-self.clock_monotonic_anchors_s[cluster_id],
                ) * float(clock['k'])
                if (remaining_s is not None and valid_for_s is not None
                        and current >= observed_at + valid_for_s):
                    return dict(accepted=False, program_id=program_id, revision=None,
                                reason='expired_before_send', observed_at=observed_at,
                                expired_at=observed_at + valid_for_s,
                                client_timing=client_timing)
                revision = self.scheduler_revisions.get(key, 0) + 1
                body: dict[str, Any] = dict(
                    protocol=1, event=event, program_id=program_id,
                    revision=revision, observed_at=observed_at,
                )
                for name, value in (
                    ('turn_id', turn_id), ('tool_call_id', tool_call_id),
                    ('tool_names', tool_names), ('remaining_s', remaining_s),
                    ('valid_for_s', valid_for_s), ('completed', completed),
                ):
                    if value is not None:
                        body[name] = value
                transport_retry = None
                http_started = time.monotonic()
                try:
                    response = await self.scheduler_client.post(
                        self.bases[cluster_id] + '/v1/scheduler/signals',
                        json=body, timeout=timeout_s,
                    )
                except httpx.TransportError as exc:
                    # Scheduler revisions are idempotent when the full body is
                    # identical.  Retry the exact revision once: this covers a
                    # response connection reset whether the service committed
                    # the first request or never received it.  Protocol/status
                    # failures and a second transport failure still propagate.
                    transport_retry = {
                        'error_type': type(exc).__name__,
                        'error': str(exc),
                        'revision': revision,
                    }
                    response = await self.scheduler_client.post(
                        self.bases[cluster_id] + '/v1/scheduler/signals',
                        json=body, timeout=timeout_s,
                    )
                terminal_clock_fallback = None
                terminal_revision_resync = None
                original_observed_at = observed_at
                terminal = event in {'program.finished', 'program.cancelled'}
                while response.status_code == 409 and terminal:
                    try:
                        detail = response.json().get('detail')
                    except (ValueError, AttributeError):
                        detail = None
                    if (detail == 'observed_at is ahead of the GPU service clock'
                            and terminal_clock_fallback is None):
                        # Terminal events release state at receipt time; their source
                        # timestamp does not affect policy ordering.  Under heavy host
                        # contention the client's extrapolated lower bound can briefly
                        # lead the paced service clock.  Retry only this exact rejection
                        # with an already acknowledged timestamp (or epoch zero for a
                        # program whose first signal is cancellation).
                        body['observed_at'] = self.scheduler_observed_at.get(key, 0.)
                        terminal_clock_fallback = dict(
                            original_observed_at=original_observed_at,
                            retry_observed_at=body['observed_at'],
                        )
                    elif terminal_revision_resync is None and isinstance(detail, str):
                        match = re.fullmatch(
                            r'revision (\d+) already exists with different contents; '
                            r'latest is (\d+)', detail,
                        )
                        if match is None:
                            break
                        conflicting_revision, latest_revision = map(int, match.groups())
                        if (conflicting_revision != body['revision']
                                or latest_revision != conflicting_revision):
                            break
                        # A non-terminal signal can be committed by the service even
                        # when its acknowledgement is lost.  The client then reuses
                        # that revision for cleanup.  Resynchronize only this explicit
                        # same-revision conflict; ordinary stale/conflicting 409s still
                        # fail so policy errors cannot be hidden.
                        revision = latest_revision + 1
                        body['revision'] = revision
                        terminal_revision_resync = dict(
                            conflicting_revision=conflicting_revision,
                            service_latest_revision=latest_revision,
                            retry_revision=revision,
                        )
                    else:
                        break
                    response = await self.scheduler_client.post(
                        self.bases[cluster_id] + '/v1/scheduler/signals',
                        json=body, timeout=timeout_s,
                    )
                client_timing['http_seconds'] = time.monotonic() - http_started
                response.raise_for_status()
                result = response.json()
                if (result.get('accepted') is not True
                        or result.get('program_id') != program_id
                        or result.get('revision') != revision):
                    raise RuntimeError('simulator scheduler signal acknowledgement mismatch')
                self.scheduler_revisions[key] = revision
                self.scheduler_observed_at[key] = float(body['observed_at'])
                record = dict(
                    event='scheduler_signal_sent', cluster_id=cluster_id,
                    body=body, acknowledgement=result, sent_unix_s=time.time(),
                    client_timing=client_timing,
                )
                if terminal_clock_fallback is not None:
                    record['terminal_clock_fallback'] = terminal_clock_fallback
                if terminal_revision_resync is not None:
                    record['terminal_revision_resync'] = terminal_revision_resync
                if transport_retry is not None:
                    record['transport_retry'] = transport_retry
                self._write_signal_log(record)
                return dict(result, client_timing=client_timing)

        future = asyncio.run_coroutine_threadsafe(publish(), self.scheduler_loop)
        with self.scheduler_signal_futures_lock:
            self.scheduler_signal_futures.add(future)

        def finished(done: concurrent.futures.Future) -> None:
            with self.scheduler_signal_futures_lock:
                self.scheduler_signal_futures.discard(done)
            if done.cancelled() or not fatal:
                return
            error = done.exception()
            if error is not None and not self.stopping:
                self.error = error
                self.diagnostics.write(
                    'scheduler_signal_failure', event_name=event,
                    program_id=program_id, error=exception_record(error),
                )

        future.add_done_callback(finished)
        return future

    def scheduler_signal(self, **signal: Any) -> dict[str, Any]:
        """Publish one ordered event synchronously for tests and final barriers."""
        timeout_s = float(signal.get('timeout_s', 10.))
        future = self.submit_scheduler_signal(**signal, fatal=False)
        try:
            return future.result(2. * timeout_s + 1.)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError('simulator scheduler signal timed out') from None

    async def _close(self):
        self.stopping = True
        if hasattr(self, 'history_task'):
            self.history_task.cancel()
            await asyncio.gather(self.history_task, return_exceptions=True)
        with self.scheduler_signal_futures_lock:
            pending_signals = list(self.scheduler_signal_futures)
        if pending_signals:
            try:
                await asyncio.wait_for(asyncio.gather(*(
                    asyncio.wrap_future(future) for future in pending_signals
                ), return_exceptions=True), 20.)
            except asyncio.TimeoutError:
                for future in pending_signals:
                    future.cancel()
        signal_tasks = []
        if hasattr(self, "signal_tasks"):
            signal_tasks.extend(self.signal_tasks)
        elif hasattr(self, "signal_task"):
            signal_tasks.append(self.signal_task)
        for task in signal_tasks:
            task.cancel()
        await asyncio.gather(*signal_tasks, return_exceptions=True)
        if hasattr(self, 'signal_callback_tasks'):
            for inbox in self.signal_queues:
                inbox.put(None)
            await asyncio.gather(*self.signal_callback_tasks)
        tasks = list(self.requests.values())
        if hasattr(self, 'sample_task'):
            tasks.append(self.sample_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.model_io is not None:
            self.model_io.close()
        if hasattr(self, "client"):
            await self.client.aclose()
        await self.loop.shutdown_asyncgens()
        if hasattr(self, "signal_log"):
            self.signal_log.close()
        if hasattr(self, 'diagnostics'):
            self.diagnostics.close()

    async def _close_scheduler(self):
        if hasattr(self, 'scheduler_client'):
            await self.scheduler_client.aclose()

    def __exit__(self, *args):
        try:
            if self.loop.is_running():
                asyncio.run_coroutine_threadsafe(self._close(), self.loop).result(45)
                self.loop.call_soon_threadsafe(self.loop.stop)
                self.thread.join(5)
        finally:
            if self.scheduler_loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    self._close_scheduler(), self.scheduler_loop,
                ).result(20)
                self.scheduler_loop.call_soon_threadsafe(self.scheduler_loop.stop)
                self.scheduler_thread.join(5)
            self.callback_executor.shutdown(wait=True, cancel_futures=True)
            self.loop.close()
            self.scheduler_loop.close()
