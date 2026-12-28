from __future__ import annotations

import argparse
import csv
import hashlib
import ipaddress
import importlib.metadata
import json
import os
import platform
import statistics
import subprocess
import base64
import shlex
import sys
import time
import traceback
import urllib.parse
from contextlib import ExitStack, contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path
from threading import Event, Lock, Semaphore
from types import SimpleNamespace
from typing import Any

_WORKER_MODULE_STARTED_MONOTONIC = time.monotonic()
_WORKER_MODULE_STARTED_PROCESS_CPU = time.process_time()

from clawbox.cube import (
    CubeCommandExecutor, CubeSandboxClient, CubeSandboxLifecycle,
    OwnedSandboxJournal, Ownership,
)
from .arrivals import session_case_for, session_offer_offsets, session_worker_count
from .scheduler_signals import SchedulerSignals, live_tool_bridge_enabled
from .tool_completion import ToolReservations, bind_tool_completion
from .measurements import (
    ArmActivityTracker, CgroupCpuSampler, EventWriter, _record_time_span,
    aggregate_admission_queue_snapshots, build_time_spans,
    enrich_tool_execution_observations, observed_tool_concurrency, percentile,
    summarize_tool_execution_observations,
)
from .watermark import WatermarkController
from .llm_config import resolve_llm_configuration
from clawbox.replay.trace import find_recordings, load_trace
from clawbox.common.execution import CommandResult, LifecycleError

from .memory import (
    cgroup_memory_evidence,
    CgroupMemorySampler, NodeMemorySampler, NumaCgroupMemorySampler,
    LatestOnlyReporter, NumaNodeMemorySampler,
    PeriodicCallback,
)
from .clawtune_trace import ClawTuneTraceWriter
from .model_gateway import ManagedModelGateway, SessionGatewayState
from .serving_sim_client import ServingSimClient
from .serving_sim_inputs import serving_sim_case_binding
from .native_artifacts import _runtime_spans, collect_and_validate_native_tool_artifacts
from .numa_borrow import SandboxNumaBorrower, read_numa_anon_bytes
from .openclaw_driver import (
    NativeSSHConfig, NativeSSHRoute, native_ssh_host_key_alias, native_ssh_route,
    native_tool_bridge_setup_command,
    native_tool_workspace_setup_command,
    run_openclaw,
)
from .policy import PolicyCoordinator, PolicyEventExecutor, PressureReclaimRejected
from .control_timing import AgentGapTiming, monitor_gc, span, timed_lock, trace_callback, trace_scope, timing_details, worker_cyclic_gc
from .pressure import PressureControl, read_domain_oom_kills, verify_leaf_controls
from .prediction_records import PredictionRecordBuffer, compact_prediction_records
from .priority import PriorityDomain
from .snapshot_pool import WarmSnapshotPool
from .topology import place_session
from .numa_placement import CpuMonitor, SessionPlacement
from .session_binding import PeerCpuAccounting, SessionBinding, SessionResources, tool_lifecycle_lock
from .model_wait import ModelWait
from .tool_admission import ToolRoute, bind_tool_admission, native_ssh_identity_command
from .peer_resume import bind_peer_resume
from .spec_types import SessionAssignment
from .policy_control import PolicyControlServer
from .prediction import P50PredictionProvider, prediction_provider_type, prediction_requires_memory
from .admission import CreateGate, CreateSlot, DemandLedger
from .create_reservation import CreatePlan, CreateReservationEstimator
from .memory_charge import MemoryChargeSample, read_memory_charge as read_priority_memory_charge
from .runtime_model_relay import RELAY_CHECKPOINT_URL
from .ssh_credentials import generate_ssh_credentials
from .results import (
    FailureCategory, ResultEnvelope, RunStatus, failure_category_for,
    summary_arm_entry, utcnow,
)
from .spec import (
    AdmissionPolicy, AgentDriver, ExperimentArm, ExperimentSpec,
    ReclamationPolicy, RestorePolicy, expand_matrix, load_experiment,
    resolve_case_sandbox,
)


@lru_cache(maxsize=4)
def _tool_runtime_overlay_bytes(path: str, expected_sha256: str,
                                max_bytes: int) -> bytes:
    """Read and authenticate one host overlay once per Worker process."""
    source = Path(path)
    try:
        size = source.stat().st_size
    except OSError as exc:
        raise RuntimeError(f"cannot read Tool runtime overlay {source}: {exc}") from exc
    if size > max_bytes:
        raise RuntimeError(
            f"Tool runtime overlay is {size} bytes, above the configured {max_bytes}-byte limit"
        )
    data = source.read_bytes()
    observed = hashlib.sha256(data).hexdigest()
    if observed != expected_sha256:
        raise RuntimeError(
            f"Tool runtime overlay SHA256 mismatch: expected {expected_sha256}, observed {observed}"
        )
    return data


_COLLECTOR_HEALTH = r'''
import hashlib, json, socket, struct, sys
from pathlib import Path
run = Path('/run/clawtune')
if len(sys.argv) > 1:
    marker = Path('/opt/clawbox/tool-runtime-overlay.json')
    manifest = json.loads(marker.read_bytes())
    if (marker.is_symlink() or marker.stat().st_mode & 0o222 or marker.stat().st_uid != 0
            or manifest['schema_version'] != 1 or manifest['sha256'] != sys.argv[1]
            or manifest['bytes'] != int(sys.argv[2]) or len(manifest['paths']) != 7
            or not all((Path('/') / name).exists() for name in manifest['paths'])
            or manifest['bridge_sha256'] != hashlib.sha256(Path('/usr/local/bin/tool-bridge').read_bytes()).hexdigest()):
        sys.exit(1)
ready = json.loads((run / 'prewarmed').read_bytes())
if ready['prewarmed'] is not True or ready['pid'] <= 0:
    sys.exit(1)
token = (run / 'guest-collector.token').read_text().strip()
with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(2)
    client.connect(str(run / 'guest-collector.sock'))
    peer = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII'))
    if struct.unpack('iII', peer)[0] != ready['pid'] or len(token) < 32:
        sys.exit(1)
    client.sendall(json.dumps(dict(v=1, op='health', token=token)).encode() + b'\n')
    result = json.loads(client.makefile('rb').readline(1024 * 1024))
    if result['ok'] is not True or result['v'] != 1 or result['state'] != 'ready':
        sys.exit(1)
'''


def _install_tool_runtime_overlay(client, sandbox, executor, overlay, *,
                                  emit, session_id: str, bridge_options=None) -> dict[str, Any]:
    """Install the digest-pinned collector repair before any measured Tool call."""
    started = time.monotonic()
    data = _tool_runtime_overlay_bytes(
        overlay.path, overlay.sha256, overlay.max_mib * 1024 * 1024,
    )
    health = '/opt/clawtune/venv/bin/python -I -S -c ' + shlex.quote(_COLLECTOR_HEALTH)
    self_test = (
        'capabilities=$(/usr/local/bin/tool-bridge --self-test); '
        "printf %s \"$capabilities\" | grep -q '\"tool_progress_signals\":true'; "
    )
    probe = (
        'set -eu; test -s /opt/clawbox/tool-runtime-overlay.json || exit 0; '
        + f'{health} {shlex.quote(overlay.sha256)} {len(data)}; ' + self_test
    )
    if bridge_options is not None:
        probe += ('if ! pgrep -x tool-bridge >/dev/null; then ( '
                  + native_tool_bridge_setup_command(**bridge_options) + ' ); fi; ')
    probe += ('test /usr/local/bin/tool-bridge -ef "/proc/$(pgrep -x tool-bridge)/exe"; '
              + native_tool_bridge_setup_command(probe_only=True, **(bridge_options or {})))
    checked = executor.execute(probe, overlay.install_timeout_seconds)
    probe_seconds = time.monotonic() - started
    if checked.exit_code == 0 and checked.stdout == 'bridge-ready-v1':
        evidence = dict(event='tool_runtime_overlay_installed', session_id=session_id,
                        sha256=overlay.sha256, bytes=len(data), uploaded_bytes=0,
                        skipped_exact_match=True, prewarm_preserved=True, prewarm_triggered=False,
                        probe_seconds=probe_seconds, write_seconds=0., install_seconds=0.,
                        service_seconds=probe_seconds, exit_code=0)
        emit(evidence)
        return evidence
    archive = f"/tmp/clawbox-tool-runtime-overlay-{overlay.sha256[:12]}.tar.gz"
    write_started = time.monotonic()
    client.write_file(sandbox, archive, data)
    write_finished = time.monotonic()
    quoted_archive = shlex.quote(archive)
    command = (
        "set -eu; "
        f"printf '%s  %s\\n' {shlex.quote(overlay.sha256)} {quoted_archive} "
        "| sha256sum -c - >/dev/null; "
        # Templates can retain a prewarmed collector process. Stop only this
        # VM's bridge/collector before replacing their on-disk implementation;
        # otherwise the old Python modules remain live despite a valid overlay.
        "pkill -x tool-bridge 2>/dev/null || true; "
        "pkill -f '[g]uest_collector_server.py' 2>/dev/null || true; "
        "remaining=50; while pgrep -x tool-bridge >/dev/null || "
        "pgrep -f '[g]uest_collector_server.py' >/dev/null; do "
        "test $remaining -gt 0; remaining=$((remaining-1)); sleep 0.1; done; "
        "rm -f /opt/clawbox/tool-runtime-overlay.json; "
        "rm -f /run/clawtune/guest-collector.sock "
        "/run/clawtune/guest-collector.token /run/clawtune/prewarmed "
        "/var/log/clawtune-guest-collector.unavailable; "
        "rm -rf /opt/clawtune-guest/services/sidecar/src "
        "/opt/clawtune-guest/contracts /opt/clawtune-guest/tools "
        "/opt/clawbox/clawbox "
        "/opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs "
        "/opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs-0.63.2.dist-info; "
        f"tar -xzf {quoted_archive} -C /; "
        "chmod 755 /usr/local/bin/tool-bridge; "
        + self_test
        + f"rm -f {quoted_archive}; "
        'kernel_source=/lib/modules/$(uname -r)/build; test -d "$kernel_source"; '
        'zcat /proc/config.gz | cmp -s - "$kernel_source/.config"; '
        'mkdir -p /run/clawtune; '
        'helper=/opt/clawtune-guest/tools/guest_collector_; '
        'nohup env BCC_KERNEL_SOURCE="$kernel_source" XDG_CACHE_HOME=/opt/clawtune/cache '
        'PYTHONPATH=/opt/clawbox:/opt/clawtune-guest/services/sidecar/src '
        '/opt/clawtune/venv/bin/python "${helper}server.py" '
        '--socket /run/clawtune/guest-collector.sock --token-file /run/clawtune/guest-collector.token '
        '--artifact-root /var/lib/clawtune/artifacts/tool-resource '
        '--max-active "${TOOL_MAX_CONCURRENCY:-4}" --prewarm --ready-file /run/clawtune/prewarmed '
        '</dev/null >/var/log/clawtune-guest-collector.log 2>&1 & collector=$!; '
        'until test -s /run/clawtune/prewarmed; do kill -0 "$collector" || '
        '{ tail /var/log/clawtune-guest-collector.log >&2; exit 1; }; sleep 0.1; done; '
        + health
    )
    install_started = time.monotonic()
    result = executor.execute(command, overlay.install_timeout_seconds)
    finished = time.monotonic()
    evidence = {
        "event": "tool_runtime_overlay_installed",
        "session_id": session_id,
        "sha256": overlay.sha256,
        "bytes": len(data),
        "uploaded_bytes": len(data),
        "skipped_exact_match": False,
        "prewarm_preserved": False,
        "prewarm_triggered": result.exit_code == 0,
        "probe_seconds": probe_seconds,
        "write_seconds": write_finished - write_started,
        "install_seconds": finished - install_started,
        "service_seconds": finished - started,
        "exit_code": result.exit_code,
    }
    emit(evidence)
    if result.exit_code:
        raise RuntimeError(
            "Tool runtime overlay installation failed: "
            + (result.stderr or result.stdout)[-1000:]
        )
    return evidence


def _probe_restored_bridge(client, sandbox_id, executor, bridge_options, timeout, *, prefetch_endpoint):
    """Overlap independent reads. A missed speculative endpoint uses normal Cube retries."""
    with (ThreadPoolExecutor(max_workers=1, thread_name_prefix='tool-endpoint')
          if prefetch_endpoint else nullcontext()) as pool:
        pending = pool.submit(client.probe_tcp_endpoint, sandbox_id, 2222) if pool else None
        probe = executor.execute(native_tool_bridge_setup_command(
            probe_only=True, **bridge_options), timeout)
        if probe.exit_code or probe.stdout != 'bridge-ready-v1':
            return None, None
        try:
            endpoint = pending.result() if pending is not None else None
        except Exception:
            endpoint = None
        return probe, endpoint


def start_sandbox_pair(tool_lifecycle: CubeSandboxLifecycle,
                       runtime_lifecycle: CubeSandboxLifecycle):
    """Start one Tool/Runtime pair concurrently and retain per-VM timings."""
    def start_one(lifecycle: CubeSandboxLifecycle):
        started = time.time()
        service_seconds = lifecycle.start()
        return service_seconds, started, time.time()

    # The public create limit is expressed in session pairs. Starting both VMs
    # here turns gate=10 into the Cube-recommended 20 concurrent creates.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="sandbox-pair") as pool:
        tool = pool.submit(start_one, tool_lifecycle)
        runtime = pool.submit(start_one, runtime_lifecycle)
        return tool.result(), runtime.result()


def warm_runtime_ssh_route(
    runtime_executor: Any, route: NativeSSHRoute, session_id: str,
    *, attempt_limit: int = 120, timing: dict[str, Any] | None = None,
    deadline: float | None = None, cancelled=None,
) -> int:
    """Warm the long-lived Tool bridge through the proven Runtime route."""
    command = native_ssh_identity_command(route, session_id)
    last_error = ""
    for attempt in range(1, attempt_limit + 1):
        if cancelled is not None and cancelled():
            raise InterruptedError(f"SSH warmup cancelled for {session_id}")
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise TimeoutError(f"SSH warmup deadline exceeded for {session_id}: {last_error}")
        started = time.monotonic()
        detail: dict[str, Any] = {"attempt": attempt, "started_monotonic_s": started}
        try:
            result = runtime_executor.execute(command, 30 if remaining is None else min(30, remaining))
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            detail["error_type"] = type(exc).__name__
            detail["error"] = str(exc)[-1000:]
        else:
            detail["exit_code"] = result.exit_code
            detail["identity_matches"] = result.stdout.removesuffix('\n') == session_id
            if result.exit_code:
                detail["stderr"] = result.stderr[-1000:]
            last_error = f"exit={result.exit_code}: " + result.stderr[-1000:]
        detail["execute_seconds"] = time.monotonic() - started
        detail["retry_sleep_seconds"] = 0.0
        if timing is not None:
            timing.setdefault("attempt_observations", []).append(detail)
        if detail.get("exit_code") == 0 and detail.get("identity_matches"):
            return attempt
        if attempt < attempt_limit:
            sleep_started = time.monotonic()
            time.sleep(0.5)
            detail["retry_sleep_seconds"] = time.monotonic() - sleep_started
    raise RuntimeError(
        "Runtime native SSH warmup did not reach the intended Tool identity "
        f"for {session_id}: {last_error}"
    )


class ArmInfrastructureError(RuntimeError):
    """Shared controls or session cleanup can no longer preserve arm isolation."""


def _ignore_scheduler_cleanup_conflict(
        exc: Exception, *, collaboration_policy: str, session_failed: bool) -> bool:
    """Whether an off-policy terminal conflict is irrelevant to failed-session cleanup."""
    response = getattr(exc, 'response', None)
    return (
        session_failed
        and collaboration_policy == 'off'
        and getattr(response, 'status_code', None) == 409
    )


def collect_session_results(futures, *, timeout, sessions, failures, events,
                            arm_id, check_health):
    """Drain independent outcomes; only shared failures escape to arm cleanup."""
    first_failure = None
    def completed():
        pending = set(futures)
        deadline = time.monotonic() + timeout
        while pending:
            check_health()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'{len(pending)} session futures unfinished')
            done, pending = wait(pending, timeout=min(1.0, remaining),
                                 return_when=FIRST_COMPLETED)
            yield from done

    for future in completed():
        try:
            result = future.result()
        except Exception as exc:
            record = {
                "event": "session_failed",
                "session_id": f"{arm_id}-{futures[future]:04d}",
                "error": str(exc), "error_type": type(exc).__name__,
                "traceback": traceback.format_exc(),
            }
            failures.append(record)
            events.write(record)
            if isinstance(exc, ArmInfrastructureError):
                raise
            check_health()
            first_failure = first_failure or exc
        else:
            sessions.append(result)
            check_health()
    return first_failure


def classify_arm_failure(failure, *, domain_oom_kills=0, infrastructure_error=None,
                         session_failure=False):
    """Preserve overload outcomes without hiding control or cleanup failures."""
    if infrastructure_error is not None:
        return FailureCategory.INFRASTRUCTURE
    if domain_oom_kills:
        return FailureCategory.OOM
    if isinstance(failure, TimeoutError):
        return FailureCategory.TIMEOUT
    if failure is None:
        return None
    category = failure_category_for(RunStatus.FAILED, str(failure))
    if session_failure and category is FailureCategory.INFRASTRUCTURE:
        return FailureCategory.AGENT
    return category


def drain_policy_futures(pending: list[Any], lock: Any, timeout_s: float | None) -> None:
    """Observe every submitted result, including already completed failures."""
    consumed = 0
    while True:
        with lock:
            batch = pending[consumed:]
        if not batch:
            return
        for future in batch:
            future.result(timeout=timeout_s)
            consumed += 1


def ensure_worker_fd_limit(concurrency: int) -> tuple[int | None, int | None]:
    """Reserve enough descriptors for concurrent VM control and Agent streams."""
    if os.name != "posix":
        return None, None
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    required = 512 + 16 * concurrency
    if hard != resource.RLIM_INFINITY and hard < required:
        raise RuntimeError(
            "worker file-descriptor hard limit is too low for offered concurrency: "
            f"need at least {required}, hard limit is {hard}; raise LimitNOFILE/ulimit -Hn"
        )
    target = max(soft, required)
    if target != soft:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    return target, hard


@contextmanager
def worker_thread_scheduling(interval_seconds):
    """Bound interpreter handoff latency without changing admission policy."""
    previous = sys.getswitchinterval()
    sys.setswitchinterval(interval_seconds)
    try:
        yield
    finally:
        sys.setswitchinterval(previous)


@contextmanager
def creation_slot(gate, events, session_id, *, phase='sandbox_create', cancelled=None):
    """Bound a pipeline stage; allow release before the session finishes."""
    started = time.time()
    started_monotonic = time.monotonic()
    events.write({'event':phase + '_gate_wait_started','session_id':session_id})
    if cancelled is None:
        gate.acquire()
    else:
        while not cancelled.is_set():
            if gate.acquire(timeout=0.1):
                break
        else:
            raise InterruptedError(f"creation cancelled for {session_id}")
    acquired = time.time()
    acquired_monotonic = time.monotonic()
    held = True
    def release():
        nonlocal held
        if held:
            held = False
            gate.release()
            events.write({'event': phase + '_gate_released', 'session_id': session_id,
                          'held_seconds': time.monotonic()-acquired_monotonic})
    try:
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError(f"creation cancelled for {session_id}")
        events.write({'event':phase + '_gate_acquired','session_id':session_id,
                      'wait_seconds':acquired_monotonic-started_monotonic})
        yield started, acquired, release
    finally:
        release()


def policy_operation_headroom_mib(arm: ExperimentArm) -> int:
    """Charge checkpoint/restore workspace only to policies that use it."""
    if arm.policy.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE:
        return 0
    return arm.resources.checkpoint_restore_headroom_mib


def policy_progress_budget_mib(arm: ExperimentArm) -> int | None:
    """LOCAL growth may use its hard watermark, never unfunded shared capacity."""
    return arm.resources.local_memory_capacity_mib


def policy_event_workers(arm: ExperimentArm) -> int:
    """Do not let checkpoint pressure occupy every Cube lifecycle slot."""
    return (getattr(arm.resources, 'snapshot_transfer_concurrency', None)
            or arm.resources.pool_transfer_concurrency)


class OpenClawAgentUnavailable(RuntimeError):
    """The session's Runtime agent is no longer a safe checkpoint victim."""


def _network_target(endpoint: str, *, label: str) -> str:
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{label} must be an http(s) URL with a hostname")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return parsed.hostname
    return f"{address}/{32 if address.version == 4 else 128}"


def _runtime_network_deny_out(
    allow_internet_access: bool, allow_out: list[str],
) -> list[str] | None:
    """Deny default IPv4 egress only for explicitly closed Runtime arms."""
    return ["0.0.0.0/0"] if allow_out and not allow_internet_access else None


class RuntimeStatusPoller:
    """Poll a detached Runtime without coupling resident policy to callbacks."""

    def __init__(self, *, lifecycle: CubeSandboxLifecycle,
                 executor: CubeCommandExecutor, lifecycle_lock: Lock,
                 snapshot_enabled: bool) -> None:
        self.lifecycle = lifecycle
        self.executor = executor
        self.lifecycle_lock = lifecycle_lock
        self.snapshot_enabled = snapshot_enabled

    def __call__(self, command: str, timeout: float) -> CommandResult | None:
        if not self.snapshot_enabled:
            if not self.lifecycle.resident:
                return None
            return _execute_idempotent(self.executor, command, timeout)
        # Snapshot policies serialize a bounded status command with the state
        # transition. Resident policies have no transition to serialize and
        # must leave the lock available to the ModelGateway callback.
        with self.lifecycle_lock:
            if not self.lifecycle.resident:
                return None
            return _execute_idempotent(self.executor, command, timeout)

    def file_nonempty(self, path: str, timeout: float) -> bool | None:
        # A bounded native stat avoids spawning a guest process and command
        # stream every second. Serialize it with pause/restore so it never
        # holds this lock while waiting for a paused guest to become resident.
        with self.lifecycle_lock:
            if not self.lifecycle.resident:
                return None
            return self.executor.file_nonempty(path, timeout)

    def wait_for_file(self, path: str, timeout: float) -> CommandResult | None:
        """Wait inside a resident Runtime instead of issuing 5 polls/second."""
        if self.snapshot_enabled:
            raise RuntimeError(
                "a snapshot-enabled Runtime must use bounded lifecycle polling"
            )
        if not self.lifecycle.resident:
            return None
        command = (
            "while [ ! -s " + shlex.quote(path) + " ]; do sleep 1; done"
        )
        # This call intentionally occupies one Cube command stream until the
        # Agent exits.  Do not retry it: a deadline is the Agent deadline, not
        # a transient read-only probe failure.
        return self.executor.execute(command, timeout)

    def watch_file_nonempty(self, path: str, timeout: float) -> bool | None:
        return self._observe_file(path, timeout, watch=True)

    def check_file_nonempty(self, path: str, timeout: float) -> bool | None:
        return self._observe_file(path, timeout, watch=False)

    def _observe_file(self, path: str, timeout: float, *, watch: bool) -> bool | None:
        # Capture a resident generation, then release the lifecycle lock for
        # the whole watch. Holding it would prevent LLM delivery/checkpoint.
        with self.lifecycle_lock:
            if not self.lifecycle.resident:
                return None
            sandbox = self.lifecycle.sandbox
        try:
            observe = (self.executor.client.wait_file_nonempty if watch
                       else self.executor.client.file_nonempty)
            ready = observe(
                sandbox, path, timeout_s=timeout,
                **({} if watch else {'retry': False}),
            )
        except Exception:
            with self.lifecycle_lock:
                if (not self.lifecycle.resident
                        or self.lifecycle.sandbox is not sandbox):
                    return None
            raise
        with self.lifecycle_lock:
            if (not self.lifecycle.resident
                    or self.lifecycle.sandbox is not sandbox):
                return None
        return ready


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, sort_keys=True, default=str)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def atomic_marker(path: Path, digest: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="ascii") as stream:
        stream.write(digest + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _execute_idempotent(executor: Any, command: str, timeout_s: float,
                        *, attempts: int = 8) -> CommandResult:
    """Retry read-only/setup Cube command streams during high fan-out.

    Agent Tool commands never use this helper: retrying those could duplicate a
    workspace mutation.  It is reserved for idempotent readiness, validation,
    hashing, PID observation, and artifact-copy operations.
    """
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return executor.execute(command, timeout_s)
        except Exception as exc:
            last_error = exc
            if attempt < attempts:
                time.sleep(min(0.1 * (2 ** (attempt - 1)), 1.0))
    raise RuntimeError(
        f"idempotent Cube command transport failed after {attempts} attempts"
    ) from last_error


def _runtime_probe_command(agent_pid_file: str | None, *, checkpoint: bool) -> str:
    commands = []
    if checkpoint:
        commands.append(f'curl -fsS -X POST {shlex.quote(RELAY_CHECKPOINT_URL)} >/dev/null || exit 1')
    if agent_pid_file is not None:
        commands.append(f'pid=$(cat {shlex.quote(agent_pid_file)}) && '
                        "case $pid in ''|*[!0-9]*) exit 1;; esac && "
                        '[ "$pid" -gt 0 ] && kill -0 "$pid" && printf %s "$pid"')
    return '; '.join(commands)


class ExperimentWorker:
    def __init__(self, spec: ExperimentSpec, *, run_id: str, attempt_id: str,
                 task_uid: str, output_root: Path | None = None,
                 state_root: Path | None = None,
                 client: CubeSandboxClient | None = None) -> None:
        from .configuration import require_configured_node
        require_configured_node(spec.resources.target_node)
        self.spec = spec
        self.run_id = run_id
        self.attempt_id = attempt_id
        self.task_uid = task_uid
        output_base = Path(os.environ.get("CLAWBOX_OUTPUT_ROOT", spec.output.directory))
        self.output_root = output_root or output_base / run_id
        self.state_root = state_root or self.output_root
        journal = OwnedSandboxJournal(self.output_root / "owned-sandboxes.jsonl")
        self.client = client or CubeSandboxClient(
            journal=journal, request_timeout_s=spec.execution.cube_request_timeout_seconds,
            create_capacity_retry_seconds=(
                spec.execution.cube_create_capacity_retry_seconds
            ),
        )
        if self.client.journal is None:
            self.client.journal = journal
        self.results: list[ResultEnvelope] = []
        self.policy_control: PolicyControlServer | None = None
        self.model_gateway: ManagedModelGateway | None = None

    @staticmethod
    def _sandbox_create_limit(concurrency: int, configured_limit: int) -> int:
        """Return the explicit, auditable VM-pair creation concurrency."""
        return min(concurrency, configured_limit)

    @staticmethod
    def _startup_headroom_mib(
        arm: ExperimentArm,
        prediction_provider: P50PredictionProvider | None,
    ) -> int:
        """Identical lifecycle margin in every admission ablation arm."""
        return arm.resources.startup_headroom_mib

    def run(self, *, arm_ids: set[str] | None = None,
            write_summary: bool = True) -> list[ResultEnvelope]:
        from .base_cache import experiment_lease
        self._run_entered_monotonic = time.monotonic()
        self._run_entered_process_cpu = time.process_time()
        with experiment_lease(), worker_cyclic_gc(self.spec.execution.worker_cyclic_gc_enabled), timing_details(self.spec.execution.control_timing_details), monitor_gc(), worker_thread_scheduling(
                self.spec.execution.worker_thread_switch_interval_seconds):
            return self._run(arm_ids=arm_ids, write_summary=write_summary)

    def _run(self, *, arm_ids: set[str] | None = None,
             write_summary: bool = True) -> list[ResultEnvelope]:
        self.output_root.mkdir(parents=True, exist_ok=True)
        control_host = os.environ.get("CLAWBOX_CONTROL_HOST", "").strip()
        policy_port = int(os.environ.get("CLAWBOX_POLICY_PORT", "18080"))
        gateway_host = os.environ.get("CLAWBOX_MODEL_GATEWAY_HOST", control_host).strip()
        gateway_port = int(os.environ.get("CLAWBOX_MODEL_GATEWAY_PORT", "18081"))
        arms = list(expand_matrix(self.spec))
        if arm_ids is not None:
            known = {arm.arm_id for arm in arms}
            unknown = arm_ids - known
            if unknown:
                raise ValueError(f"unknown experiment arm ids: {sorted(unknown)}")
            arms = [arm for arm in arms if arm.arm_id in arm_ids]
            if not arms:
                raise ValueError("at least one experiment arm must be selected")
        self._fd_limit = ensure_worker_fd_limit(max(arm.concurrency for arm in arms))
        requires_control = any(
            arm.agent.driver is AgentDriver.OPENCLAW
            for arm in arms
        )
        if requires_control and not control_host:
            raise RuntimeError("native SSH policy control requires CLAWBOX_CONTROL_HOST")
        if requires_control and not gateway_host:
            raise RuntimeError(
                "managed ModelGateway requires CLAWBOX_MODEL_GATEWAY_HOST and "
                "CLAWBOX_MODEL_GATEWAY_PORT"
            )
        policy_context = (
            PolicyControlServer(advertise_host=control_host, advertised_port=policy_port,
                                bind_port=policy_port,
                                admission_workers=max(64, max(arm.concurrency for arm in arms)),
                                forecast_workers=self.spec.execution.policy_forecast_workers,
                                event_loop=self.spec.execution.policy_http_loop)
            if requires_control else nullcontext(None)
        )
        gateway_context = (
            ManagedModelGateway(advertise_host=gateway_host, advertised_port=gateway_port,
                                bind_port=gateway_port)
            if requires_control else nullcontext(None)
        )
        with policy_context as policy_control, gateway_context as model_gateway:
            self.policy_control = policy_control
            self.model_gateway = model_gateway
            if model_gateway is not None:
                model_gateway.wait_ready()
            for arm in arms:
                result_path = self.output_root / "arms" / f"{arm.arm_id}.json"
                marker_path = self.output_root / "arms" / f"{arm.arm_id}.complete"
                if self._completed(result_path, marker_path, arm.spec_digest):
                    self.results.append(ResultEnvelope.model_validate_json(result_path.read_text()))
                    continue
                try:
                    simulator_context = nullcontext(None)
                    if arm.inference.backend.value == "serving_sim":
                        configuration, credential = resolve_llm_configuration(arm.inference.configuration, live=False)
                        simulator_context = ServingSimClient(configuration, credential,
                            self.output_root / "serving-sim" / arm.arm_id)
                    with simulator_context as simulator:
                        self.serving_sim = simulator
                        self.results.append(self._run_arm(arm, result_path, marker_path))
                finally:
                    self.serving_sim = None
                    knowledge = getattr(self, 'host_knowledge', None)
                    if knowledge is not None and hasattr(knowledge, 'close'):
                        knowledge.close()
                    if self.policy_control is not None:
                        self.policy_control.knowledge_manager = None
            self.policy_control = None
            self.model_gateway = None
        if write_summary:
            self._write_summary()
        return self.results

    @staticmethod
    def _completed(result_path: Path, marker_path: Path, digest: str) -> bool:
        if not result_path.exists() or not marker_path.exists():
            return False
        try:
            previous = json.loads(result_path.read_text(encoding="utf-8"))
            return marker_path.read_text(encoding="ascii").strip() == digest and \
                previous["arm"]["spec_digest"] == digest and \
                previous["status"] == RunStatus.SUCCEEDED
        except (OSError, ValueError, KeyError):
            return False

    def _run_arm(self, arm: ExperimentArm, result_path: Path, marker_path: Path) -> ResultEnvelope:
        from clawbox.cube.managed_snapshot import reserve_local_budget
        arm = arm.model_copy(update={'resources': reserve_local_budget(arm.resources)})
        from .base_cache import check_experiment
        base_cache_receipt = check_experiment(arm.resources)
        started_at = utcnow()
        started = time.monotonic()
        started_process_cpu = time.process_time()
        session_cases = arm.session_cases or (arm.case,)
        tool_sandboxes = {
            resolve_case_sandbox(case, arm.sandbox).template:
            resolve_case_sandbox(case, arm.sandbox)
            for case in session_cases
        }
        template_images: dict[str, str] = {}
        for sandbox in (arm.runtime, *tool_sandboxes.values()):
            if not sandbox.image_digest:
                continue
            previous = template_images.setdefault(
                sandbox.template, sandbox.image_digest,
            )
            if previous != sandbox.image_digest:
                raise ValueError(
                    f"template {sandbox.template!r} has conflicting image digests"
                )
        def build_prediction_providers() -> dict[str, Any]:
            providers = {}
            if arm.resources.prediction_artifact and (
                arm.policy.admission is AdmissionPolicy.PREDICTED
                or arm.resources.observe_predictions
                or arm.resources.prediction_mode == 'host-live'
                or arm.execution.tool_call_cpu_policy == 'b'
                or arm.execution.mpam_class_policy is not None
            ):
                for case in session_cases:
                    tool_sandbox = resolve_case_sandbox(case, arm.sandbox)
                    providers[case.case_id] = prediction_provider_type(
                        arm.resources.prediction_mode
                    )(
                        Path(arm.resources.prediction_artifact),
                        require_memory=prediction_requires_memory(arm),
                        repository=case.repository or case.case_id,
                        sandbox_identity={
                            key: getattr(tool_sandbox, key)
                            for key in (
                                "template_id", "image_digest", "vcpu",
                                "memory_mib", "architecture",
                            )
                        },
                    )
            return providers

        startup_gate_started = time.monotonic()
        startup_gate_started_process_cpu = time.process_time()
        # Template provenance and the immutable prediction seed are independent
        # startup gates.  Run them together so neither serially extends the
        # pre-event critical path.
        with ThreadPoolExecutor(max_workers=2) as startup_pool:
            template_future = (
                startup_pool.submit(
                    self.client.validate_template_images, template_images,
                )
                if template_images else None
            )
            prediction_future = startup_pool.submit(build_prediction_providers)
            if template_future is not None:
                template_future.result()
            prediction_providers = prediction_future.result()
        self.host_knowledge = None
        self._kb_request_start = len(self.policy_control.requests) if self.policy_control else 0
        if self.policy_control is not None:
            self.policy_control.knowledge_manager = None
        if arm.resources.prediction_mode == 'host-live':
            from .knowledge.processes import ProcessKnowledgeManager, AdmissionMetadata
            from clawbox.clawtune_integration import source_revision
            tune_root = Path(os.environ.get('CLAWTUNE_ROOT', str(Path(__file__).resolve().parents[3] / 'ClawTune')))
            by_repo = {case.repository or case.case_id: prediction_providers[case.case_id] for case in session_cases}
            self.host_knowledge = ProcessKnowledgeManager(
                seed_path=arm.resources.prediction_artifact, root=self.state_root / 'kb' / arm.arm_id,
                run_id=self.run_id, attempt_id=self.attempt_id, arm_id=arm.arm_id,
                clawtune_revision=source_revision(tune_root),
                processes=arm.execution.kb_processes, queue_capacity=arm.execution.kb_queue_capacity,
                update_threads=arm.execution.kb_update_threads,
                observation_mode=arm.execution.kb_observation_mode,
                cyclic_gc_enabled=arm.execution.worker_cyclic_gc_enabled,
                thread_switch_interval_seconds=arm.execution.worker_thread_switch_interval_seconds,
                mpam_prediction=arm.execution.mpam_class_policy is not None,
                conditional_exec_eta=arm.execution.clawtune_signals.exec_eta_policy(
                    arm.inference.configuration.get('serving_sim_launch', {})).conditional,
                metadata=AdmissionMetadata(str(arm.resources.prediction_artifact),
                    {repo: provider.evaluation_sandbox_identity for repo, provider in by_repo.items()},
                    require_memory=prediction_requires_memory(arm)))
            if self.policy_control is None:
                raise RuntimeError('host-live requires the experiment policy listener')
            self.policy_control.knowledge_manager = self.host_knowledge
        startup_gate_completed = time.monotonic()
        startup_gate_completed_process_cpu = time.process_time()
        activity_tracker = ArmActivityTracker(arm.concurrency)
        events = EventWriter(
            self.output_root / "events" / f"{arm.arm_id}.jsonl",
            compact_diagnostics=arm.inference.configuration.get('serving_sim_diagnostic_detail') == 'compact',
            activity_tracker=activity_tracker,
            context={
                "run_id": self.run_id,
                "attempt_id": self.attempt_id,
                "arm_id": arm.arm_id,
            },
            session_case_ids={
                f"{arm.arm_id}-{index:04d}": session_case_for(arm, index).case_id
                for index in range(arm.concurrency)
            },
        )
        managed_store = None
        shared_borrow_mib = arm.resources.shared_memory_borrow_limit_mib
        sampler = (
            NumaCgroupMemorySampler(
                Path(arm.resources.local_memory_cgroup),
                local_capacity_bytes=arm.resources.local_memory_capacity_mib * 1024 * 1024,
                total_capacity_bytes=(arm.resources.physical_live_limit_mib or (
                    arm.resources.local_memory_capacity_mib + (shared_borrow_mib or 0)
                )) * 1024 * 1024,
                local_numa_node=(arm.resources.compute_nodes[0].numa_node
                                 if arm.resources.compute_nodes else arm.resources.local_numa_node),
                local_numa_nodes=tuple(n.numa_node for n in arm.resources.compute_nodes),
                shared_numa_node=arm.resources.warm_numa_node,
                interval_s=arm.execution.memory_sample_interval_seconds,
            )
            if arm.resources.local_memory_cgroup and (shared_borrow_mib is not None or arm.resources.compute_nodes
                or (arm.resources.local_numa_node is not None and arm.resources.local_memory_capacity_mib is not None)) else
            CgroupMemorySampler(
                Path(arm.resources.local_memory_cgroup),
                capacity_bytes=(arm.resources.local_memory_capacity_mib or
                                arm.resources.pool_memory_budget_mib) * 1024 * 1024,
                numa_node=arm.resources.local_numa_node,
                physical_limit_bytes=(arm.resources.physical_live_limit_mib * 1024**2 if arm.resources.physical_live_limit_mib else None),
                interval_s=arm.execution.memory_sample_interval_seconds,
            )
            if arm.resources.local_memory_cgroup else
            NumaNodeMemorySampler(
                arm.resources.local_numa_node,
                interval_s=arm.execution.memory_sample_interval_seconds,
            )
            if arm.resources.local_numa_node is not None and os.name != "nt"
            else NodeMemorySampler(interval_s=arm.execution.memory_sample_interval_seconds)
        )
        session_bindings: dict[str, SessionBinding] = {}
        peer_storage = arm.resources.snapshot_scheduling_storage
        peer_enabled = peer_storage is not None and peer_storage.topology == 'peer-local-ssd'
        peer_store = None
        peer_cpu = PeerCpuAccounting(peer_storage.local_roots) if peer_enabled else None
        if peer_enabled:
            from .peer_transport import PeerReplicaStore
            peer_store = PeerReplicaStore(peer_storage, emit=events.write, run_id=self.run_id,
                                          timeout_seconds=peer_storage.transfer_timeout_seconds)

        def record_pressure_pause(
            state: Any, tool_elapsed: float | None,
            runtime_elapsed: float | None, reason: str,
        ) -> None:
            # Model-response callbacks may remove waits while this event is recorded.
            request_ids = list(state.model_waits.copy())
            if state.runtime_checkpoint_decision is not None:
                events.write({'event': 'runtime_checkpoint_decision',
                              'session_id': state.session_id,
                              **state.runtime_checkpoint_decision})
            for role, lifecycle, elapsed in (
                ("tool", state.lifecycle, tool_elapsed),
                ("runtime", state.runtime_lifecycle, runtime_elapsed),
            ):
                if elapsed is None or lifecycle is None:
                    continue
                timings = lifecycle.timings
                events.write({
                    "event": "sandbox_paused",
                    "session_id": state.session_id,
                    "role": role,
                    "service_seconds": elapsed,
                    "reason": reason,
                    "request_id": request_ids[0] if len(request_ids) == 1 else None,
                    "request_ids": request_ids,
                    "snapshot_tier": lifecycle.tier.value,
                    "victim_selection": state.snapshot_victim_selection,
                    "lifecycle_timing": timings[-1] if timings else None,
                })
            if peer_enabled and placement is not None:
                events.write({'event': 'peer_cpu_sample', **peer_cpu.sample()})
                placement.suspend_pair(state.session_id, tool=state.lifecycle,
                                       runtime=state.runtime_lifecycle)
        def reclaim_local_cache() -> None:
            events.write({"event": "local_cache_reclaim_started"})
            try:
                observation = sampler.reclaim_file_cache()
            except OSError as exc:
                events.write({
                    "event": "local_cache_reclaim",
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                raise RuntimeError('LOCAL cache reclamation failed') from exc
            events.write({"event": "local_cache_reclaim", **observation})

        prediction_provider = next(iter(prediction_providers.values()), None)
        global_sampler = CgroupMemorySampler(Path(arm.resources.local_memory_cgroup),
            physical_limit_bytes=(arm.resources.physical_live_limit_mib * 1024**2 if arm.resources.physical_live_limit_mib else None),
            capacity_bytes=((arm.resources.local_memory_capacity_mib or arm.resources.pool_memory_budget_mib)
                            + (shared_borrow_mib or 0))*1024**2)
        demand_ledger = DemandLedger(sample=global_sampler.current, capacity=global_sampler.total,
                                    free_floor=arm.resources.emergency_free_memory_mib*1024**2,
                                    margin=arm.resources.admission_margin_mib*1024**2,
                                    cgroup=Path(arm.resources.local_memory_cgroup))
        initial_shared_live = 0
        initial_warm_files = 0
        if arm.resources.warm_memory_capacity_mib:
            if isinstance(sampler, NumaCgroupMemorySampler):
                initial_shared_live = sampler.tier_usage()[1]
            if arm.resources.warm_snapshot_root:
                stat = os.statvfs(arm.resources.warm_snapshot_root)
                initial_warm_files = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
        snapshot_pool = WarmSnapshotPool(
            arm.resources.warm_memory_capacity_mib * 1024 * 1024,
            borrow_capacity_bytes=(shared_borrow_mib or 0) * 1024 * 1024,
            borrow_resident_headroom_bytes=(
                arm.resources.shared_memory_resident_headroom_mib * 1024 * 1024
                if arm.resources.shared_memory_resident_headroom_mib is not None
                else None
            ),
            external_shared_live_bytes=initial_shared_live,
            external_warm_bytes=initial_warm_files,
            transfer_concurrency=arm.resources.pool_transfer_concurrency,
            snapshot_transfer_concurrency=arm.resources.snapshot_transfer_concurrency,
            transfer_timeout_seconds=arm.resources.pool_transfer_timeout_seconds,
            next_use_aware=arm.policy.snapshot_next_use_residency,
        )
        first_event_started = time.monotonic()
        first_event_started_process_cpu = time.process_time()
        events.write({
            "event": "shared_memory_pool_initialized",
            "base_template_cache": base_cache_receipt,
            "worker_startup_stage_seconds": {
                "module_to_run": max(
                    0.0, self._run_entered_monotonic
                    - _WORKER_MODULE_STARTED_MONOTONIC,
                ),
                "pre_arm": max(0.0, started - self._run_entered_monotonic),
                "arm_setup_before_gates": max(
                    0.0, startup_gate_started - started,
                ),
                "template_and_prediction_gates": max(
                    0.0, startup_gate_completed - startup_gate_started,
                ),
                "post_gate_to_first_event": max(
                    0.0, first_event_started - startup_gate_completed,
                ),
                "module_to_first_event": max(
                    0.0, first_event_started - _WORKER_MODULE_STARTED_MONOTONIC,
                ),
            },
            "worker_startup_process_cpu_seconds": {
                "module_to_run": max(
                    0.0, self._run_entered_process_cpu
                    - _WORKER_MODULE_STARTED_PROCESS_CPU,
                ),
                "arm_setup_before_gates": max(
                    0.0, startup_gate_started_process_cpu
                    - started_process_cpu,
                ),
                "template_and_prediction_gates": max(
                    0.0, startup_gate_completed_process_cpu
                    - startup_gate_started_process_cpu,
                ),
                "post_gate_to_first_event": max(
                    0.0, first_event_started_process_cpu
                    - startup_gate_completed_process_cpu,
                ),
                "arm_to_first_event": max(
                    0.0, first_event_started_process_cpu
                    - started_process_cpu,
                ),
            },
            **snapshot_pool.snapshot(),
        })
        domains = {}
        os_default = arm.execution.placement_policy == 'os_default'
        for node in (() if os_default else arm.resources.compute_nodes) or (None,):
            domain_arm = arm
            domain_sampler = sampler
            if node is not None:
                domain_arm = arm.model_copy(update={"resources": arm.resources.model_copy(update={
                    "compute_nodes": (), "local_numa_node": node.numa_node,
                    "local_memory_capacity_mib": node.memory_capacity_mib,
                    "local_memory_low_watermark_mib": node.low_watermark_mib,
                    "local_memory_high_watermark_mib": node.high_watermark_mib,
                    "pool_memory_budget_mib": arm.resources.compute_node_budget_mib(node),
                })})
                domain_sampler = NumaCgroupMemorySampler(
                    Path(arm.resources.local_memory_cgroup),
                    local_capacity_bytes=node.memory_capacity_mib * 1024 * 1024,
                    total_capacity_bytes=(arm.resources.physical_live_limit_mib or (arm.resources.local_memory_capacity_mib + (shared_borrow_mib or 0))) * 1024 * 1024,
                    local_numa_node=node.numa_node, shared_numa_node=arm.resources.warm_numa_node,
                    interval_s=arm.execution.memory_sample_interval_seconds,
                )
                if peer_enabled:
                    cold_root = str(Path(peer_storage.local_roots[node.node_id]) / 'cold')
                    Path(cold_root).mkdir(parents=True, exist_ok=True)
                    domain_arm = domain_arm.model_copy(update={'resources': domain_arm.resources.model_copy(
                        update={'cold_snapshot_root': cold_root})})
            coordinator = PolicyCoordinator(
                arm.policy, demand_ledger=demand_ledger, demand_scope=node.node_id if node else "local",
                budget_mib=domain_arm.resources.pool_memory_budget_mib,
                emergency_free_mib=arm.resources.emergency_free_memory_mib,
                operation_headroom_mib=policy_operation_headroom_mib(domain_arm),
                progress_budget_mib=policy_progress_budget_mib(domain_arm),
                startup_headroom_mib=self._startup_headroom_mib(domain_arm, prediction_provider),
                restore_growth_margin_mib=domain_arm.resources.restore_growth_margin_mib,
                os_managed_lifecycle=domain_arm.resources.lifecycle_admission == "os-managed",
                resident_capacity_accounting=domain_arm.resources.resident_capacity_accounting,
                physical_sample=(domain_sampler.admission_current
                                 if isinstance(domain_sampler, NumaCgroupMemorySampler)
                                 else domain_sampler.current),
                reclaim_cache=(reclaim_local_cache if isinstance(sampler, CgroupMemorySampler)
                               and arm.resources.proactive_cache_reclaim else None),
                on_pressure_pause=record_pressure_pause,
            )
            numa_borrower = (
                SandboxNumaBorrower(
                    Path(arm.resources.local_memory_cgroup),
                    local_node=domain_arm.resources.local_numa_node,
                    shared_node=arm.resources.warm_numa_node, shared_pool=snapshot_pool,
                    cpus=node.cpus if node else None, node_id=node.node_id if node else None,
                    cleanup_timeout_seconds=arm.resources.pool_transfer_timeout_seconds,
                ) if shared_borrow_mib is not None else None
            )
            controller = (
                WatermarkController(domain_arm, coordinator, domain_sampler, numa_borrower, events,
                                    shared_pool=snapshot_pool, node_id=node.node_id if node else None)
                if isinstance(domain_sampler, NumaCgroupMemorySampler)
                and not domain_arm.resources.resident_capacity_accounting
                and domain_arm.resources.local_memory_low_watermark_mib is not None
                and domain_arm.resources.local_memory_high_watermark_mib is not None else None
            )
            if controller is not None:
                def context_first_relief(
                    context: str, exclude: str, *, controller=controller,
                ) -> bool:
                    preferred = None
                    if context == 'active_progress':
                        with controller._lock:
                            pair = controller._lifecycles.get(exclude)
                            if pair is not None and pair[0].resident:
                                preferred = pair[0]
                    return controller._joint_relieve_pressure(
                        preferred_borrow=preferred,
                        context=context,
                        exclude=exclude,
                        reason="memory_admission" if exclude else "model_wait",
                    ) != "wait"
                coordinator.pressure_relief = context_first_relief
            domains[node.node_id if node else "local"] = SimpleNamespace(
                arm=domain_arm, sampler=domain_sampler, coordinator=coordinator, cpus=node.cpus if node else None,
                borrower=numa_borrower, controller=controller, peak_bytes=0,
            )
        if os_default and arm.resources.compute_nodes:
            # One admission budget and the inherited parent cpuset, with no
            # per-VM CPU or memory-node narrowing in B0.
            domains['local'].cpus = ','.join(n.cpus for n in arm.resources.compute_nodes)
        from .cpu_slots import SessionCpuSlots
        cpu_slots = (SessionCpuSlots(arm.execution.session_cpu_slots)
                     if arm.execution.session_cpu_slots else None)

        def session_domain(index):
            if cpu_slots is not None:
                return domains[cpu_slots.for_session(index).node_id]
            if not arm.resources.compute_nodes or os_default:
                return domains["local"]
            node = place_session(arm.resources.compute_nodes, index, arm.execution.session_compute_nodes)
            return domains[node.node_id]
        placement = None
        cpu_sampler = None
        cpu_unavailable_reason = None
        if arm.resources.local_memory_cgroup:
            cpu_cgroup = Path(arm.resources.local_memory_cgroup)
            try:
                cpu_sampler = CgroupCpuSampler(cpu_cgroup)
            except (OSError, ValueError, RuntimeError) as exc:
                cpu_unavailable_reason = str(exc)
        memory_sample_reporter = None
        if arm.resources.local_memory_cgroup:
            last_memory_log_monotonic_s = float("-inf")

            def publish_memory_sample(payload: object) -> None:
                nonlocal last_memory_log_monotonic_s
                observation, memory_by_domain = payload
                used = observation['local_used_bytes']
                available = observation['host_available_bytes']
                sample_monotonic_s = observation['observation_end_monotonic_s']
                log_sample = (
                    sample_monotonic_s - last_memory_log_monotonic_s
                    >= arm.execution.memory_log_interval_seconds
                )
                # The sampler and peak accounting still run at the configured
                # high frequency. If no consumer needs this particular point,
                # avoid the extra snapshots and JSON construction entirely.
                if not log_sample and self.serving_sim is None:
                    return
                queues = aggregate_admission_queue_snapshots(
                    domains, blocking=False,
                )
                activity = activity_tracker.snapshot()
                cpu = cpu_sampler.sample() if cpu_sampler is not None else {
                    "measurement": "unavailable",
                    "reason": cpu_unavailable_reason,
                }
                if log_sample:
                    last_memory_log_monotonic_s = sample_monotonic_s
                    pool = snapshot_pool.usage_snapshot()
                    warm_physical = None
                    if arm.resources.warm_memory_capacity_mib and arm.resources.warm_snapshot_root:
                        stat = os.statvfs(arm.resources.warm_snapshot_root)
                        warm_physical = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
                    events.write({
                        "event": "memory_sample", "local_used_bytes": used,
                        "observation_start_monotonic_s": observation['observation_start_monotonic_s'],
                        "observation_end_monotonic_s": sample_monotonic_s,
                        "sample_log_interval_seconds": arm.execution.memory_log_interval_seconds,
                        "queue_activity_snapshot": activity,
                        "admission_queue_snapshot": queues,
                        "policy_event_executor": policy_events.metrics(),
                        "cgroup_memory": cgroup_memory_evidence(Path(arm.resources.local_memory_cgroup)),
                        "numa_residency": observation.get('numa_residency'),
                        "combined_live_used_bytes": observation.get('combined_live_used_bytes', used),
                        "host_available_bytes": available,
                        "host_used_bytes": sampler.host_mem_total - available,
                        "host_used_delta_bytes": (
                            sampler.host_mem_total - available
                            - sampler.host_baseline_used
                        ),
                        "shared_live_used_bytes": observation.get('shared_live_used_bytes', 0),
                        "warm_allocated_bytes": warm_physical,
                        "warm_reserved_bytes": pool["reserved_bytes"],
                        "warm_committed_bytes": pool["committed_bytes"],
                        "warm_unreserved_growth_bytes": pool[
                            "unreserved_owned_growth_bytes"
                        ],
                        "warm_unreserved_growth_events": pool[
                            "unreserved_owned_growth_events"
                        ],
                        "warm_external_allocated_bytes": pool["external_warm_bytes"],
                        "shared_external_initial_live_bytes": pool["external_shared_live_bytes"],
                        "shared_pool_external_occupied_bytes": pool["external_occupied_bytes"],
                        "shared_borrow_reserved_bytes": pool["borrowed_bytes"],
                        "compute_pressure": placement.sample(
                            memory_by_domain=memory_by_domain, queue_by_domain=queues['per_domain'],
                            blocking=False,
                        ) if placement is not None else None,
                        **({'peer_storage_sample': peer_store.storage_sample(),
                            'peer_cpu': peer_cpu.sample()} if peer_enabled else {}),
                        "host_knowledge_process": self.host_knowledge.process_sample() if self.host_knowledge else None,
                        "cgroup_cpu": cpu,
                        "cpu_qos_usage": (
                            self._priority_domain.cpu_qos_usage_sampler.sample()
                            if self._priority_domain is not None
                            and self._priority_domain.cpu_qos_usage_sampler is not None
                            else None
                        ),
                        "observation_age_seconds": max(0., time.monotonic()-observation['observation_start_monotonic_s']),
                    })

            def queue_memory_sample(used: int, _available: int) -> None:
                # This hook stays on the evidence sampler thread, so keep it to
                # fixed-cost arithmetic and a nonblocking latest-only enqueue.
                observation = dict(sampler.last_observation)
                memory_by_domain = {}
                for key, domain in domains.items():
                    if isinstance(domain.sampler, NumaCgroupMemorySampler):
                        numa = observation['numa_residency']
                        current = sum(
                            numa['resident_bytes_by_numa'].get(node, 0)
                            for node in domain.sampler.local_numa_nodes
                        ) + numa['unattributed_bytes']
                    else:
                        current = used
                    memory_by_domain[key] = current
                    domain.peak_bytes = max(domain.peak_bytes, current)
                memory_sample_reporter.submit((observation, memory_by_domain))

            memory_sample_reporter = LatestOnlyReporter(
                publish_memory_sample, name="memory-sample-reporter",
            )
            sampler.sample_hook = queue_memory_sample
        policy_events = PolicyEventExecutor(
            workers=policy_event_workers(arm),
            preparation_spec=(arm.policy.snapshot_timing if arm.policy.gpu_prewarm == 'eta' else None),
            preparation_emit=events.write,
            on_failure=lambda failure: events.write({
                "event": "policy_executor_failed", **failure,
            }),
        )
        watermark_controller = next(iter(domains.values())).controller
        create_limit = self._sandbox_create_limit(
            arm.concurrency, arm.execution.sandbox_create_concurrency,
        )
        managed = arm.resources.lifecycle_admission == 'configured-capacity'
        create_gate = CreateGate(demand_ledger.condition, create_limit) if managed else None
        sandbox_create_gate = None if managed else Semaphore(create_limit)
        estimator = (CreateReservationEstimator(arm.resources.create_reservation)
                     if managed and arm.resources.create_reservation is not None else None)
        # Bound the entire startup pipeline through SSH/collector readiness.
        # Releasing after VM creation alone admits hundreds of unready pairs
        # that compete for CPU and memory without being reclaimable victims.
        # Match the existing warmup capacity rather than the VM-create limit.
        startup_limit = min(64, session_worker_count(arm))
        sandbox_prepare_gate = Semaphore(startup_limit)
        oom_before = None
        self._runtime_memory = None
        self._priority_domain = None
        if arm.resources.local_memory_cgroup:
            # All supported policies use neutral per-VM leaves.
            self._priority_domain = PriorityDomain(Path(arm.resources.local_memory_cgroup),
                concurrency=arm.concurrency, repetition=arm.repetition,
                legacy=False,
                qos_classes={i: session_case_for(arm, i).qos_class
                             for i in range(arm.concurrency)},
                cpu_qos_policy=arm.execution.cpu_qos_policy,
                cpu_qos_group_idle=arm.execution.cpu_qos_group_idle,
                cpu_qos_capacity_cpus=(
                    ','.join(node.cpus for node in arm.resources.compute_nodes)
                    if arm.resources.compute_nodes else None
                ),
                journal_directory=self.output_root/'priority-domains',
                topology_mode=arm.execution.tool_call_cpu_policy,
                mpam_class_policy=(arm.execution.mpam_class_policy.model_dump()
                                   if arm.execution.mpam_class_policy is not None else None),
                mpam_occupancy_interval_seconds=arm.execution.mpam_occupancy_interval_seconds,
                topology_pressure_ratio=arm.execution.tool_call_cpu_pressure_ratio,
                topology_pressure_samples=arm.execution.tool_call_cpu_pressure_samples,
                topology_pressure_duration_seconds=arm.execution.tool_call_cpu_pressure_duration_seconds,
                topology_group_max_active=arm.execution.tool_call_cpu_group_max_active,
                topology_min_duration_seconds=arm.execution.tool_call_cpu_min_duration_seconds,
                topology_duration_source=arm.execution.tool_call_cpu_duration_source,
                topology_max_utilization=arm.execution.tool_call_cpu_max_utilization,
                topology_poll_interval_seconds=arm.execution.llc_poll_interval_seconds,
                topology_include_smt=arm.execution.tool_call_cpu_include_smt,
                topology_group_order=arm.execution.tool_call_cpu_group_order,
                topology_observe_wait=arm.execution.tool_call_cpu_observe_wait,
                emit=events.write,
                placements={i: (session_domain(i).cpus,
                                session_domain(i).arm.resources.local_numa_node)
                            for i in range(arm.concurrency)}
                    if arm.execution.placement_policy not in {'os_default', 'load_aware'} else {})
            try:
                self._priority_domain.start()
                oom_before = read_domain_oom_kills(arm.resources.local_memory_cgroup)
                if arm.policy.memory_protection:
                    self._runtime_memory = PressureControl(
                        Path(arm.resources.local_memory_cgroup), mode=arm.policy.runtime_control,
                        options=arm.resources.pressure_control,
                        interval=arm.resources.runtime_poll_interval_seconds, emit=events.write)
                    self._runtime_memory.start()
                    demand_ledger.check = self._runtime_memory.check
            except BaseException:
                try:
                    if self._runtime_memory is not None:
                        self._runtime_memory.close()
                finally:
                    self._priority_domain.close()
                    policy_events.close()
                raise
        topology_sampler = (
            PeriodicCallback(self._priority_domain.sample_topology_placement,
                             interval_s=arm.execution.llc_poll_interval_seconds,
                             name='tool-cpu-placement-sampler')
            if self._priority_domain is not None and arm.execution.tool_call_cpu_policy != 'c0'
            else None
        )
        if memory_sample_reporter is not None:
            memory_sample_reporter.start()
        sampler.start()
        if topology_sampler is not None:
            topology_sampler.start()
        # One inline pause per controller can always progress. Only additional
        # pauses use these lazy workers. All domains still share the transfer gates.
        slots = snapshot_pool.snapshot_transfer_concurrency
        reclaim_pool = (ThreadPoolExecutor(max_workers=slots-1, thread_name_prefix="restore-reclaim")
                        if slots > 1 and arm.resources.memory_scheduling == 'joint' else None)
        for domain in domains.values():
            if domain.controller is not None:
                domain.controller.set_reclaim_executor(reclaim_pool)
                domain.controller.start()
        sessions: list[dict[str, Any]] = []
        session_failures: list[dict[str, Any]] = []
        failure: Exception | None = None
        infrastructure_error: Exception | None = None
        interrupted = False
        arm_started_wall = time.time()
        arm_started_monotonic = time.monotonic()
        telemetry_warmup_pool = ThreadPoolExecutor(
            max_workers=startup_limit,
            thread_name_prefix="tool-telemetry-warmup",
        )
        pool = ThreadPoolExecutor(
            max_workers=session_worker_count(arm), thread_name_prefix="agent"
        )
        arm_cancel = Event()
        offer_offsets = session_offer_offsets(arm)
        measurement_seconds = arm.execution.measurement_window_seconds
        measurement_origin = arm_started_monotonic + min(offer_offsets, default=0.)
        measurement_cutoff = None  # Open only after template preparation.
        measurement_closed = False
        def close_measurement(reason):
            nonlocal measurement_closed
            if measurement_cutoff is None or measurement_closed:
                return
            measurement_closed = True
            now = time.monotonic()
            events.write({
                'event': 'measurement_window_closed', 'reason': reason,
                'origin_monotonic_s': measurement_origin,
                'cutoff_monotonic_s': measurement_cutoff,
                'measurement_window_seconds': measurement_seconds,
                'observed_end_monotonic_s': min(now, measurement_cutoff),
                'actual_observed_seconds': max(0., min(now, measurement_cutoff) - measurement_origin),
                'cutoff_reached': now >= measurement_cutoff,
                'all_futures_terminal': bool(futures) and all(f.done() for f in futures),
            })
        futures: dict[Any, int] = {}
        from .recovery import SessionRecovery
        recovery = SessionRecovery(self.state_root / 'session-progress')
        def check_shared_health():
            try:
                sampler.check()
                if memory_sample_reporter is not None:
                    memory_sample_reporter.check()
                if topology_sampler is not None:
                    topology_sampler.check()
                policy_events.check()
                if getattr(self, "serving_sim", None) is not None:
                    self.serving_sim.check()
                if self._runtime_memory is not None:
                    self._runtime_memory.check()
                if managed_store is not None:
                    managed_store.check()
                for domain in domains.values():
                    if domain.controller is not None and domain.controller._error is not None:
                        raise domain.controller._error
                    if domain.coordinator._cache_reclaim_error is not None:
                        raise domain.coordinator._cache_reclaim_error
            except Exception as exc:
                raise ArmInfrastructureError("shared policy controller failed") from exc

        def cancel_sessions():
            nonlocal infrastructure_error
            # Cube resets pooled cpusets during bulk destruction. Stop all
            # NUMA controllers before any VM can lose its verified placement.
            # Waiting for session or reclaim futures still requires VM teardown.
            arm_cancel.set()
            controllers = [d.controller for d in domains.values() if d.controller is not None]
            for controller in controllers:
                controller.request_stop()
            for future in futures:
                future.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
            for controller in controllers:
                try:
                    controller.drain_placement()
                except Exception as exc:
                    infrastructure_error = infrastructure_error or exc
            if self._priority_domain is not None:
                self._priority_domain.begin_teardown(cancel_calls=True)
            try:
                self.client.kill_owned_sandboxes(self.task_uid)
            except Exception:
                pass  # The isolation barrier below retries and verifies cleanup.

        def run_placed_session(index):
            if cpu_slots is not None:
                with cpu_slots.lease(index) as slot:
                    details = {'session_id': f'{arm.arm_id}-{index:04d}',
                               'node_id': slot.node_id, 'cpus': slot.cpus}
                    events.write({'event': 'session_cpu_slot_acquired', **details})
                    try:
                        return run_leased_session(index)
                    finally:
                        events.write({'event': 'session_cpu_slot_released', **details})
            return run_leased_session(index)

        def run_leased_session(index):
            session_id = f'{arm.arm_id}-{index:04d}'
            previous = recovery.previous(session_id)
            if previous:
                if self.host_knowledge is not None:
                    case = session_case_for(arm, index)
                    self.host_knowledge.reserve(session_id, case.repository or case.case_id)
                return recovery.run(session_id, lambda: dispatch_session(index))
            return dispatch_session(index)

        def dispatch_session(index):
            offset = offer_offsets[index]
            if arm_cancel.wait(max(0., arm_started_monotonic+offset-time.monotonic())):
                raise InterruptedError("arm cancelled before session arrival")
            session_id = f'{arm.arm_id}-{index:04d}'
            dispatched_ns = time.monotonic_ns()
            dispatched = dispatched_ns / 1e9
            events.write({
                "event": "session_dispatched", "session_id": session_id,
                "qos_class": session_case_for(arm, index).qos_class,
                "scheduled_offset_seconds": offset,
                "dispatch_lateness_seconds": max(
                    0.0, dispatched - (arm_started_monotonic + offset)
                ),
            })
            with creation_slot(sandbox_prepare_gate, events, session_id,
                               phase='sandbox_prepare', cancelled=arm_cancel) as slot:
                # Waiting for arrival or a preparation slot has no guest side
                # effects. Persist the start only when execution can begin, so
                # an interruption does not discard untouched queued sessions.
                create_slot = (CreateSlot(create_gate, session_id, events.write, arm_cancel)
                               if create_gate is not None else None)
                try:
                    return recovery.run(session_id, lambda: run_placed_session_impl(
                        index, slot[2], dispatched_ns, create_slot))
                finally:
                    if create_slot is not None:
                        create_slot.release()

        def run_placed_session_impl(index, preparation_release, dispatched_ns, create_slot):
            session_id = f"{arm.arm_id}-{index:04d}"
            domain = session_domain(index)
            session_case = session_case_for(arm, index)
            tool_sandbox = resolve_case_sandbox(session_case, arm.sandbox)
            create_plan = CreatePlan(arm.resources, tool_sandbox, arm.runtime, estimator)
            pair_mib = create_plan.pair_mib
            started = time.monotonic()
            if placement is not None:
                offset = offer_offsets[index]
                time.sleep(max(0., arm_started_monotonic+offset-time.monotonic()))
                started = time.monotonic()
                fixed = (None if arm.execution.placement_policy == 'load_aware'
                         else
                         'local' if os_default else
                         place_session(arm.resources.compute_nodes, index,
                                       arm.execution.session_compute_nodes).node_id)
                if cpu_slots is not None:
                    fixed = cpu_slots.for_session(index).node_id
                with trace_scope('session_placement_timing', events.write, session_id):
                    key = placement.acquire(
                        session_id, vcpus=arm.runtime.vcpu+tool_sandbox.vcpu,
                        memory_mib=pair_mib, timeout=arm.execution.arm_timeout_seconds,
                        fixed=fixed, template_id=tool_sandbox.template, create_slot=create_slot,
                    )
                domain = domains[key]
            waited = time.monotonic()-started
            binding = None
            if peer_enabled:
                binding = SessionBinding(session_id, index, key, domains)
                session_bindings[session_id] = binding
            try:
                if placement is not None and not os_default:
                    selected_cpus = (cpu_slots.for_session(index).cpus
                                     if cpu_slots is not None else domain.cpus)
                    self._priority_domain.placements[index] = (selected_cpus, domain.arm.resources.local_numa_node)
                    with trace_scope('session_topology_timing', events.write, session_id):
                        self._priority_domain.configure_topology_placement(
                            index, selected_cpus, domain.arm.resources.local_numa_node,
                        )
                result = self._run_session(domain.arm, index, domain.coordinator, events,
                    policy_events, prediction_providers.get(session_case.case_id), sandbox_create_gate,
                    lambda: (binding.restore_domain if binding else domain).sampler.observe(
                        details=arm.execution.control_timing_details),
                    arm_started_wall, arm_started_monotonic,
                    snapshot_pool, domain.borrower, domain.controller,
                    creation_reserved=placement is not None,
                    create_slot=create_slot, create_plan=create_plan,
                    creation_preparation_release=preparation_release,
                    dispatched_ns=dispatched_ns,
                    offered_offset_seconds=offer_offsets[index],
                    telemetry_warmup_pool=telemetry_warmup_pool,
                    managed_store=managed_store,
                    arm_cancel=arm_cancel, session_binding=binding,
                    session_placement=placement, peer_store=peer_store, peer_cpu=peer_cpu)
                result['placement_wait_seconds'] = waited if placement is not None else 0.
                offered = arm_started_wall + offer_offsets[index]
                result['offered_to_completion_seconds'] = max(0.,
                    result['timeline']['final_agent_completion']-offered)
                if 'final_response_observed' in result['timeline']:
                    result['offered_to_final_response_seconds'] = max(0.,
                        result['timeline']['final_response_observed']-offered)
                result['compute_node'] = (binding.current if binding else None if os_default else
                    key if placement is not None else result.get('compute_node'))
                if binding is not None:
                    result.update(initial_compute_node=key, migration_count=binding.epoch,
                                  binding_transition=binding.transition)
                return result
            finally:
                if placement is not None:
                    try:
                        if binding is not None:
                            domain = binding.domain
                        with demand_ledger.condition:
                            if (session_id, 'create') in demand_ledger.claims:
                                domain.coordinator.release(session_id, pair_mib, wait_class='create')
                        domain.coordinator.release_resident_capacity(session_id)
                        placement.release(session_id)
                    except Exception as exc:
                        raise ArmInfrastructureError(
                            f"placement cleanup incomplete for {session_id}") from exc
        try:
            from clawbox.cube.managed_snapshot import SnapshotStore
            managed_store = SnapshotStore.for_experiment(arm.resources,
                self.output_root/'snapshot-store'/arm.arm_id, self.run_id,
                pool=snapshot_pool, emit=events.write,
                snapshots_enabled=arm.policy.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE)
            managed_store.start()
            settings = arm.resources.managed_snapshot
            events.write(dict(event='managed_snapshot_started', configuration=settings.model_dump(),
                              tool_access_sampling=hasattr(managed_store, 'tracker'),
                              shared_bytes=managed_store.used, compression_block_bytes=65536,
                              ssd_io=('O_DIRECT' if settings.raw_restore_io == 'direct'
                                      else 'buffered_raw_restore')))
            preparation_seconds = time.monotonic()-arm_started_monotonic
            arm_started_wall = time.time()
            arm_started_monotonic = time.monotonic()
            measurement_origin = arm_started_monotonic + min(offer_offsets, default=0.)
            measurement_cutoff = measurement_origin + measurement_seconds if measurement_seconds is not None else None
            events.write(dict(event='workload_clock_started', origin_unix_s=arm_started_wall,
                              preparation_seconds=preparation_seconds))
            if measurement_cutoff is not None:
                events.write({
                    'event': 'measurement_window_open',
                    'origin_monotonic_s': measurement_origin,
                    'origin_unix_s': arm_started_wall + min(offer_offsets, default=0.),
                    'cutoff_monotonic_s': measurement_cutoff,
                    'measurement_window_seconds': measurement_seconds,
                    'offered_schedule': [
                        {'session_id': f'{arm.arm_id}-{index:04d}',
                         'case_id': session_case_for(arm, index).case_id,
                         'group_index': index // arm.rollouts_per_case if arm.session_assignment is SessionAssignment.GROUPED else None,
                         'rollout_index': index % arm.rollouts_per_case if arm.session_assignment is SessionAssignment.GROUPED else None,
                         'scheduled_monotonic_s': arm_started_monotonic + offset,
                         'scheduled_offset_seconds': offset}
                        for index, offset in enumerate(offer_offsets)
                    ],
                })
            placement = (SessionPlacement(domains,
                cpu_overcommit=arm.execution.placement_cpu_overcommit,
                monitor=CpuMonitor({k:d.cpus for k,d in domains.items()},
                                   interval=arm.execution.memory_sample_interval_seconds),
                emit=events.write) if arm.resources.compute_nodes else None)
            futures = {
                pool.submit(run_placed_session, index): index
                for index in range(arm.concurrency)
            }
            failure = collect_session_results(
                futures, timeout=(max(0., measurement_cutoff-time.monotonic())
                                  if measurement_cutoff is not None else arm.execution.arm_timeout_seconds),
                sessions=sessions, failures=session_failures, events=events,
                arm_id=arm.arm_id, check_health=check_shared_health,
            )
            close_measurement('all_sessions_terminal')
            pool.shutdown(wait=True)
        except (KeyboardInterrupt, SystemExit):
            # ThreadPoolExecutor's context manager waits for every running
            # session before unwinding. On SIGTERM/KeyboardInterrupt that can
            # strand the CLI behind blocked VM calls and prevent lab cleanup.
            # Destroy this run's VMs first so those calls unblock, and cancel
            # sessions that have not started.
            close_measurement('interrupted')
            cancel_sessions()
            interrupted = True
            raise
        except Exception as exc:
            close_measurement('cutoff' if isinstance(exc, TimeoutError) and measurement_cutoff is not None
                              and time.monotonic() >= measurement_cutoff else 'failure')
            interrupted = True
            if isinstance(exc, ArmInfrastructureError):
                infrastructure_error = exc
            cancel_sessions()
            failure = exc
            events.write({"event": "arm_failed", "error": str(exc), "type": type(exc).__name__})
        finally:
            close_measurement('worker_finalization')
            telemetry_warmup_pool.shutdown(
                wait=not interrupted, cancel_futures=interrupted,
            )
            # Rich reporting reads live policy/queue helpers. Detach it before
            # those helpers close; the core sampler continues through VM
            # cleanup and records the complete memory series independently.
            if memory_sample_reporter is not None:
                sampler.sample_hook = None
                reporter_metrics = memory_sample_reporter.metrics()
                try:
                    reporter_metrics = memory_sample_reporter.stop()
                except Exception as exc:
                    reporter_metrics = memory_sample_reporter.metrics()
                    reporter_metrics["error"] = str(exc)
                    infrastructure_error = infrastructure_error or exc
                    failure = failure or exc
                events.write({
                    "event": "memory_sample_reporting",
                    **reporter_metrics,
                })
            for domain in domains.values():
                if domain.controller is not None:
                    domain.controller.set_reclaim_executor(None)
            if reclaim_pool is not None:
                reclaim_pool.shutdown(wait=not interrupted, cancel_futures=True)
            policy_events.close(wait=not interrupted)
            try:
                policy_events.check()
                if getattr(self, "serving_sim", None) is not None:
                    self.serving_sim.check()
            except Exception as exc:
                infrastructure_error = infrastructure_error or exc
                failure = failure or exc
            # Watermark threads call DemandLedger.check(), which delegates to
            # the shared pressure controller. Stop those readers before
            # marking the pressure controller stopped.
            for domain in domains.values():
                if domain.controller is not None:
                    try:
                        domain.controller.stop()
                    except Exception as exc:
                        infrastructure_error = infrastructure_error or exc
                        failure = failure or exc
            if self._runtime_memory is not None:
                try:
                    self._runtime_memory.close()
                except Exception as exc:
                    infrastructure_error = infrastructure_error or exc
                    failure = failure or exc
            # Isolation barrier: all session threads have ended, then kill and
            # verify every task-owned sandbox before the next arm can begin.
            cleanup_error = None
            if topology_sampler is not None:
                try:
                    topology_sampler.stop()
                except Exception as exc:
                    infrastructure_error = infrastructure_error or exc
                    failure = failure or exc
            if self._priority_domain is not None:
                self._priority_domain.begin_teardown()
            try:
                self.client.kill_owned_sandboxes(self.task_uid)
            except Exception as exc:
                cleanup_error = exc
            if (self._priority_domain is not None
                    and self._priority_domain.cpu_qos_usage_sampler is not None):
                events.write({
                    "event": "cpu_qos_usage_final",
                    "cpu_qos_usage": self._priority_domain.cpu_qos_usage_sampler.sample(),
                })
            if self._priority_domain is not None:
                try:
                    self._priority_domain.close()
                except Exception as exc:
                    cleanup_error = cleanup_error or exc
            active_tool_call_ids = (
                self._priority_domain.active_tool_call_ids()
                if self._priority_domain is not None else ()
            )
            if active_tool_call_ids:
                cleanup_error = cleanup_error or RuntimeError(
                    'LLC Tool-call CPU assignments remained after session finalization: '
                    f'{list(active_tool_call_ids)}'
                )
            if cleanup_error is None:
                if managed_store is not None:
                    try:
                        managed_store.close()
                    except Exception as exc:
                        cleanup_error = exc
                for domain in domains.values():
                    if domain.borrower is not None:
                        for sandbox_id in domain.borrower.borrowed():
                            try:
                                domain.borrower.release_destroyed(sandbox_id)
                            except RuntimeError as exc:
                                # Cube ownership cleanup already proved the VM
                                # absent. A now-empty leaf can retain file pages
                                # longer than the borrower's bounded reclaim;
                                # preserve that terminal condition without
                                # discarding the arm's performance evidence.
                                events.write({
                                    "event": "shared_reservation_cleanup_deferred",
                                    "sandbox_id": sandbox_id,
                                    "error": str(exc),
                                })
            time.sleep(arm.execution.stabilization_seconds)
            memory = sampler.stop()
            demand_ledger.close(wait=not interrupted)
            cpu_summary = (
                cpu_sampler.summary() if cpu_sampler is not None else {
                    "measurement": "unavailable",
                    "reason": cpu_unavailable_reason,
                }
            )
            events.write({"event": "memory_sampling", "observation": sampler.observe(),
                          "interval_seconds": sampler.interval_s,
                          "samples": sampler.samples()})
            if cleanup_error is not None:
                infrastructure_error = infrastructure_error or cleanup_error
                failure = failure or cleanup_error
            domain_oom_kills = 0
            if oom_before is not None:
                try:
                    domain_oom_kills = read_domain_oom_kills(arm.resources.local_memory_cgroup) - oom_before
                    if domain_oom_kills < 0:
                        raise RuntimeError("experiment memory.events reset during the run")
                except Exception as exc:
                    infrastructure_error = infrastructure_error or exc
                    failure = failure or exc
            if domain_oom_kills:
                failure = failure or RuntimeError(f'experiment cgroup OOM kills: {domain_oom_kills}')
            if memory.host_oom_kill_events:
                failure = failure or RuntimeError(
                    "host OOM kill observed during arm: "
                    f"{memory.host_oom_kill_events}"
                )
                if memory.host_oom_kill_events > domain_oom_kills:
                    infrastructure_error = infrastructure_error or RuntimeError(
                        'host OOM kills occurred outside the experiment cgroup')
            pool_budget_bytes = arm.resources.pool_memory_budget_mib * 1024 * 1024
            # The admission budget is a policy threshold, not memory.max.
            # Exceeding it is measured in every arm, including admission OFF.
        node_results = {}
        for node_id, domain in domains.items():
            c = domain.controller
            node_results[node_id] = {
                "resources": domain.arm.resources.model_dump(mode="json"),
                "admission_control": domain.coordinator.admission_metrics(),
                "gpu_signal_policy": domain.coordinator.gpu_signal_metrics(),
                "checkpoint_capacity_skips": domain.coordinator.checkpoint_capacity_skips,
                "peak_commitment_bytes": domain.coordinator.peak_commitment_bytes,
                "observed_peak_bytes": domain.peak_bytes,
                "placements": [row for row in self._priority_domain.observations
                               if row['compute_numa'] == domain.arm.resources.local_numa_node]
                              if self._priority_domain else [],
                "watermarks": {name: getattr(c, name) for name in (
                    "low", "high", "hard", "peak_local_bytes", "peak_admission_bytes", "high_crossings",
                    "high_overshoot_byte_seconds", "high_overshoot_seconds",
                    "hard_overshoot_byte_seconds", "hard_overshoot_seconds", "borrow_count",
                    "return_count", "return_release_count", "reclaim_rejection_count",
                    "checkpoint_timeout_count",
                    "low_route_fast_path_count",
                )} if c else None,
            }
        if arm.resources.compute_nodes:
            coordinators = [d.coordinator for d in domains.values()]
            coordinator = SimpleNamespace(**{
                name: sum(getattr(c, name) for c in coordinators) for name in (
                    "pause_count", "pause_service_seconds", "resume_count", "resume_service_seconds", "blocked_seconds",
                )
            }, peak_commitment_bytes=None,
                admission_metrics=lambda: {"scope": "per_compute_node", "nodes": {
                    key: value["admission_control"] for key, value in node_results.items()
                }})
            controllers = [d.controller for d in domains.values() if d.controller is not None]
            watermark_controller = SimpleNamespace(**{
                name: sum(getattr(c, name) for c in controllers) for name in (
                    "low", "high", "hard", "high_crossings", "high_overshoot_byte_seconds",
                    "high_overshoot_seconds", "hard_overshoot_byte_seconds", "hard_overshoot_seconds",
                    "borrow_count", "borrow_service_seconds", "return_count",
                    "return_release_count", "return_service_seconds",
                    "reclaim_rejection_count", "checkpoint_timeout_count",
                    "low_route_fast_path_count",
                )
            }, peak_local_bytes=memory.peak_used_delta_bytes, **{
                name: max(getattr(c, name) for c in controllers) for name in (
                    "peak_shared_live_bytes", "peak_combined_live_bytes", "peak_shared_total_bytes",
                )
            }) if controllers else None
        status = RunStatus.SUCCEEDED if failure is None else RunStatus.FAILED
        if self.host_knowledge is not None:
            atomic_json(self.output_root / 'host-knowledge' / f'{arm.arm_id}.json', {
                'summary': self.host_knowledge.summary(),
                'operations': self.host_knowledge.metrics,
                'requests': self.policy_control.requests[self._kb_request_start:],
                'policy_http_loop': self.policy_control.server.event_loop,
            })
        duration = time.monotonic() - started
        session_durations = [float(item.get("agent_jct_seconds", item["duration_seconds"]))
                             for item in sessions]
        tool_latencies = [float(value) for item in sessions for value in item["tool_latencies"]]
        tool_steps = sum(int(item["tool_steps"]) for item in sessions)
        model_steps = sum(int(item["model_steps"]) for item in sessions)
        tool_execution_observations = [
            dict(record)
            for item in sessions for record in item.get("prediction_records", [])
        ]
        observation_summary = summarize_tool_execution_observations(
            tool_execution_observations
        )
        workload_starts = [float(item["timeline"]["agent_execution_start"])
                           for item in sessions if item.get("timeline", {}).get("agent_execution_start")]
        workload_ends = [float(item["timeline"]["final_agent_completion"])
                         for item in sessions if item.get("timeline", {}).get("final_agent_completion")]
        workload_window = (max(workload_ends) - min(workload_starts)
                           if workload_starts and workload_ends else None)
        provenance = self._provenance()
        provenance.update(self._arm_provenance(arm))
        if prediction_provider is not None:
            prediction_artifacts_by_case = {}
            for case in session_cases:
                provider = prediction_providers[case.case_id]
                observations = [
                    record
                    for item in sessions
                    if item.get("case_id") == case.case_id
                    for record in item.get("prediction_records", [])
                    if record.get("execution_scope", "agent-tool") == "agent-tool"
                ]
                prediction_artifacts_by_case[case.case_id] = provider.provenance(
                    observations
                )
            provenance["prediction_artifacts_by_case"] = prediction_artifacts_by_case
            provenance["prediction_artifact"] = (
                next(iter(prediction_artifacts_by_case.values()))
                if len(prediction_artifacts_by_case) == 1 else None
            )
        peak_over_budget_bytes = (
            max(max(0, d.peak_bytes - d.arm.resources.pool_memory_budget_mib*1024**2) for d in domains.values())
            if arm.resources.compute_nodes else max(0, memory.peak_used_delta_bytes - pool_budget_bytes)
        )
        result = ResultEnvelope(
            run_id=self.run_id, attempt_id=self.attempt_id,
            sandbox_task_uid=self.task_uid,
            experiment_id=self.spec.experiment_id, arm=arm,
            provenance=provenance, status=status,
            failure_category=classify_arm_failure(failure, domain_oom_kills=domain_oom_kills,
                                                  infrastructure_error=infrastructure_error,
                                                  session_failure=bool(session_failures) and not interrupted),
            started_at=started_at, completed_at=utcnow(),
            correctness={
                "host_knowledge": self.host_knowledge.summary() if self.host_knowledge else None,
                "online_learning_valid": (all(scope['learning_valid'] for scope in self.host_knowledge.summary()['scopes'].values())
                                          if self.host_knowledge else None),
                "recovered_sessions": sum(bool(item.get('recovered_from_previous_invocation')) for item in sessions),
                "uninterrupted_timing": not any(item.get('recovered_from_previous_invocation') for item in sessions),
                "completed_sessions": sum(item.get("valid", False) for item in sessions),
                "failed_sessions": arm.concurrency - sum(item.get("valid", False) for item in sessions),
                "session_failures": session_failures,
                "arm_interrupted": interrupted,
                "validation_passed": failure is None and all(item.get("valid", False) for item in sessions),
                "native_tool_exact_id_join_rate": (
                    min(
                        float((item.get("native_tool_artifact_validation") or {})
                             .get("exact_id_join_rate", 0.0))
                        for item in sessions
                        if item.get("native_tool_artifact_validation") is not None
                    )
                    if any(item.get("native_tool_artifact_validation") is not None for item in sessions)
                    else None
                ),
                "native_tool_telemetry_loss_total": sum(
                    int((item.get("native_tool_artifact_validation") or {})
                        .get("telemetry_loss_total", 0))
                    for item in sessions
                ),
                "failure": None if failure is None else str(failure),
                "infrastructure_failure": str(infrastructure_error) if infrastructure_error else None,
                "experiment_cgroup_oom_kill_events": domain_oom_kills,
            },
            performance={
                "offered_to_final_response_endpoint": "completed_agent_stdout_received_by_host; includes completion polling and transport; excludes artifact collection, validation and cleanup",
                **{f"offered_to_final_response_p{int(q*100)}_seconds": percentile(
                    [s['offered_to_final_response_seconds'] for s in sessions
                     if 'offered_to_final_response_seconds' in s], q)
                   for q in (.5, .9, .95, .99)},
                "observed_tool_concurrency": observed_tool_concurrency(sessions),
                "observed_agent_tool_concurrency": observed_tool_concurrency(sessions, execution_scope='agent-tool'),
                "offered_to_completion_p50_seconds": percentile(
                    [s['offered_to_completion_seconds'] for s in sessions if 'offered_to_completion_seconds' in s], .5),
                "offered_to_completion_p90_seconds": percentile(
                    [s['offered_to_completion_seconds'] for s in sessions if 'offered_to_completion_seconds' in s], .9),
                "offered_to_completion_p95_seconds": percentile(
                    [s['offered_to_completion_seconds'] for s in sessions if 'offered_to_completion_seconds' in s], .95),
                "offered_to_completion_p99_seconds": percentile(
                    [s['offered_to_completion_seconds'] for s in sessions if 'offered_to_completion_seconds' in s], .99),
                "placement_wait_total_seconds": sum(s.get('placement_wait_seconds', 0.) for s in sessions),
                "duration_seconds": duration,
                "infrastructure_inclusive_duration_seconds": duration,
                "workload_window_seconds": workload_window,
                "agents_per_minute": len(sessions) / max(workload_window or duration, 1e-9) * 60,
                "success_rate": sum(item.get("valid", False) for item in sessions) / arm.concurrency,
                "steps_per_minute": (tool_steps + model_steps) / max(workload_window or duration, 1e-9) * 60,
                "experiment_cpu": cpu_summary,
                "tool_steps": tool_steps, "model_steps": model_steps,
                "jct_mean_seconds": statistics.fmean(session_durations) if session_durations else None,
                "jct_p50_seconds": percentile(session_durations, 0.50),
                "jct_p90_seconds": percentile(session_durations, 0.90),
                "jct_p95_seconds": percentile(session_durations, 0.95),
                "jct_p99_seconds": percentile(session_durations, 0.99),
                "tool_latency_mean_seconds": statistics.fmean(tool_latencies) if tool_latencies else None,
                "tool_latency_p50_seconds": percentile(tool_latencies, 0.50),
                "tool_latency_p90_seconds": percentile(tool_latencies, 0.90),
                "tool_latency_p95_seconds": percentile(tool_latencies, 0.95),
                "tool_latency_p99_seconds": percentile(tool_latencies, 0.99),
                "sandbox_create_mean_seconds": statistics.fmean(
                    [float(item["create_seconds"]) for item in sessions]) if sessions else None,
                "pause_count": coordinator.pause_count,
                "pause_service_seconds": coordinator.pause_service_seconds,
                "resume_count": coordinator.resume_count,
                "resume_service_seconds": coordinator.resume_service_seconds,
                "local_high_crossings": (
                    watermark_controller.high_crossings
                    if watermark_controller is not None else None
                ),
                "local_high_overshoot_byte_seconds": (
                    watermark_controller.high_overshoot_byte_seconds
                    if watermark_controller is not None else None
                ),
                "local_high_overshoot_seconds": (
                    watermark_controller.high_overshoot_seconds
                    if watermark_controller is not None else None
                ),
                "local_hard_overshoot_byte_seconds": (
                    watermark_controller.hard_overshoot_byte_seconds
                    if watermark_controller is not None else None
                ),
                "local_hard_overshoot_seconds": (
                    watermark_controller.hard_overshoot_seconds
                    if watermark_controller is not None else None
                ),
                "shared_memory_borrow_count": (
                    watermark_controller.borrow_count
                    if watermark_controller is not None else None
                ),
                "shared_memory_borrow_service_seconds": (
                    watermark_controller.borrow_service_seconds
                    if watermark_controller is not None else None
                ),
                "shared_memory_return_count": (
                    watermark_controller.return_count
                    if watermark_controller is not None else None
                ),
                "shared_memory_return_release_count": (
                    watermark_controller.return_release_count
                    if watermark_controller is not None else None
                ),
                "shared_memory_return_service_seconds": (
                    watermark_controller.return_service_seconds
                    if watermark_controller is not None else None
                ),
                "checkpoint_timeout_count": (
                    watermark_controller.checkpoint_timeout_count
                    if watermark_controller is not None else None
                ),
                "memory_reclaim_rejection_count": (
                    watermark_controller.reclaim_rejection_count
                    if watermark_controller is not None else None
                ),
                "low_route_fast_path_count": (
                    watermark_controller.low_route_fast_path_count
                    if watermark_controller is not None else None
                ),
                "blocked_admission_seconds": sum(d.coordinator.blocked_seconds for d in domains.values()),
                "admission_control": coordinator.admission_metrics(),
                "gpu_signal_policy": (
                    {"scope": "per_compute_node", "nodes": {
                        key: value["gpu_signal_policy"]
                        for key, value in node_results.items()
                    }}
                    if arm.resources.compute_nodes else coordinator.gpu_signal_metrics()
                ),
                "policy_event_executor": policy_events.metrics(),
                "runtime_memory_control": ({**self._runtime_memory.provenance,
                                            **self._runtime_memory.stats,
                                            "priority_cpu_weights": self._priority_domain.cpu_weights}
                                           if self._runtime_memory else {"backend": "off", "memory_protection_enabled": False}),
                "priority_sessions": {
                    priority: {
                        "offered": sum(p == priority for p in self._priority_domain.priorities.values()),
                        "completed": sum(s.get('valid', False) and s.get('priority') == priority for s in sessions),
                        "durations_seconds": [s['agent_jct_seconds'] for s in sessions
                            if s.get('valid', False) and s.get('priority') == priority],
                    } for priority in ('high', 'low')
                } if self._priority_domain else {},
                "compute_nodes": node_results,
                "placement_policy": arm.execution.placement_policy,
                "resume_policy": arm.execution.resume_policy,
                "session_migration_count": sum(binding.epoch for binding in session_bindings.values()),
                "session_binding_outcomes": {
                    key: {'compute_domain': binding.current, 'epoch': binding.epoch,
                          'transition': binding.transition}
                    for key, binding in session_bindings.items()
                },
                "template_sharing_required": arm.resources.template_base_sharing == "required",
                "session_placement_count": placement.session_placement_count if placement else 0,
                "tool_call_cpu_policy": (
                    self._priority_domain.topology_summary() if self._priority_domain else None
                ),
                "snapshot_next_use_residency": arm.policy.snapshot_next_use_residency,
                "snapshot_pool": snapshot_pool.snapshot(),
                "tool_execution_observations": tool_execution_observations,
                **observation_summary,
                "session_trace_assignment": [
                    {
                        "session_id": item.get("session_id"),
                        "case_id": item.get("case_id"),
                        "rollout_id": item.get("rollout_id"),
                        "tool_template": item.get("tool_template"),
                        "tool_workspace": item.get("tool_workspace"),
                        "trace_reference": item.get("trace_reference"),
                        "compute_node": item.get("compute_node"),
                        "priority": item.get("priority"),
                        "qos_class": item.get("qos_class"),
                    }
                    for item in sorted(sessions, key=lambda value: value["session_id"])
                ],
                "session_timelines": [item.get("timeline") for item in sessions],
            },
            memory={
                **asdict(memory),
                # No supported host uncore PMU currently converts remote NUMA
                # transactions to bytes.  Keep this explicitly unavailable;
                # kernel page-allocation events above are a separate proxy.
                "cross_numa_traffic_bytes": None,
                "cross_numa_traffic_measurement": {
                    "status": "unavailable",
                    "reason": (
                        "no qualified platform-specific host uncore PMU event "
                        "maps cross-NUMA transactions to bytes"
                    ),
                    "allocation_proxy_unit": "pages",
                    "allocation_proxy_field": "numa_allocation_event_deltas",
                },
                "admission_high_watermark_bytes": pool_budget_bytes,
                "watermark_scope": "independent_compute_nodes" if arm.resources.compute_nodes else "local",
                "overshoot_seconds_scope": "sum_of_node_seconds" if arm.resources.compute_nodes else "wall_seconds",
                "local_high_watermark_exceeded": peak_over_budget_bytes > 0,
                "peak_local_high_overshoot_bytes": peak_over_budget_bytes,
                "local_low_watermark_bytes": (
                    watermark_controller.low if watermark_controller is not None else None
                ),
                "local_high_watermark_bytes": (
                    watermark_controller.high if watermark_controller is not None else None
                ),
                "local_hard_limit_bytes": (
                    watermark_controller.hard if watermark_controller is not None else None
                ),
                "shared_memory_borrow_limit_bytes": (
                    (shared_borrow_mib or 0) * 1024 * 1024
                    if watermark_controller is not None else None
                ),
                "memory_action_selection": "context-first",
                "peak_local_tier_bytes": (
                    watermark_controller.peak_local_bytes
                    if watermark_controller is not None else None
                ),
                "peak_shared_live_bytes": (
                    watermark_controller.peak_shared_live_bytes
                    if watermark_controller is not None else None
                ),
                "peak_combined_live_bytes": (
                    watermark_controller.peak_combined_live_bytes
                    if watermark_controller is not None else None
                ),
                "peak_shared_total_bytes": (
                    watermark_controller.peak_shared_total_bytes
                    if watermark_controller is not None else None
                ),
                "peak_commitment_bytes": coordinator.peak_commitment_bytes,
            },
            artifacts={
                "events": str(events.path),
                **{
                    f"native_tool_artifacts:{item['session_id']}": str(item["native_tool_artifact_root"])
                    for item in sessions
                    if item.get("native_tool_artifact_root")
                },
                **{
                    f"policy_control:{item['session_id']}": str(item["policy_control_path"])
                    for item in sessions
                    if item.get("policy_control_path")
                },
                **{
                    f"runtime_traces:{item['session_id']}": str(item["runtime_trace_root"])
                    for item in sessions
                    if item.get("runtime_trace_root")
                },
            },
        )
        # Result first, complete marker second. A crash between them retries the
        # entire arm, never treating a partial result as complete.
        events.close()
        atomic_json(result_path, result.model_dump(mode="json"))
        if result.status is RunStatus.SUCCEEDED:
            atomic_marker(marker_path, arm.spec_digest)
        else:
            marker_path.unlink(missing_ok=True)
        return result

    def _run_session(self, arm: ExperimentArm, index: int, coordinator: PolicyCoordinator,
                     events: EventWriter, policy_events: PolicyEventExecutor,
                     prediction_provider: P50PredictionProvider | None = None,
                     sandbox_create_gate: Semaphore | None = None,
                     physical_observation: Any = None,
                     arm_started_wall: float | None = None,
                     arm_started_monotonic: float | None = None,
                     snapshot_pool: WarmSnapshotPool | None = None,
                     numa_borrower: SandboxNumaBorrower | None = None,
                     watermark_controller: WatermarkController | None = None,
                     creation_reserved: bool = False,
                     create_slot: CreateSlot | None = None,
                     create_plan: CreatePlan | None = None,
                     creation_preparation_release=None,
                      offered_offset_seconds: float | None = None,
                      telemetry_warmup_pool: ThreadPoolExecutor | None = None,
                      managed_store: Any = None,
                      arm_cancel: Event | None = None,
                      session_binding: SessionBinding | None = None,
                      session_placement: SessionPlacement | None = None,
                      peer_store=None,
                      peer_cpu=None,
                      dispatched_ns: int | None = None,
                      ) -> dict[str, Any]:
        agent_gaps = AgentGapTiming(dispatched_ns)

        def startup_event(row):
            if row['event'] in ('agent_runnable', 'final_response_observed'):
                agent_gaps.mark(row['event'])
                if create_plan.estimator is not None and priority_domain is not None:
                    create_plan.sample(row['event'], priority_domain.leaves, index)
            events.write(row)

        session_case = session_case_for(arm, index)
        tool_sandbox = resolve_case_sandbox(session_case, arm.sandbox)
        if session_case != arm.case or tool_sandbox != arm.sandbox:
            arm = arm.model_copy(update={"case": session_case, "sandbox": tool_sandbox})
        if create_plan is None:
            create_plan = CreatePlan(arm.resources, arm.sandbox, arm.runtime)
        offered_offset = (
            session_offer_offsets(arm)[index]
            if offered_offset_seconds is None else offered_offset_seconds
        )
        if arm_started_monotonic is not None:
            time.sleep(max(0.0, arm_started_monotonic + offered_offset - time.monotonic()))
        session_id = f"{arm.arm_id}-{index:04d}"
        events.write({'event': 'session_preparation_started', 'session_id': session_id,
                      'qos_class': arm.case.qos_class, 'case_id': arm.case.case_id})
        priority_domain = getattr(self, '_priority_domain', None)
        progress_control = (self._runtime_memory
                            if isinstance(self._runtime_memory, PressureControl) else None)
        def progress_event(kind, identifier):
            if kind == 'model_start':
                agent_gaps.mark(kind)
                if create_plan.estimator is not None and priority_domain is not None:
                    create_plan.sample(kind, priority_domain.leaves, index)
            if progress_control:
                progress_control.event(session_id, kind, identifier)
        verified_creation_roles = set()
        def current_local_node():
            resources = session_binding.restore_domain.arm.resources if session_binding else arm.resources
            return resources.local_numa_node

        def priority_options(role):
            if priority_domain is None:
                return {}
            def verify(sandbox_id):
                evidence = priority_domain.verify(index, role, sandbox_id)
                if session_binding is not None and role not in verified_creation_roles:
                    from .base_cache import observe_local_ssd_backing
                    observed_at = time.monotonic()
                    pids = [int(pid) for pid in (Path(evidence['cgroup'])/'cgroup.procs').read_text().split()]
                    template = arm.runtime.template if role == 'runtime' else arm.sandbox.template
                    domain = session_binding.pending or session_binding.current
                    backing = observe_local_ssd_backing(
                        arm.resources.snapshot_scheduling_storage.local_roots[domain], template, pids)
                    events.write({'event': 'created_template_backing', 'session_id': session_id,
                        'case_id': arm.case.case_id, 'role': role, 'template': template,
                        'sandbox_id': sandbox_id, 'compute_domain': domain,
                        'group_index': index // arm.rollouts_per_case if arm.session_assignment is SessionAssignment.GROUPED else None,
                        'rollout_index': index % arm.rollouts_per_case if arm.session_assignment is SessionAssignment.GROUPED else None,
                        'local_ssd_base': backing,
                        'observation_seconds': time.monotonic()-observed_at})
                    verified_creation_roles.add(role)
                if peer_cpu is not None:
                    peer_cpu.register(session_id, role, evidence['cgroup'],
                                      session_binding.pending or session_binding.current)
                cpu_idle = bool(evidence.get('cpu_qos', {}).get('cgroup', {}).get('effective_idle', 0))
                if not progress_control:
                    verify_leaf_controls(evidence['cgroup'], cpu_idle=cpu_idle)
                else:
                    restore_domain = session_binding.restore_domain if session_binding else None
                    progress_control.register(
                        session_id, role, evidence['cgroup'],
                        restore_domain.arm.resources.local_numa_node if restore_domain else arm.resources.local_numa_node,
                        restore_domain.coordinator if restore_domain else coordinator,
                        cpu_idle=cpu_idle,
                    )
                    progress_control.generation(session_id, role, sandbox_id)
                events.write({'event': 'runtime_memory_placement', 'session_id': session_id, **evidence})
                return evidence
            def prepare():
                if progress_control and (session_id, role) in progress_control.vms:
                    progress_control.transition(session_id, role)
                priority_domain.prepare(index, role)
            def charge_sample():
                # Resolve on each read, including after a restore or NUMA handoff.
                leaf = priority_domain.leaves[index, role]
                return int((leaf / 'memory.current').read_text())
            def victim_sample():
                leaf = priority_domain.leaves[index, role]
                node = current_local_node()
                inode = leaf.stat().st_ino
                anon = read_numa_anon_bytes(leaf)
                charge = int((leaf / 'memory.current').read_text())
                populated = dict(line.split() for line in (leaf / 'cgroup.events').read_text().splitlines())
                if not anon or leaf.stat().st_ino != inode:
                    raise ValueError('missing or replaced cgroup')
                return dict(inode=inode, node=node, populated=int(populated['populated']),
                            charge_bytes=charge, local_anon_bytes=anon.get(node, 0),
                            anon_bytes=sum(anon.values()), sampled_monotonic_s=time.monotonic())
            return {'cgroup_token': priority_domain.token(index, role), 'verify_cgroup': verify,
                    'victim_sample': victim_sample if arm.resources.local_numa_node is not None else None,
                    'charge_sample': (charge_sample if arm.resources.restore_growth_margin_mib is not None
                                      else None),
                    'prepare_cgroup': prepare}
        session_started = time.monotonic()
        session_started_wall = time.time()
        timeline: dict[str, Any] = {
            "session_started": session_started_wall,
            "offered_start_offset_seconds": offered_offset,
            "offered_start_unix_s": (
                arm_started_wall + offered_offset
                if arm_started_wall is not None else session_started_wall
            ),
        }
        runtime_ownership = Ownership(
            self.run_id, self.attempt_id, self.task_uid, self.spec.experiment_id,
            f"{session_id}-runtime", arm.policy.name,
        )
        tool_ownership = Ownership(
            self.run_id, self.attempt_id, self.task_uid, self.spec.experiment_id,
            f"{session_id}-tool", arm.policy.name,
        )
        inference_configuration, credential = resolve_llm_configuration(
            arm.inference.configuration, live=arm.inference.backend.value == "api",
        )
        runtime_env: dict[str, str] = arm.execution.clawtune_signals.environment()
        admission_eta = (arm.resources.prediction_mode == 'host-live'
                         and arm.execution.clawtune_signals.admission_eta)
        scheduler_launch = arm.inference.configuration.get('serving_sim_launch', {})
        gpu_scheduler_bridge = live_tool_bridge_enabled(
            requested=arm.execution.clawtune_signals.gpu_scheduler_bridge,
            backend=arm.inference.backend.value,
            collaboration=scheduler_launch.get('collaboration_policy', 'off'),
        )
        runtime_allow_out: list[str] = []
        tool_allow_out: list[str] = []
        route_epoch = 0
        if arm.execution.clawtune_signals.endpoint:
            runtime_allow_out.append(_network_target(
                arm.execution.clawtune_signals.endpoint, label='ClawTune signal endpoint'))
        ssh_config: NativeSSHConfig | None = None
        if arm.agent.driver is AgentDriver.OPENCLAW:
            runtime_env.update({
                # Runtime talks only to the Worker-owned node-routed gateway;
                # the upstream API key stays in the Worker process.
                "OPENAI_BASE_URL": "",
                "OPENCLAW_MODEL": str(inference_configuration.get("model") or ""),
                "CLAWBOX_RUN_ID": self.run_id,
                "CLAWBOX_ATTEMPT_ID": self.attempt_id,
                "CLAWBOX_TENANT_ID": os.environ.get("CLAWBOX_TENANT_ID", "default"),
                "CLAWBOX_REPO_KEY": (
                    arm.case.repository
                    or str(inference_configuration.get("repo_fingerprint") or arm.case.case_id)
                ),
            })
            for optional in ("CLAWBOX_KB_ENDPOINT", "CLAWBOX_KB_TOKEN"):
                if value := os.environ.get(optional):
                    runtime_env[optional] = value
            control_host = os.environ.get("CLAWBOX_CONTROL_HOST", "").strip()
            try:
                control_address = ipaddress.ip_address(control_host)
            except ValueError as exc:
                raise ValueError(
                    "CLAWBOX_CONTROL_HOST must be a host IP reachable from Runtime VMs"
                ) from exc
            runtime_allow_out.append(
                f"{control_address}/{32 if control_address.version == 4 else 128}"
            )
            # Toolbridge sends authenticated execution START/END directly to
            # this host. Closed-network Tools need the same narrow control
            # route as Runtime; otherwise valid commands fail with exit 125.
            tool_allow_out.append(runtime_allow_out[-1])
            # ModelGateway and PolicyControl share the host address and have
            # distinct direct listeners; Kubernetes/NodePort is not involved.
            if self.model_gateway is None:
                raise RuntimeError("managed ModelGateway is not active")
            if kb_endpoint := runtime_env.get("CLAWBOX_KB_ENDPOINT"):
                runtime_allow_out.append(_network_target(
                    kb_endpoint, label="CLAWBOX_KB_ENDPOINT",
                ))
            runtime_allow_out = list(dict.fromkeys(runtime_allow_out))
        runtime_lifecycle = CubeSandboxLifecycle(
            self.client, template=arm.runtime.template,
            node_name=arm.resources.target_node,
            ownership=runtime_ownership,
            allow_internet_access=arm.runtime.allow_internet_access,
            env_vars=runtime_env,
            network_allow_out=runtime_allow_out,
            network_deny_out=_runtime_network_deny_out(
                arm.runtime.allow_internet_access, runtime_allow_out,
            ),
            physical_observation=physical_observation,
            role="runtime",
            warm_snapshot_root=arm.resources.warm_snapshot_root,
            snapshot_storage=arm.resources.snapshot_storage,
            cold_snapshot_root=arm.resources.cold_snapshot_root,
            snapshot_pool=snapshot_pool,
            managed_snapshot_store=managed_store,
            snapshot_home_node=arm.resources.local_numa_node,
            snapshot_hot_prefetch_bytes=arm.resources.managed_snapshot.prefetch_mib('runtime')*1024**2,
            next_use_residency=arm.policy.snapshot_next_use_residency,
            default_snapshot_tier=arm.resources.default_snapshot_tier,
            snapshot_reservation_bytes=(arm.runtime.memory_mib + 256) * 1024 * 1024,
            numa_borrower=numa_borrower,
            configured_memory_bytes=arm.runtime.memory_mib * 1024 * 1024,
            **priority_options('runtime'),
            **({'storage_domain': session_binding.current,
                'storage_domain_root': arm.resources.snapshot_scheduling_storage.local_roots[session_binding.current],
                'peer_control_socket': arm.resources.snapshot_scheduling_storage.native_control_socket}
               if session_binding else {}),
        )
        ssh_credentials = generate_ssh_credentials()
        tool_env = {
            "TOOL_BRIDGE_LOG_PATH": "/var/lib/clawtune/artifacts/tool-bridge.jsonl",
            "TOOL_BRIDGE_WORKDIR": arm.sandbox.workspace,
            "TOOL_MAX_CONCURRENCY": "1",
            "CLAWBOX_GUEST_COLLECTOR_DRAIN_MS": str(arm.execution.guest_collector_drain_ms),
            # Each experiment Tool VM runs one OpenClaw execution at a time.
            # The guest reports time_running/time_enabled instead of hiding
            # visible PMU multiplexing. Host VM admission remains the separate
            # system-wide concurrency bound.
            "CLAWTUNE_PMU_ENABLED": "true",
            "CLAWTUNE_PMU_MAX_ACTIVE": "1",
            "CLAWBOX_TOOL_HOST_KEY_B64": base64.b64encode(
                ssh_credentials.host_private.encode()
            ).decode(),
            "CLAWBOX_TOOL_AUTHORIZED_KEY_B64": base64.b64encode(
                (ssh_credentials.client_public + "\n").encode()
            ).decode(),
            "TASK_ID": session_id,
            "CELL_ID": self.task_uid,
            "CLAWBOX_REPOSITORY": arm.case.repository or arm.case.case_id,
        }
        lifecycle = CubeSandboxLifecycle(
            self.client, template=arm.sandbox.template,
            node_name=arm.resources.target_node,
            ownership=tool_ownership, allow_internet_access=arm.sandbox.allow_internet_access,
            env_vars=tool_env,
            network_allow_out=tool_allow_out,
            network_deny_out=_runtime_network_deny_out(
                arm.sandbox.allow_internet_access, tool_allow_out),
            physical_observation=physical_observation,
            role="tool",
            warm_snapshot_root=arm.resources.warm_snapshot_root,
            snapshot_storage=arm.resources.snapshot_storage,
            cold_snapshot_root=arm.resources.cold_snapshot_root,
            snapshot_pool=snapshot_pool,
            managed_snapshot_store=managed_store,
            snapshot_home_node=arm.resources.local_numa_node,
            snapshot_hot_prefetch_bytes=arm.resources.managed_snapshot.hot_prefetch_mib*1024**2,
            next_use_residency=arm.policy.snapshot_next_use_residency,
            default_snapshot_tier=arm.resources.default_snapshot_tier,
            snapshot_reservation_bytes=(arm.sandbox.memory_mib + 256) * 1024 * 1024,
            numa_borrower=numa_borrower,
            configured_memory_bytes=arm.sandbox.memory_mib * 1024 * 1024,
            **priority_options('tool'),
            **({'storage_domain': session_binding.current,
                'storage_domain_root': arm.resources.snapshot_scheduling_storage.local_roots[session_binding.current],
                'peer_control_socket': arm.resources.snapshot_scheduling_storage.native_control_socket}
               if session_binding else {}),
        )
        if watermark_controller is not None:
            watermark_controller.register(session_id, lifecycle, runtime_lifecycle)
        lifetime = 0
        gateway_session: SessionGatewayState | None = None
        signals = None
        policy_session = None
        policy_drained = True
        lifetime_acquired = False
        wait_lock = Lock()
        tool_prewarm_gate = Lock()
        prewarm_stopping = Event()
        finalization_active = False
        memory_leaves: dict[str, Path] = {}

        def current_memory_samples():
            if priority_domain is None:
                return {}
            def role_charge_plan(role):
                leaf = priority_domain.leaves.get((index, role))
                if leaf is not None:
                    memory_leaves[role] = leaf
                else:
                    # Native prepare briefly removes the published leaf. Keep
                    # sampling the last verified cgroup until verify publishes
                    # the new one; absence is not a zero-memory observation.
                    leaf = memory_leaves[role]
                return str(leaf), current_local_node()
            pair_charge = MemoryChargeSample(lambda: (
                role_charge_plan('tool'), role_charge_plan('runtime')))
            return {'tool_admission': MemoryChargeSample(lambda: (role_charge_plan('tool'),)),
                    'create': pair_charge, 'restore': pair_charge}

        reservations = ToolReservations()
        resources = SessionResources(arm, coordinator, watermark_controller)
        if session_binding is not None:
            def activate_destination(destination):
                nonlocal arm, coordinator, watermark_controller, numa_borrower
                coordinator = destination.coordinator
                # Retain the case-specific Runtime/Tool fields; only domain
                # resource settings change at the authority transition.
                arm = arm.model_copy(update={'resources': destination.arm.resources})
                numa_borrower = destination.borrower
                watermark_controller = destination.controller
                resources.arm = arm
                resources.coordinator = coordinator
                resources.controller = watermark_controller
                if watermark_controller is not None:
                    watermark_controller.register(session_id, lifecycle, runtime_lifecycle)

            session_binding.lifecycles = {'runtime': runtime_lifecycle, 'tool': lifecycle}
            resume_peer_pair = bind_peer_resume(
                binding=session_binding, session_placement=session_placement,
                peer_store=peer_store, peer_cpu=peer_cpu, priority_domain=priority_domain,
                reservations=reservations, events=events, current_memory_samples=current_memory_samples,
                activate_destination=activate_destination,
            )
            runtime_lifecycle._session_resume_handler = resume_peer_pair
            lifecycle._session_resume_handler = resume_peer_pair
            runtime_lifecycle._session_binding = session_binding
            lifecycle._session_binding = session_binding

        if arm.agent.driver is AgentDriver.OPENCLAW:
            if self.model_gateway is None:
                raise RuntimeError("managed ModelGateway is not active")
            # Native OpenClaw can keep its long-lived Agent process in a VM
            # snapshot.  During a model wait, snapshot both VMs for a
            # snapshot_pause policy; Runtime is restored before the gateway
            # response is released. A fresh response ETA can prewarm both VMs before
            # that response; otherwise Tool resumes at its next SSH admission.
            runtime_snapshot_enabled = (
                arm.policy.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE
                and arm.policy.runtime_snapshot
            )

            def before_pair_idle_pause() -> None:
                try:
                    model_wait.agent_pid_before_pause = observe_openclaw_agent_pid(
                        "before_runtime_pause")
                except OpenClawAgentUnavailable as exc:
                    raise PressureReclaimRejected(
                        "Runtime agent ended before pressure checkpoint"
                    ) from exc

            def before_runtime_idle_pause() -> None:
                gateway_session.invalidate_pending_delivery()

            trace_path = (
                Path(arm.case.replay_trace_reference)
                if arm.inference.backend.value == "replay"
                and arm.case.replay_trace_reference else None
            )
            simulator_binding = (self.serving_sim.case_bindings[arm.case.case_id]
                                 if arm.inference.backend.value == "serving_sim" else {})
            signals = SchedulerSignals(
                client=self.serving_sim if arm.inference.backend.value == 'serving_sim' else None,
                binding=simulator_binding, session_id=session_id, events=events,
                collaboration=scheduler_launch.get('collaboration_policy', 'off'),
                settings=arm.execution.clawtune_signals, live_bridge=gpu_scheduler_bridge,
                exec_eta=arm.execution.clawtune_signals.exec_eta_policy(scheduler_launch),
                progress_event=progress_event,
            )
            runtime_executor = CubeCommandExecutor(
                self.client, lambda: runtime_lifecycle.sandbox, cwd=arm.runtime.workspace,
            )
            agent_pid_file = f"/state/openclaw/{session_id}/agent.pid"
            agent_pid_observations: list[dict[str, Any]] = []

            def observe_openclaw_agent_pid(phase: str, result=None) -> int | None:
                """Prove the long-lived Runtime agent remains alive across Tool lifecycle work."""
                if arm.agent.driver is not AgentDriver.OPENCLAW:
                    return None
                if result is None:
                    result = _execute_idempotent(runtime_executor,
                        _runtime_probe_command(agent_pid_file, checkpoint=False), 15)
                if result.exit_code:
                    raise OpenClawAgentUnavailable(
                        f"OpenClaw agent PID is not alive during {phase}: {result.stderr[-500:]}"
                    )
                try:
                    pid = int(result.stdout.strip())
                    if pid <= 0 or not result.stdout.strip().isdecimal():
                        raise ValueError('invalid PID')
                except ValueError as exc:
                    raise OpenClawAgentUnavailable(
                        f"OpenClaw agent PID was invalid during {phase}: {result.stdout!r}"
                    ) from exc
                agent_pid_observations.append({"phase": phase, "pid": pid})
                events.write({
                    "event": "openclaw_agent_pid_observed", "session_id": session_id,
                    "phase": phase, "pid": pid, "alive": True,
                })
                return pid

            model_wait = ModelWait(
                session_id=session_id, session=resources, runtime_lifecycle=runtime_lifecycle,
                lifecycle=lifecycle, runtime_snapshot_enabled=runtime_snapshot_enabled,
                session_binding=session_binding, events=events, policy_events=policy_events,
                signals=signals, timeline=timeline, wait_lock=wait_lock,
                tool_prewarm_gate=tool_prewarm_gate, prewarm_stopping=prewarm_stopping,
                arm_cancel=arm_cancel, progress_event=progress_event,
                restore=self._restore_with_one_victim,
                reconnect_relay=lambda: _execute_idempotent(
                    runtime_executor, _runtime_probe_command(
                        agent_pid_file if arm.agent.driver is AgentDriver.OPENCLAW else None,
                        checkpoint=True), 10,
                ),
                observe_openclaw_agent_pid=observe_openclaw_agent_pid,
                # The Tool bridge requires the route and KB environment created during setup.
                prepare_restored_tool=lambda **kw: prewarm_restored_tool(**kw),
            )
            gateway_session = self.model_gateway.register(
                session_id=session_id,
                store_path=self.output_root / "model-gateway" / f"{session_id}.json",
                mode=arm.inference.backend.value,
                trace=trace_path,
                time_scale=float(inference_configuration.get("time_scale", 1.0)),
                max_model_steps=inference_configuration.get("max_model_steps"),
                # The supervisor's arm deadline is the authoritative limit.
                # A model response may be intentionally held for admission
                # longer than the gateway's historical 600-second default.
                request_timeout_s=max(
                    120, arm.execution.arm_timeout_seconds + 60,
                ),
                tool_transport_timeout_s=max(
                    120, arm.execution.arm_timeout_seconds + 60,
                ),
                replay_tool_timeout_multiplier=(
                    arm.execution.replay_tool_timeout_multiplier
                ),
                content_retention=(
                    arm.execution.model_request_content_retention
                ),
                upstream_base_url=str(inference_configuration.get("base_url") or "") or None,
                upstream_api_key=credential or None,
                upstream_model=str(inference_configuration.get("model") or "") or None,
                serving_sim=getattr(self, "serving_sim", None),
                serving_sim_trace_id=simulator_binding.get("trace_id"),
                serving_sim_model_calls=simulator_binding.get("model_calls"),
                serving_sim_allow_background=simulator_binding.get("allow_background_execution", False),
                on_model_signal=model_wait.on_model_signal,
                on_request_started=model_wait.on_model_request_started,
                before_response_ready=model_wait.before_model_response_ready,
            )
            gateway_session.on_response_delivered = lambda: agent_gaps.mark('model_response_delivered')
            runtime_env["CLAWBOX_MODEL_GATEWAY_TOKEN"] = gateway_session.token
            # CubeSandboxLifecycle snapshots env_vars at construction time.
            # The per-session gateway token is created later so callbacks can
            # capture both lifecycles; copy it into the lifecycle payload
            # before the Runtime VM is materialized.
            runtime_lifecycle.env_vars["CLAWBOX_MODEL_GATEWAY_TOKEN"] = (
                gateway_session.token
            )
        # Delay coordinator registration until every pre-VM validation and
        # per-session gateway registration has succeeded.  Otherwise a bad
        # replay path or gateway setup error can leave a non-existent session
        # occupying policy state even though the main cleanup block was never
        # entered.
        session_state = coordinator.register(session_id, lifecycle)
        coordinator.register_runtime(
            session_id, runtime_lifecycle,
            before_pair_pause=(
                before_pair_idle_pause
                if gateway_session is not None else None
            ),
            before_pause=(
                before_runtime_idle_pause
                if gateway_session is not None else None
            ),
        )
        kb_env = {
            'CLAWBOX_RETAIN_CLAUSE_TELEMETRY': (
                '1' if arm.execution.retain_clause_telemetry_artifacts else '0'
            ),
            'CLAWBOX_RETAIN_PMU_ARTIFACTS': (
                '1' if arm.execution.retain_standalone_pmu_artifacts else '0'
            ),
            'CLAWBOX_RETAIN_RESOURCE_TIMELINES': (
                '1' if arm.execution.retain_tool_resource_timelines else '0'
            ),
        }
        try:
            if arm.resources.prediction_mode == 'host-live':
                self.host_knowledge.reserve(session_id, arm.case.repository or arm.case.case_id)
                policy_session = self.policy_control.reserve(session_id)
                kb_env = {
                    'CLAWBOX_REPOSITORY': arm.case.repository or arm.case.case_id,
                    'CLAWTUNE_HOST_KB_ENDPOINT': policy_session.url,
                    'CLAWTUNE_HOST_KB_TOKEN': policy_session.token,
                    'CLAWTUNE_HOST_KB_SESSION_ID': session_id,
                    'CLAWTUNE_HOST_KB_TIMEOUT_SECONDS': str(arm.execution.kb_http_timeout_seconds),
                    'CLAWBOX_KB_OBSERVATION_RETRIES': str(arm.execution.kb_observation_retries),
                    'CLAWBOX_RETAIN_CLAUSE_TELEMETRY': '1' if arm.execution.retain_clause_telemetry_artifacts else '0',
                    'CLAWBOX_RETAIN_PMU_ARTIFACTS': '1' if arm.execution.retain_standalone_pmu_artifacts else '0',
                    'CLAWBOX_RETAIN_RESOURCE_TIMELINES': '1' if arm.execution.retain_tool_resource_timelines else '0',
                }
                lifecycle.env_vars.update(kb_env)
                runtime_lifecycle.env_vars.update(kb_env)
                if (gpu_scheduler_bridge
                        and arm.execution.clawtune_signals.runtime_session_signals):
                    scheduler_signal_env = {
                        'CLAWTUNE_SIGNAL_ENDPOINT': (
                            policy_session.url.rstrip('/') + '/v1/signals'
                        ),
                        'CLAWTUNE_SIGNAL_TOKEN': policy_session.token,
                        # Runtime Session snapshots are optional because one
                        # sidecar per VM can otherwise create a high-rate host
                        # control stream. Tool progress enters independently
                        # from the authoritative Tool VM.
                        'CLAWTUNE_SIGNAL_TOOL_EVENTS': 'false',
                    }
                    runtime_env.update(scheduler_signal_env)
                    runtime_lifecycle.env_vars.update(scheduler_signal_env)
            if lifetime:
                coordinator.acquire_capacity(
                    session_id, lifetime, arm.execution.arm_timeout_seconds,
                )
                lifetime_acquired = True
            pair_reservation = None
            create_slots = ExitStack()
            try:
                if not lifetime:
                    pair_amount = create_plan.pair_mib
                    pair_wait = 0.0 if creation_reserved else coordinator.acquire(
                        session_id, pair_amount, arm.execution.arm_timeout_seconds,
                        wait_class="create", create_slot=create_slot,
                    )
                    pair_reservation = pair_amount
                if create_slot is not None:
                    create_slots.callback(create_slot.release)
                    if not creation_reserved:
                        create_slot.report_acquired()
                    timeline['sandbox_create_gate_wait_start'] = create_slot.started
                    timeline['sandbox_create_gate_acquired'] = create_slot.acquired
                else:
                    events.write({'event': 'session_create_ready', 'session_id': session_id})
                if sandbox_create_gate is not None:
                    slot = create_slots.enter_context(creation_slot(
                        sandbox_create_gate, events, session_id, cancelled=arm_cancel))
                    timeline['sandbox_create_gate_wait_start'] = slot[0]
                    timeline['sandbox_create_gate_acquired'] = slot[1]
                if creation_preparation_release is not None and arm.agent.driver is not AgentDriver.OPENCLAW:
                    creation_preparation_release()
                if arm_cancel is not None and arm_cancel.is_set():
                    raise InterruptedError(f"creation cancelled for {session_id}")
                timeline["sandbox_create_start"] = time.time()
                (
                    (tool_create_s, timeline["tool_create_start"], timeline["tool_ready"]),
                    (runtime_create_s, timeline["runtime_create_start"], timeline["runtime_ready"]),
                ) = start_sandbox_pair(lifecycle, runtime_lifecycle)
                pair_setup_started = time.monotonic_ns()
                # Native Cube cgroup leaves do not exist until each sandbox is
                # created and verified. Register physical-memory readers only
                # after both leaves have been published; configured-capacity
                # admission above does not need these measurements.
                if self._priority_domain is not None:
                    memory_samples = current_memory_samples()
                    coordinator.register_memory(
                        session_id,
                        tool=memory_samples['tool_admission'], lifecycle=memory_samples['create'],
                    )
                pair_memory_registered = time.monotonic_ns()
                tool_create_reservation_wait = 0.0 if lifetime else pair_wait
                runtime_create_reservation_wait = 0.0
                events.write({"event": "sandbox_created", "session_id": session_id,
                              "role": "tool", "service_seconds": tool_create_s,
                              "materialization_reservation_mib": create_plan.amounts['tool'],
                              "materialization_reservation_wait_seconds": tool_create_reservation_wait,
                              "lifecycle_timing": lifecycle.timings[-1],
                              "sandbox_id": self.client.sandbox_id(lifecycle.sandbox)})
                setup_route = None
                pair_endpoint_started = time.monotonic_ns()
                pair_endpoint_finished = pair_endpoint_started
                pair_network_finished = pair_endpoint_started
                if arm.agent.driver is AgentDriver.OPENCLAW:
                    tool_endpoint = self.client.get_tcp_endpoint(lifecycle.sandbox, 2222)
                    route_epoch += 1
                    setup_route = native_ssh_route(tool_endpoint, epoch=route_epoch)
                    try:
                        endpoint_address = ipaddress.ip_address(setup_route.host)
                    except ValueError as exc:
                        raise RuntimeError(
                            f"CubeSandbox returned a non-IP TCP endpoint host: {setup_route.host!r}"
                        ) from exc
                    pair_endpoint_finished = time.monotonic_ns()
                    runtime_lifecycle.ensure_network_allow_out(
                        f"{endpoint_address}/{32 if endpoint_address.version == 4 else 128}"
                    )
                    pair_network_finished = time.monotonic_ns()
                timeline["sandbox_ready"] = max(
                    timeline["tool_ready"], timeline["runtime_ready"], time.time(),
                )
                events.write({"event": "sandbox_created", "session_id": session_id,
                              "role": "runtime", "service_seconds": runtime_create_s,
                              "materialization_reservation_mib": create_plan.amounts['runtime'],
                              "materialization_reservation_wait_seconds": runtime_create_reservation_wait,
                              "lifecycle_timing": runtime_lifecycle.timings[-1],
                              "sandbox_id": self.client.sandbox_id(runtime_lifecycle.sandbox)})
                events.write({
                    "event": "pair_ready", "session_id": session_id,
                    "service_seconds": max(tool_create_s, runtime_create_s),
                    "tool_sandbox_id": self.client.sandbox_id(lifecycle.sandbox),
                    "runtime_sandbox_id": self.client.sandbox_id(runtime_lifecycle.sandbox),
                })
                events.write({'event': 'pair_setup_timing', 'session_id': session_id,
                              'start_ns': pair_setup_started,
                              'memory_registered_ns': pair_memory_registered,
                              'endpoint_started_ns': pair_endpoint_started,
                              'endpoint_finished_ns': pair_endpoint_finished,
                              'network_finished_ns': pair_network_finished,
                              'completed_ns': time.monotonic_ns()})
            finally:
                try:
                    if pair_reservation is not None:
                        # Release the pair's create claim on partial failure too.
                        coordinator.release(session_id, pair_reservation, wait_class="create")
                finally:
                    create_slots.close()
            create_s = max(
                0.0, timeline["sandbox_ready"] - timeline["sandbox_create_start"],
            )
            executor = CubeCommandExecutor(self.client, lambda: lifecycle.sandbox, cwd=arm.sandbox.workspace)
            replay_testbed = (arm.inference.backend.value in {'replay', 'serving_sim'}
                              and arm.sandbox.workspace == '/testbed')
            system_python = arm.case.case_id in arm.execution.replay_system_python_cases
            bridge_options = dict(
                knowledge_environment=kb_env, replay_testbed=replay_testbed,
                replay_system_python=system_python,
                require_progress_events=arm.policy.runtime_control.adaptive or admission_eta,
                require_tool_progress_signals=gpu_scheduler_bridge,
                command_timeout_seconds=arm.execution.command_timeout_seconds,
                guest_collector_drain_ms=arm.execution.guest_collector_drain_ms,
                kb_observation_mode=arm.execution.kb_observation_mode,
                apt_cache_proxy_url=arm.execution.apt_cache_proxy_url,
                pypi_cache_index_url=arm.execution.pypi_cache_index_url,
                allow_internet_access=arm.sandbox.allow_internet_access,
            )

            def check_environment(role, guest, guest_executor):
                if not guest.preflight_command:
                    return
                preflight = guest_executor.execute(guest.preflight_command, arm.execution.command_timeout_seconds)
                events.write({"event": "task_environment_checked", "session_id": session_id, "role": role,
                              "exit_code": preflight.exit_code,
                              "stdout": preflight.stdout[-16000:], "stderr": preflight.stderr[-16000:]})
                if preflight.exit_code != 0:
                    raise RuntimeError(f"{role} environment preflight failed: " +
                                       (preflight.stderr or preflight.stdout)[-2000:])

            overlay_preserved = False
            if arm.execution.tool_runtime_overlay is not None:
                with ThreadPoolExecutor(max_workers=1, thread_name_prefix='tool-overlay') as pool:
                    installation = pool.submit(
                        _install_tool_runtime_overlay, self.client, lifecycle.sandbox, executor,
                        arm.execution.tool_runtime_overlay, emit=events.write, session_id=session_id,
                        bridge_options=bridge_options if setup_route is not None else None,
                    )
                    check_environment('runtime', arm.runtime, runtime_executor)
                    overlay_preserved = installation.result()['skipped_exact_match']
            else:
                check_environment('runtime', arm.runtime, runtime_executor)
            check_environment('tool', arm.sandbox, executor)
            pending_endpoint = None

            def resolve_native_ssh_route(phase: str) -> NativeSSHRoute:
                """Resolve CubeSandbox's current route at an operation boundary."""
                nonlocal route_epoch, ssh_config, pending_endpoint
                if lifecycle.sandbox is None:
                    raise RuntimeError("native SSH route requested before Tool start")
                pending, pending_endpoint = pending_endpoint, None
                if pending is not None and pending[0] == route_version():
                    endpoint = pending[1]
                else:
                    endpoint = self.client.get_tcp_endpoint(lifecycle.sandbox, 2222, speculative=phase == 'prewarm')
                route_epoch += 1
                route = native_ssh_route(endpoint, epoch=route_epoch)
                try:
                    endpoint_address = ipaddress.ip_address(route.host)
                except ValueError as exc:
                    raise RuntimeError(
                        f"CubeSandbox returned a non-IP TCP endpoint host: {route.host!r}"
                    ) from exc
                endpoint_cidr = (
                    f"{endpoint_address}/{32 if endpoint_address.version == 4 else 128}"
                )
                added_endpoint_host = runtime_lifecycle.ensure_network_allow_out(endpoint_cidr)
                if ssh_config is not None:
                    # OpenClaw captured its SSH target when run_openclaw was
                    # constructed. This local descriptor is updated only for
                    # the later Worker-owned artifact collection SSH call;
                    # per-admission Agent routing comes from the shim response.
                    ssh_config = replace(ssh_config, target=route.target)
                events.write({
                    "event": "native_ssh_endpoint_resolved", "session_id": session_id,
                    "sandbox_id": route.sandbox_id, "container_port": route.container_port,
                    "endpoint_epoch": route.epoch, "host": route.host, "port": route.port,
                    "tcp_endpoint": endpoint.address, "phase": phase,
                    "runtime_endpoint_host_allowlisted": endpoint_cidr,
                    "runtime_endpoint_host_allowlist_added": added_endpoint_host,
                    "source": "cubesandbox_tcp_endpoint",
                })
                return route

            def route_version():
                if not lifecycle.resident or lifecycle.sandbox is None:
                    raise LifecycleError('Tool is unavailable for SSH routing')
                return self.client.sandbox_id(lifecycle.sandbox), lifecycle._generation, route_epoch

            route_cache = ToolRoute(setup_route, route_version)
            identity_pool = (telemetry_warmup_pool if setup_route is not None
                             and session_binding is None else None)

            def prewarm_restored_tool(*, request_id: str) -> None:
                if setup_route is None:
                    prepare_restored_tool(request_id=request_id)
                    return
                route_cache.prewarm(prepare_restored_tool, resolve_native_ssh_route,
                                    runtime_executor, session_id, request_id,
                                    arm.execution.command_timeout_seconds, events, pool=identity_pool,
                                    defer_identity=session_binding is not None)

            def prepare_restored_tool(*, execution_id: str | None = None,
                                      request_id: str | None = None) -> None:
                """Ready a restored Tool for either GPU prewarm or command admission."""
                nonlocal pending_endpoint
                pending_endpoint = None
                speculative = request_id is not None and setup_route is not None
                attempts = 1 if speculative else 30
                bridge_ready_started = time.monotonic()
                bridge_error: Exception | None = None
                bridge_result = None
                before = route_version()
                if setup_route is not None and before[0] == setup_route.sandbox_id:
                    try:
                        bridge_result, endpoint = _probe_restored_bridge(
                            self.client, before[0], executor, bridge_options, 3 if speculative else 60,
                            prefetch_endpoint=identity_pool is None and not (speculative and session_binding is not None),
                        )
                    except Exception as exc:
                        bridge_error = exc
                    else:
                        if before != route_version():
                            raise LifecycleError('Tool changed during restore probe')
                        if endpoint is not None:
                            pending_endpoint = before, endpoint
                read_only = bridge_result is not None
                for bridge_attempt in range(1, attempts + 1):
                    if read_only:
                        break
                    try:
                        candidate = executor.execute(
                            native_tool_bridge_setup_command(
                                **bridge_options, restart=bridge_attempt in (
                                    1 if setup_route is not None else 2, 10, 20,
                                ),
                            ),
                            3 if speculative else 60,
                        )
                        if candidate.exit_code == 0:
                            bridge_result = candidate
                            break
                        bridge_error = RuntimeError(
                            "bridge setup exited "
                            f"{candidate.exit_code}: {candidate.stderr[-1000:]}"
                        )
                    except Exception as exc:
                        bridge_error = exc
                    if bridge_attempt < attempts:
                        time.sleep(0.5)
                if bridge_result is None:
                    raise RuntimeError(
                        "Tool telemetry bridge did not recover after restore "
                        f"within {attempts} readiness attempts; last error: "
                        f"{type(bridge_error).__name__}: {bridge_error}"
                    ) from bridge_error
                events.write({
                    "event": "tool_restore_ready", "session_id": session_id,
                    **({"execution_id": execution_id} if execution_id is not None else {}),
                    **({"request_id": request_id} if request_id is not None else {}),
                    "attempts": bridge_attempt,
                    "read_only": read_only,
                    "endpoint_prefetched": identity_pool is not None or pending_endpoint is not None,
                    "service_seconds": time.monotonic() - bridge_ready_started,
                })
                coordinator.observe_restore_ready(session_id, 'tool', time.monotonic() - bridge_ready_started)

            exit_mismatches = 0
            model_steps = 0
            tool_latencies: list[float] = []
            prediction_records: list[dict[str, Any]] = []
            session_prediction_provenance: dict[str, Any] | None = None
            prediction_buffer = PredictionRecordBuffer()
            observed_by_execution: dict[str, Any] = {}
            trace_writer = ClawTuneTraceWriter(
                self.output_root, run_id=self.run_id, session_id=session_id,
                repo_fingerprint=(arm.case.repository or str(
                    inference_configuration.get("repo_fingerprint") or ""
                ) or None),
            )

            def execute_observed(command: str, timeout_s: float,
                                 execution_id: str, *, tool_name: str = "exec",
                                 prediction: dict[str, Any] | None = None,
                                 phase: str = "agent"):
                lifecycle.claim_first_tool_after_restore(execution_id)
                started_wall, started_mono = time.time(), time.monotonic()
                try:
                    observed = executor.execute_observed(
                        command, min(timeout_s, arm.execution.command_timeout_seconds),
                        execution_id=execution_id,
                    )
                except Exception:
                    report = lifecycle.complete_first_tool_after_restore(
                        execution_id, tool_seconds=time.monotonic() - started_mono, status="error")
                    if report is not None:
                        events.write({"event": "first_tool_after_restore", "session_id": session_id, **report})
                    _record_time_span(
                        timeline, "tool.operation", started_wall, time.time(),
                        role="tool", operation=tool_name, execution_id=execution_id,
                        start_monotonic=started_mono, end_monotonic=time.monotonic(),
                        status="error",
                    )
                    raise
                _record_time_span(
                    timeline, "tool.operation", started_wall, time.time(),
                    role="tool", operation=tool_name, execution_id=execution_id,
                    start_monotonic=started_mono, end_monotonic=time.monotonic(),
                    status="ok" if observed.result.exit_code == 0 else "error",
                )
                report = lifecycle.complete_first_tool_after_restore(
                    execution_id, tool_seconds=time.monotonic() - started_mono,
                    status="ok" if observed.result.exit_code == 0 else "error")
                if report is not None:
                    events.write({"event": "first_tool_after_restore", "session_id": session_id, **report})
                observed_by_execution[execution_id] = observed
                trace_writer.record(
                    command, observed.result, execution_id=execution_id,
                    bridge_record=observed.bridge_record, artifacts=observed.artifacts,
                    prediction=prediction, tool_name=tool_name, phase=phase,
                )
                events.write({
                    "event": "clawtune_observation", "session_id": session_id,
                    "execution_id": execution_id, "tool": tool_name,
                    "phase": phase,
                    "prediction": prediction,
                    "telemetry_state": observed.bridge_record.get("telemetry_state"),
                    "telemetry_unavailable_reason": observed.telemetry_unavailable_reason,
                    "artifact_kinds": sorted(observed.artifacts),
                })
                return observed.result

            timeline["agent_execution_start"] = time.time()
            model_trace_path: Path | None = None
            native_artifacts = None
            policy_control_path: Path | None = None
            if arm.agent.driver is AgentDriver.OPENCLAW:
                admit_openclaw_tool = bind_tool_admission(
                    runtime_lifecycle=runtime_lifecycle,
                    session_id=session_id, index=index, resources=resources, reservations=reservations,
                    lifecycle=lifecycle, tool_sandbox=tool_sandbox,
                    runtime_executor=runtime_executor, runtime_memory=getattr(self, '_runtime_memory', None),
                    route_cache=route_cache, resolve_native_ssh_route=resolve_native_ssh_route,
                    identity_pool=identity_pool,
                    prepare_restored_tool=prepare_restored_tool, restore=self._restore_with_one_victim,
                    wait_lock=wait_lock, tool_prewarm_gate=tool_prewarm_gate, events=events,
                    priority_domain=priority_domain, access_tracker=getattr(managed_store, "tracker", None),
                    prediction_provider=prediction_provider, prediction_buffer=prediction_buffer,
                    progress_control=progress_control, progress_event=progress_event,
                    signals=signals, policy_control=self.policy_control, admission_eta=admission_eta,
                    agent_gaps=agent_gaps,
                    gpu_scheduler_bridge=gpu_scheduler_bridge,
                )
                complete_openclaw_tool, abandon_openclaw_tool = bind_tool_completion(
                    reservations=reservations, session_id=session_id, coordinator=coordinator,
                    session_binding=session_binding, wait_lock=wait_lock, events=events,
                    lifecycle=lifecycle, access_tracker=getattr(managed_store, "tracker", None), priority_domain=priority_domain,
                    prediction_buffer=prediction_buffer, progress_control=progress_control,
                    timeline=timeline, progress_event=progress_event,
                    publish_scheduler_tool_event=signals.tool_event,
                    agent_gaps=agent_gaps,
                )

                if self.policy_control is None:
                    raise RuntimeError("PolicyControlServer is not active")
                if admission_eta:
                    def forecast_load():
                        queue = coordinator.queue_snapshot(blocking=False)
                        if queue is None:
                            return None
                        used, free = coordinator.physical_sample()
                        budget = max(1, coordinator.budget_bytes)
                        return {**queue, 'used_budget_ratio': used / budget,
                            'pending_budget_ratio': coordinator.demand.pending_upper_bound(coordinator.demand_scope) / budget,
                            'free_floor_ratio': free / max(1, coordinator.emergency_free_bytes)}

                    def forecast_conditions():
                        if not lifecycle.resident:
                            return None
                        vm = progress_control.vms.get((session_id, 'tool')) if progress_control else None
                        return (coordinator.demand_scope, lifecycle._generation,
                            vm.control_revision if vm else 0,
                            priority_domain._fine_masks.get((index, 'tool')) if priority_domain else None,
                            (index, 'tool') in priority_domain._expanded if priority_domain else False)

                    self.policy_control.forecaster.bind(session_id,
                        domain=lambda: id(coordinator), load=forecast_load,
                        resident=lambda: lifecycle.resident, stable=forecast_conditions)
                record_tool_progress = trace_callback(
                    'tool_progress_timing', events.write, session_id, request_fields=('phase',),
                )(signals.tool_progress)

                def protect_shared_runtime():
                    changed = coordinator.protect_shared_runtime(session_id)
                    with wait_lock:
                        model_wait.restore_runtime_locked(
                            {'request_id': 'shared-runtime'}, phase='shared_session')
                    if changed:
                        events.write({'event': 'shared_runtime_protected', 'session_id': session_id,
                            'runtime_reclaim_eligible': False,
                            'reason': 'multiple_logical_sessions_require_whole_runtime_quiescence'})

                policy_session = (self.policy_control.attach if policy_session is not None else self.policy_control.register)(
                    policy_session if policy_session is not None else session_id, admit=admit_openclaw_tool,
                    complete=complete_openclaw_tool,
                    abandon=abandon_openclaw_tool,
                    start=record_tool_progress, shared_runtime=protect_shared_runtime,
                    request_timing=events.write, signal=signals.clawtune_signal,
                )
                model_wait.wake_runtime_waiters = policy_session.wake_runtime_waiters
                # The Tool VM is authoritative for mutable state. Mark the
                # installed shared SSH runtime as initialized so OpenClaw does
                # not copy its Runtime-local workspace into the Tool.
                workspace_result = executor.execute(
                    native_tool_workspace_setup_command(arm.sandbox.workspace), 30,
                )
                if workspace_result.exit_code != 0:
                    raise RuntimeError(
                        "Tool setup could not initialize OpenClaw SSH workspace: "
                        + workspace_result.stderr[-1000:]
                    )
                if not overlay_preserved:
                    tool_bridge_result = executor.execute(native_tool_bridge_setup_command(
                        **bridge_options, restart=arm.execution.tool_runtime_overlay is not None,
                    ), 60)
                    if tool_bridge_result.exit_code != 0:
                        raise RuntimeError(
                            "Tool setup could not start native SSH bridge: "
                            + tool_bridge_result.stderr[-1000:]
                        )
                if setup_route is None:
                    raise RuntimeError("OpenClaw Tool endpoint was not resolved")
                ssh_target = setup_route.target
                events.write({
                    "event": "native_ssh_endpoint_resolved", "session_id": session_id,
                    "sandbox_id": setup_route.sandbox_id,
                    "endpoint_epoch": setup_route.epoch,
                    "target": ssh_target, "container_port": setup_route.container_port,
                    "host": setup_route.host, "port": setup_route.port,
                    "phase": "setup", "source": "cubesandbox_tcp_endpoint",
                })
                ssh_config = NativeSSHConfig(
                    target=ssh_target,
                    identity_private_key=ssh_credentials.client_private,
                    host_public_key=ssh_credentials.host_public,
                    workspace_root=arm.sandbox.workspace,
                    sandbox_id=setup_route.sandbox_id,
                    host_key_alias=native_ssh_host_key_alias(setup_route.sandbox_id),
                )
                route_warmup_future = None
                route_warmup_started = None
                route_warmup_reported = False
                route_warmup_timing: dict[str, Any] = {}
                route_warmup_stop = Event()

                def perform_tool_telemetry_warmup() -> int:
                    started = time.monotonic()
                    route_warmup_timing["worker_started_monotonic_s"] = started
                    status = "error"
                    try:
                        attempts = warm_runtime_ssh_route(
                            runtime_executor, setup_route, session_id,
                            timing=route_warmup_timing,
                            deadline=route_warmup_started + inference_configuration.get(
                                "runtime_startup_timeout_seconds", 60),
                            cancelled=lambda: route_warmup_stop.is_set() or (
                                arm_cancel is not None and arm_cancel.is_set()),
                        )
                        status = "ok"
                        return attempts
                    finally:
                        finished = time.monotonic()
                        route_warmup_timing.update({
                            "worker_finished_monotonic_s": finished,
                            "executor_queue_seconds": started - route_warmup_started,
                            "warmup_execution_seconds": finished - started,
                        })
                        # Emit here even if startup fails before joining the
                        # future. These timestamps belong to the worker, not
                        # to the session's later observation of its result.
                        events.write({
                            "event": "native_ssh_warmup_finished",
                            "session_id": session_id,
                            "execution_id": "startup-warmup",
                            "sandbox_id": setup_route.sandbox_id,
                            "endpoint_epoch": setup_route.epoch,
                            "phase": "startup", "status": status,
                            "submitted_monotonic_s": route_warmup_started,
                            **route_warmup_timing,
                        })

                def begin_tool_telemetry_warmup() -> None:
                    nonlocal route_warmup_future, route_warmup_started
                    if telemetry_warmup_pool is None or route_warmup_future is not None:
                        return
                    route_warmup_started = time.monotonic()
                    route_warmup_future = telemetry_warmup_pool.submit(
                        perform_tool_telemetry_warmup,
                    )

                def await_tool_telemetry_warmup() -> None:
                    nonlocal route_warmup_reported
                    if route_warmup_future is None:
                        return
                    wait_started = time.monotonic()
                    attempts = route_warmup_future.result()
                    completed = time.monotonic()
                    if creation_preparation_release is not None:
                        creation_preparation_release()
                    assert route_warmup_started is not None
                    if route_cache.route is setup_route:
                        route_cache.needs_preflight = False
                    if not route_warmup_reported:
                        route_warmup_reported = True
                        events.write({
                            "event": "native_ssh_identity_ready",
                            "session_id": session_id,
                            "execution_id": "startup-warmup",
                            "sandbox_id": setup_route.sandbox_id,
                            "endpoint_epoch": setup_route.epoch,
                            "attempts": attempts,
                            "phase": "startup",
                            "service_seconds": completed - route_warmup_started,
                            "service_scope": "submission_to_join_observation",
                            "critical_path_wait_seconds": completed - wait_started,
                            "join_started_monotonic_s": wait_started,
                            "join_finished_monotonic_s": completed,
                            "worker_finished_to_join_observed_seconds": (
                                completed - route_warmup_timing["worker_finished_monotonic_s"]
                            ),
                            "executor_queue_seconds": route_warmup_timing["executor_queue_seconds"],
                            "warmup_execution_seconds": route_warmup_timing["warmup_execution_seconds"],
                            "overlapped_with_runtime_startup": True,
                        })

                poll_resident_runtime = RuntimeStatusPoller(
                    lifecycle=runtime_lifecycle,
                    executor=runtime_executor,
                    lifecycle_lock=wait_lock,
                    snapshot_enabled=runtime_snapshot_enabled,
                )

                def check_cancelled() -> bool:
                    # Reuse the completion poll. A failed pressure victim may
                    # never receive another model response or Tool request.
                    return model_wait.runtime_wait_cancelled(session_state)

                with trace_scope('session_collection_timing', events.write, session_id):
                    try:
                        outcome = run_openclaw(
                            prompt=arm.case.prompt, session_id=session_id,
                            configuration={
                                **inference_configuration,
                                "command_timeout_seconds": arm.execution.command_timeout_seconds,
                                "host_live": arm.resources.prediction_mode == 'host-live',
                                "subagents": arm.agent.subagents,
                                "subagent_max_concurrent": arm.agent.subagent_max_concurrent,
                                "subagent_max_spawn_depth": arm.agent.subagent_max_spawn_depth,
                                "kb_http_timeout_seconds": arm.execution.kb_http_timeout_seconds,
                                "repository": arm.case.repository or arm.case.case_id,
                                "runtime_trace_content_retention": (
                                    arm.execution.runtime_trace_content_retention
                                ),
                                "runtime_log_retention": arm.execution.runtime_log_retention,
                                "runtime_trace_flush_span_start": arm.execution.runtime_trace_flush_span_start,
                                "runtime_fast_module_resolution": arm.execution.runtime_fast_module_resolution,
                                "runtime_workdir_validation": arm.execution.runtime_workdir_validation,
                                "replay_system_python": system_python,
                                "runtime_signal_validation": arm.execution.runtime_signal_validation,
                                "runtime_node_compile_cache": arm.execution.runtime_node_compile_cache,
                                "retain_tool_resource_timelines": (
                                    arm.execution.retain_tool_resource_timelines
                                ),
                            },
                            ssh=ssh_config,
                            policy_control=policy_session, runtime_executor=runtime_executor,
                            output_dir=self.output_root,
                            timeout_seconds=arm.execution.arm_timeout_seconds,
                            model_gateway=gateway_session,
                            prediction_manifest=(prediction_provider.manifest
                                                 if prediction_provider is not None else None),
                            resident_poll=poll_resident_runtime,
                            checkpoint_relay=(runtime_snapshot_enabled or arm.inference.backend.value == "serving_sim"),
                            diagnostic_artifacts=arm.execution.control_timing_details,
                            startup_begin=begin_tool_telemetry_warmup,
                            startup_wait=await_tool_telemetry_warmup,
                            startup_event=startup_event,
                            cancelled=check_cancelled,
                            **({"resident_wait": poll_resident_runtime.wait_for_file}
                               if not runtime_snapshot_enabled else {
                                   "resident_file_nonempty": poll_resident_runtime.watch_file_nonempty,
                                   "resident_file_check": poll_resident_runtime.check_file_nonempty,
                                   "completion_wait": policy_session.wait_runtime_completion,
                               }),
                        )
                    except BaseException:
                        route_warmup_stop.set()
                        if route_warmup_future is not None:
                            route_warmup_future.cancel()
                        # Do not destroy the Tool VM while its bounded background
                        # route/collector warmup is still using the SSH endpoint.
                        try:
                            await_tool_telemetry_warmup()
                        except Exception:
                            pass
                        raise
                    if outcome.get("agent_pid_file") != agent_pid_file:
                        raise RuntimeError("OpenClaw agent PID witness path was not initialized")
                    timeline["final_response_observed"] = outcome["final_response_observed_unix_s"]
                    with span('finalize.mark_active'):
                        coordinator.set_tool_active(session_id, True)
                    finalization_active = True
                    # This progress-priority state update waits for an eviction
                    # that already claimed this session and prevents later
                    # global pressure work from selecting it. The coalesced
                    # pressure scan owns no session-local evidence, so artifact
                    # collection does not wait for shared-arm pressure work.
                    with span('finalize.prediction_materialize'):
                        prediction_records = prediction_buffer.records()
                    timeline["openclaw_agent_pid_observations"] = list(agent_pid_observations)
                    tool_latencies.extend(float(item) for item in outcome["tool_latencies"])
                    policy_control_path = self.output_root / "policy-control" / f"{session_id}.json"
                    with span('finalize.policy_export'):
                        atomic_json(policy_control_path, outcome['policy_control_records'])
                    request_failures = []
                    runtime_spans = _runtime_spans(
                        outcome['runtime_traces'], collection_runtime_id=session_id,
                        request_failures=request_failures,
                    )
                    # A completed Agent call may have triggered eager Tool eviction.
                    # Serialize restore and collection with delayed model-wait and
                    # eager-pause callbacks so the Tool cannot disappear halfway
                    # through the artifact stream.
                    with tool_prewarm_gate, timed_lock(wait_lock, 'finalize.lifecycle'):
                        if not lifecycle.resident:
                            self._restore_with_one_victim(
                                arm, session_id, lifecycle, coordinator, events,
                            )
                        with span('finalize.route'):
                            resolve_native_ssh_route('collection')
                        if ssh_config is None:
                            raise RuntimeError("native SSH config was not initialized")
                        native_artifacts = collect_and_validate_native_tool_artifacts(
                            runtime_executor=runtime_executor, ssh=ssh_config,
                            session_id=session_id, output_dir=self.output_root,
                            policy_records=outcome["policy_control_records"],
                            runtime_span_records=runtime_spans,
                        )
                        if self.host_knowledge is not None:
                            with span('finalize.kb_drain'):
                                self.host_knowledge.drain_observations(session_id)
                            for bridge in native_artifacts.bridge_records:
                                if bridge.get('kb_status') == 'degraded':
                                    self.host_knowledge.mark_degraded(session_id, bridge['execution_id'], bridge.get('kb_error'))
                        with span('finalize.enrichment'):
                            predicted_execution_ids = {
                                str(item.get("execution_id") or "")
                                for item in prediction_records
                            }
                            enrich_tool_execution_observations(
                                prediction_records, {
                                    execution_id: artifact
                                    for execution_id, artifact
                                    in native_artifacts.cgroup_artifacts.items()
                                    if execution_id in predicted_execution_ids
                                },
                            )
                            session_prediction_provenance = (
                                prediction_provider.provenance(prediction_records)
                                if prediction_provider is not None else None
                            )
                            if arm.execution.prediction_record_detail == "compact":
                                prediction_records = compact_prediction_records(
                                    prediction_records
                                )
                    events.write({
                        "event": "native_tool_artifacts_collected",
                        "session_id": session_id,
                        "root": str(native_artifacts.root),
                        "validation": native_artifacts.validation,
                        "runtime_finalization_stage_seconds": outcome.get('finalization_stage_seconds'),
                        "runtime_diagnostic_artifacts": outcome.get('diagnostic_artifacts', False),
                    })
                if gateway_session is None:
                    raise RuntimeError("managed OpenClaw session has no ModelGateway state")
                model_steps = gateway_session.gateway.logical_model_steps()
                completeness = gateway_session.replay_completeness()
                if not completeness["complete"]:
                    raise RuntimeError(
                        "managed ModelGateway session incomplete: "
                        + json.dumps(completeness, sort_keys=True)
                    )
                # OpenClaw marks a run replayInvalid after any potentially
                # mutating exec/edit, even when every Tool call succeeded.
                # The explicit Tool summary is the failure signal; task
                # correctness remains enforced by the Tool-VM validation.
                if request_failures:
                    events.write({"event": "runtime_tool_request_failed",
                                  "session_id": session_id, "disposition": "reported",
                                  "failures": request_failures})
                agent_tool_failures = outcome.get("agent_tool_failures")
                if agent_tool_failures is not None and agent_tool_failures > 0:
                    if trace_path is None and arm.inference.backend.value != 'serving_sim':
                        raise RuntimeError(
                            f"OpenClaw reported {agent_tool_failures} failed Tool result(s); "
                            "inspect final-answer.json and agent.stderr.log"
                        )
                    from clawbox.replay.tool_outcomes import match_recorded_tool_failures
                    harmless_failures: list[dict[str, Any]] = []
                    unexpected_failures: list[dict[str, Any]] = []
                    if arm.inference.backend.value == 'serving_sim':
                        audit = self.serving_sim.validate_tool_outcomes(session_id=session_id,
                            trace_id=simulator_binding['trace_id'],
                            spans=runtime_spans, reported_failures=agent_tool_failures)
                        matched_failures, harmless_failures, unexpected_failures = (
                            audit['matched'], audit['harmless'], audit['unexpected'])
                    else:
                        matched_failures = match_recorded_tool_failures(
                            trace_path, runtime_spans,
                            session_id=session_id, reported_failures=agent_tool_failures,
                            harmless_failures=harmless_failures,
                            unexpected_failures=unexpected_failures,
                        )
                    events.write({"event": "recorded_tool_failures_matched",
                                  "session_id": session_id, "matches": matched_failures})
                    if harmless_failures:
                        events.write({
                            "event": "harmless_replay_tool_divergence",
                            "session_id": session_id,
                            "divergences": harmless_failures,
                        })
                    for classification in ('harmful_replay_tool_divergence', 'replay_workload_unverified'):
                        divergences = [item for item in unexpected_failures
                                       if item['classification'] == classification]
                        if divergences:
                            events.write({
                                "event": classification,
                                "session_id": session_id,
                                "disposition": "reported",
                                "divergences": divergences,
                            })
                if not tool_latencies:
                    raise RuntimeError(
                        "OpenClaw completed without using a required native Tool operation"
                    )
                if arm.inference.backend.value == "api":
                    recordings = find_recordings(outcome["runtime_traces"], session_id)
                    if not recordings:
                        raise RuntimeError("live agent must produce complete native model recordings")
                    if sum(len(load_trace(path)) for path in recordings) != len(gateway_session.records()):
                        raise RuntimeError("native recordings do not cover every model call across shared Sessions")
                    events.write({
                        "event": "model_trace_recorded",
                        "session_id": session_id,
                        "paths": [str(path) for path in recordings],
                        "format": "clawtune-schema-6",
                    })
                for gateway_record in gateway_session.records():
                    request_id = str(gateway_record.get("request_id") or "")
                    _record_time_span(
                        timeline, "model.wait",
                        gateway_record.get("request_started_at"),
                        gateway_record.get("model_generated_at"),
                        role="runtime", operation="model_wait",
                        execution_id=request_id,
                    )
                    _record_time_span(
                        timeline, "model.response_hold",
                        gateway_record.get("model_generated_at"),
                        gateway_record.get("response_released_at"),
                        role="runtime", operation="response_hold",
                        execution_id=request_id,
                    )
                    _record_time_span(
                        timeline, "model.response_delivery",
                        gateway_record.get("response_released_at"),
                        gateway_record.get("response_delivered_at"),
                        role="runtime", operation="response_delivery",
                        execution_id=request_id,
                    )
                timeline["final_agent_completion"] = time.time()
            validation = arm.validation.command or (
                arm.case.validation if isinstance(arm.case.validation, str) else None)
            valid = exit_mismatches == 0
            if not finalization_active:
                coordinator.set_tool_active(session_id, True)
                finalization_active = True
            timeline.setdefault("agent_execution_start", timeline.get("sandbox_ready", time.time()))
            # A delayed eager-pause callback from the final Tool completion
            # must not swap the Tool between collection and validation. Keep
            # restore and validation in the same lifecycle critical section;
            # Agent commands have already terminated at this point.
            with tool_lifecycle_lock(tool_prewarm_gate, wait_lock):
                if not lifecycle.resident:
                    self._restore_with_one_victim(
                        arm, session_id, lifecycle, coordinator, events,
                    )
                timeline["validation_start"] = time.time()
                if validation:
                    validation_result = _execute_idempotent(
                        executor, validation, arm.execution.command_timeout_seconds,
                    )
                    events.write({
                        "event": "session_validation",
                        "session_id": session_id,
                        "command": validation,
                        "exit_code": validation_result.exit_code,
                        "stdout_excerpt": validation_result.stdout[-4000:],
                        "stderr_excerpt": validation_result.stderr[-4000:],
                    })
                    valid = valid and validation_result.exit_code == 0
                timeline["validation_end"] = time.time()
            coordinator.set_tool_active(session_id, False)
            finalization_active = False
            signals.finish(False, completed=valid)
            events.write({"event": "session_complete", "session_id": session_id, "valid": valid})
            if not valid:
                raise RuntimeError(f"validation failed for {session_id}")
            events.write({
                "event": "managed_session_measurement",
                "session_id": session_id,
                "model_steps": model_steps,
                "tool_steps": len(tool_latencies),
                "model_gateway_completeness": (
                    gateway_session.replay_completeness()
                    if gateway_session is not None else None
                ),
                "prediction_provenance": (
                    session_prediction_provenance
                ),
                **({"model_gateway_records": (
                        gateway_session.records() if gateway_session is not None else []),
                    "prediction_records": prediction_records}
                   if arm.execution.control_timing_details else {}),
            })
            return {"session_id": session_id, "case_id": arm.case.case_id,
                    "qos_class": arm.case.qos_class,
                    "host_knowledge": (self.host_knowledge.scope_summary(session_id)
                                       if arm.resources.prediction_mode == 'host-live' else None),
                    "rollout_id": session_id,
                    "tool_template": arm.sandbox.template,
                    "tool_workspace": arm.sandbox.workspace,
                    "priority": priority_domain.priorities[index] if priority_domain else None,
                    "compute_node": numa_borrower.node_id if numa_borrower else None,
                    "trace_reference": (
                        'gpu:' + simulator_binding['trace_id'] if simulator_binding
                        else arm.case.replay_trace_reference or arm.case.source_reference
                    ),
                    "valid": valid, "create_seconds": create_s,
                    "runtime_create_seconds": runtime_create_s,
                    "tool_create_seconds": tool_create_s,
                    "duration_seconds": time.monotonic() - session_started,
                    "agent_jct_seconds": max(
                        0.0, timeline["final_agent_completion"] - timeline["agent_execution_start"]
                    ),
                    "provisioning_inclusive_jct_seconds": max(
                        0.0, timeline["final_agent_completion"] - timeline["sandbox_create_start"]
                    ),
                    "validation_overhead_seconds": max(
                        0.0, timeline["validation_end"] - timeline["final_agent_completion"]
                    ),
                    "tool_steps": len(tool_latencies), "model_steps": model_steps,
                    "tool_latencies": tool_latencies,
                    "prediction_records": prediction_records,
                    "prediction_provenance": (
                        session_prediction_provenance
                    ),
                    "model_gateway_records": (
                        gateway_session.records() if gateway_session is not None else []
                    ),
                    "model_gateway_completeness": (
                        gateway_session.replay_completeness()
                        if gateway_session is not None else None
                    ),
                     "model_trace_path": str(model_trace_path) if model_trace_path else None,
                     "policy_control_path": (
                         str(policy_control_path) if policy_control_path else None
                     ),
                     "runtime_trace_root": (
                         str(self.output_root / "runtime-traces" / session_id)
                         if arm.agent.driver is AgentDriver.OPENCLAW else None
                     ),
                     "native_tool_artifact_root": (
                         str(native_artifacts.root)
                         if arm.agent.driver is AgentDriver.OPENCLAW and native_artifacts
                         else None
                     ),
                     "native_tool_artifact_validation": (
                         native_artifacts.validation
                         if arm.agent.driver is AgentDriver.OPENCLAW and native_artifacts
                         else None
                     ),
                     "timeline": timeline}
        finally:
            session_error = sys.exception()
            prewarm_stopping.set()
            cleanup_errors: list[str] = []
            discard_failed_gateway_session = False
            discard_failed_policy_session = False

            def cleanup_step(label: str, operation: Any) -> Any:
                try:
                    return operation()
                except Exception as exc:
                    cleanup_errors.append(f"{label}: {type(exc).__name__}: {exc}")
                    return None

            def cancel_scheduler_after_failure() -> None:
                try:
                    signals.finish(True, completed=False)
                except Exception as exc:
                    if not _ignore_scheduler_cleanup_conflict(
                            exc,
                            collaboration_policy=arm.inference.configuration.get(
                                'serving_sim_launch', {}).get(
                                    'collaboration_policy', 'off'),
                            session_failed=session_error is not None):
                        raise
                    events.write({
                        'event': 'gpu_scheduler_terminal_conflict_ignored',
                        'session_id': session_id,
                        'signal': 'program.cancelled',
                        'status_code': 409,
                        'collaboration_policy': 'off',
                        'error_type': type(exc).__name__,
                        'error': str(exc),
                    })
                    signals.terminal = True

            if signals is not None and not signals.terminal:
                cleanup_step(
                    'GPU scheduler cancellation signal',
                    cancel_scheduler_after_failure,
                )

            if policy_events.preparation is not None:
                cleanup_step('snapshot preparation',
                             lambda: policy_events.preparation.cancel_session(session_id, wait=True))

            if locals().get("trace_writer") is not None:
                cleanup_step("trace writer", trace_writer.close)
            if finalization_active:
                cleanup_step(
                    "tool active flag",
                    lambda: coordinator.set_tool_active(session_id, False),
                )
                finalization_active = False
            timeline["sandbox_cleanup_start"] = time.time()
            if peer_cpu is not None:
                cleanup_step('peer CPU sample', lambda: events.write(
                    {'event': 'peer_cpu_sample', **peer_cpu.sample()}))
            if gateway_session is not None and self.model_gateway is not None:
                gateway_drained = cleanup_step(
                    "model gateway session",
                    lambda: self.model_gateway.unregister(
                        gateway_session.token,
                        timeout=0 if session_error is not None else 30,
                    ),
                )
                if gateway_drained is False:
                    if session_error is None:
                        cleanup_errors.append("model gateway session did not drain")
                    else:
                        # unregister() has already removed this failed Agent's
                        # token.  Its in-flight request can finish only after
                        # the broken Runtime/Tool pair is stopped below, so it
                        # is isolated Agent cleanup rather than shared-arm
                        # contamination.
                        discard_failed_gateway_session = True
            if policy_session is not None:
                policy_drained = cleanup_step(
                    "policy session",
                    lambda: policy_session.close(
                        timeout=0 if session_error is not None else 30,
                    ),
                )
                if policy_drained is False:
                    if session_error is None:
                        cleanup_errors.append(
                            f"policy session did not drain: {session_id}"
                        )
                    else:
                        # A timed-out or failed Agent can leave an admitted SSH
                        # execution without a completion callback.  Stop its VMs
                        # below, then discard only this session.  The coordinator
                        # unregister still releases all of its reservations.
                        discard_failed_policy_session = True
            for host_sampler in tuple(locals().get("host_rss_samplers", {}).values()):
                cleanup_step("host RSS sampler", host_sampler.stop)
            # Stop every leaf writer while these cgroups still belong to this
            # session.  Destroy can make a numeric Cubelet cgroup immediately
            # reusable; unregistering afterwards lets a late pressure poll
            # write the old VM's controls into a newly created VM's leaf.
            if progress_control:
                cleanup_step('pressure session', lambda: progress_control.unregister(session_id))
            tool_destroy_s = cleanup_step("Tool sandbox", lifecycle.close)
            if tool_destroy_s is not None:
                cleanup_step("Tool destroy event", lambda: events.write({
                    "event": "sandbox_destroyed", "session_id": session_id,
                    "role": "tool", "service_seconds": tool_destroy_s,
                    "lifecycle_timing": lifecycle.timings[-1],
                }))
            runtime_destroy_s = cleanup_step("Runtime sandbox", runtime_lifecycle.close)
            if runtime_destroy_s is not None:
                cleanup_step("Runtime destroy event", lambda: events.write({
                    "event": "sandbox_destroyed", "session_id": session_id,
                    "role": "runtime", "service_seconds": runtime_destroy_s,
                    "lifecycle_timing": runtime_lifecycle.timings[-1],
                }))
            if discard_failed_gateway_session:
                cleanup_step("failed model gateway event", lambda: events.write({
                    "event": "model_gateway_session_discarded",
                    "session_id": session_id,
                    "reason": "agent_failed_with_active_request",
                }))
            if discard_failed_policy_session:
                cleanup_step("failed policy session", policy_session.discard)
                cleanup_step("failed policy session event", lambda: events.write({
                    "event": "policy_session_discarded",
                    "session_id": session_id,
                    "reason": "agent_failed_with_incomplete_execution",
                }))
            timeline["lifecycle_timings"] = [
                {"role": "tool", **timing}
                for timing in lifecycle.timings
            ] + [
                {"role": "runtime", **timing}
                for timing in runtime_lifecycle.timings
            ]
            timeline["sandbox_cleanup_end"] = time.time()
            timeline["session_finished"] = timeline["sandbox_cleanup_end"]
            timeline["time_spans"] = build_time_spans(timeline)
            cleanup_step("session timing event", lambda: events.write({
                "event": "session_timing", "session_id": session_id,
                "agent_gaps": agent_gaps.summary(),
                "time_spans": timeline["time_spans"],
            }))
            if timeline.get("validation_end"):
                timeline["cleanup_overhead_seconds"] = max(
                    0.0, timeline["sandbox_cleanup_end"] - timeline["validation_end"]
                )
            if lifetime and lifetime_acquired:
                cleanup_step(
                    "lifetime capacity",
                    lambda: coordinator.release_capacity(session_id, lifetime),
                )
            cleanup_step("coordinator session", lambda: coordinator.unregister(session_id))
            if watermark_controller is not None:
                cleanup_step(
                    "watermark session", lambda: watermark_controller.unregister(session_id),
                )
            if cleanup_errors:
                failure = ArmInfrastructureError(
                    f"session cleanup incomplete for {session_id}: "
                    + "; ".join(cleanup_errors)
                )
                raise failure from sys.exception()


    def _restore_with_one_victim(self, arm: ExperimentArm, session_id: str,
                                 lifecycle: CubeSandboxLifecycle,
                                 coordinator: PolicyCoordinator, events: EventWriter,
                                 *, role: str = "tool", tool_profile_key=None,
                                 speculative: bool = False) -> float:
        resume_started = time.monotonic()
        cost_key = coordinator.snapshot_cost_key(session_id, role) if coordinator.snapshot_costs is not None else None
        binding = getattr(lifecycle, '_session_binding', None)
        if binding is not None:
            events.write(binding.event('session_resume_requested', role=role))
        resume_handler = getattr(lifecycle, '_session_resume_handler', None)
        admission_info = {'speculative': speculative}
        peer_result = (resume_handler(role, speculative=speculative, admission_info=admission_info)
                       if resume_handler is not None else None)
        configured_mib = arm.runtime.memory_mib if role == "runtime" else arm.sandbox.memory_mib
        reservation_mib = arm.resources.lifecycle_reservation_mib(configured_mib, restoring=lifecycle)
        if peer_result is not None:
            # The Runtime handoff committed inside resume_handler. The next
            # ready sample and future prewarm estimates use the new domain.
            coordinator = binding.domain.coordinator
            elapsed = peer_result['elapsed']
            reservation_wait = peer_result['reservation_wait']
            reservation_mib = peer_result['reservation_mib']
        else:
            elapsed, reservation_wait = coordinator.restore(
                session_id, reservation_mib,
                lambda: lifecycle.restore(tool_profile_key=tool_profile_key),
                arm.execution.arm_timeout_seconds, speculative=speculative, admission_info=admission_info,
            )
        if arm.resources.restore_growth_margin_mib is not None:
            admission_info.update(configured_mib=configured_mib,
                checkpoint_charge_bytes=lifecycle.checkpoint_charge_bytes,
                restored_charge_bytes=lifecycle.charge_sample())
        if cost_key is not None:
            coordinator.observe_restore_cost(session_id, role, cost_key,
                max(elapsed, time.monotonic() - resume_started - reservation_wait), reservation_wait,
                promoted_at=admission_info.get('promoted_monotonic_s'))
        if role == 'runtime':
            lifecycle.begin_runtime_window()
        events.write({"event": "sandbox_restored", "session_id": session_id,
                      "role": role, "service_seconds": elapsed,
                      "materialization_reservation_mib": reservation_mib,
                      "materialization_reservation_wait_seconds": reservation_wait,
                      "restore_admission": admission_info,
                      "lifecycle_timing": lifecycle.timings[-1],
                      **({'epoch': binding.epoch, 'compute_domain': binding.current,
                          'resume_to_ready_seconds': time.monotonic() - resume_started}
                         if binding is not None else {})})
        return elapsed

    def _provenance(self) -> dict[str, Any]:
        def command(*args: str) -> str:
            try:
                return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL).strip()
            except (OSError, subprocess.CalledProcessError):
                return "unknown"
        try:
            sdk = importlib.metadata.version("cubesandbox")
        except importlib.metadata.PackageNotFoundError:
            sdk = "unavailable"
        cube_source = os.environ.get("CUBE_SOURCE_DIR", "")
        return {
            "cubesandbox_deployment": "standalone",
            "cubesandbox_source_directory": cube_source or None,
            "cubesandbox_tag": command("git", "-C", cube_source, "describe", "--tags", "--exact-match") if cube_source else "unknown",
            "cubesandbox_commit": command("git", "-C", cube_source, "rev-parse", "HEAD") if cube_source else "unknown",
            "cubesandbox_sdk": sdk,
            "clawbox_commit": os.environ.get("CLAWBOX_REVISION", command("git", "rev-parse", "HEAD")),
            "os_release": platform.platform(), "kernel": platform.release(),
            "architecture": platform.machine(), "cpu_model": platform.processor(),
            "template_reference": self.spec.sandbox.template,
            "template_source_image": self.spec.sandbox.source_image_reference or "unknown",
            "template_image_digest": self.spec.sandbox.image_digest or os.environ.get("CLAWBOX_TEMPLATE_IMAGE_DIGEST", "unknown"),
            # Keep the historical generic/template keys above for consumers
            # that treated them as Tool provenance, but make the two VM
            # artifacts unambiguous for new result readers.
            "runtime_template_reference": self.spec.runtime.template,
            "runtime_template_source_image": (
                self.spec.runtime.source_image_reference or "unknown"
            ),
            "runtime_template_image_digest": (
                self.spec.runtime.image_digest or "unknown"
            ),
            "tool_template_reference": self.spec.sandbox.template,
            "tool_template_source_image": (
                self.spec.sandbox.source_image_reference or "unknown"
            ),
            "tool_template_image_digest": (
                self.spec.sandbox.image_digest
                or os.environ.get("CLAWBOX_TEMPLATE_IMAGE_DIGEST", "unknown")
            ),
            "measurement_scope": "absolute VM cgroup charge; host MemAvailable estimate reported separately",
            "cube_runtime_settings": {
                "worker_thread_switch_interval_seconds": sys.getswitchinterval(),
                "status": "unverified",
                "cpu_overcommit_ratio": None, "memory_overcommit_ratio": None,
                "paused_resource_release_ratio": None,
                "reason": "SDK does not expose effective Cubelet capacity settings",
            },
        }

    @staticmethod
    def _arm_provenance(arm: ExperimentArm) -> dict[str, Any]:
        if arm.agent.driver is AgentDriver.OPENCLAW:
            evidence_class = (
                "real-llm" if arm.inference.backend.value == "api"
                else "real-cpu-with-predicted-gpu-service" if arm.inference.backend.value == "serving_sim"
                else "deterministic-managed-replay"
            )
        else:
            evidence_class = "synthetic-stress"
        cases = arm.session_cases or (arm.case,)
        configured_traces = []
        for case in cases:
            trace_reference = ('gpu:' + serving_sim_case_binding(arm.inference.configuration, case.case_id)['trace_id']
                               if arm.inference.backend.value == 'serving_sim'
                               else case.replay_trace_reference or case.source_reference)
            configured_traces.append({
                "case_id": case.case_id,
                "reference": trace_reference,
            })
        configuration = arm.inference.configuration
        assigned_cases = [session_case_for(arm, index) for index in range(arm.concurrency)]
        tool_memory_mib = [
            resolve_case_sandbox(case, arm.sandbox).memory_mib
            for case in assigned_cases
        ]
        pair_memory_mib = [arm.runtime.memory_mib + value for value in tool_memory_mib]
        offered_provisioned_memory_mib = sum(pair_memory_mib)
        pool_memory_budget_mib = arm.resources.pool_memory_budget_mib
        return {
            "evidence_class": evidence_class,
            "workload_case_ids": [case.case_id for case in cases],
            "configured_traces": configured_traces,
            "configured_trace_reference": (
                configured_traces[0]["reference"] if len(configured_traces) == 1 else None
            ),
            "session_assignment": arm.session_assignment.value,
            "rollouts_per_case": arm.rollouts_per_case,
            "random_seed": arm.execution.random_seed,
            "arrival_schedule": {
                "kind": arm.execution.arrival_schedule.value,
                "normal_arrival_std_seconds": arm.execution.normal_arrival_std_seconds,
                "stagger_interval_seconds": arm.execution.stagger_interval_seconds,
                "poisson_arrival_window_fraction": (
                    arm.execution.poisson_arrival_window_fraction
                ),
                "poisson_arrival_window_seconds": (
                    arm.execution.poisson_arrival_window_seconds
                ),
            },
            "resource_scope": {
                "target_node": arm.resources.target_node,
                "pool_memory_budget_mib": pool_memory_budget_mib,
                "emergency_free_memory_mib": arm.resources.emergency_free_memory_mib,
                "configured_checkpoint_restore_headroom_mib": (
                    arm.resources.checkpoint_restore_headroom_mib
                ),
                "effective_checkpoint_restore_headroom_mib": (
                    policy_operation_headroom_mib(arm)
                ),
                "runtime_memory_mib_per_agent": arm.runtime.memory_mib,
                "tool_memory_mib_per_agent": (
                    tool_memory_mib[0] if len(set(tool_memory_mib)) == 1 else None
                ),
                "pair_memory_mib_per_agent": (
                    pair_memory_mib[0] if len(set(pair_memory_mib)) == 1 else None
                ),
                "session_tool_memory_mib": tool_memory_mib,
                "session_pair_memory_mib": pair_memory_mib,
                "resident_capacity_accounting": arm.resources.resident_capacity_accounting,
                "lifecycle_reservation_scale": arm.resources.lifecycle_reservation_scale,
                "session_capacity_charge_mib": [
                    arm.resources.lifecycle_reservation_mib(arm.runtime.memory_mib, value)
                    for value in tool_memory_mib
                ],
                "tool_memory_mib_by_case": {
                    case.case_id: resolve_case_sandbox(case, arm.sandbox).memory_mib
                    for case in cases
                },
                "offered_provisioned_memory_mib": offered_provisioned_memory_mib,
                "offered_to_policy_pool_ratio": (
                    offered_provisioned_memory_mib / pool_memory_budget_mib
                ),
                "offered_provisioned_capacity_exceeds_policy_budget": (
                    offered_provisioned_memory_mib > pool_memory_budget_mib
                ),
            },
            "model_provenance": {
                "backend": arm.inference.backend.value,
                "model": configuration.get("model"),
                "base_url": configuration.get("base_url"),
                "time_scale": configuration.get("time_scale"),
                "credential_environment": configuration.get("api_key_env"),
            },
        }

    def _write_summary(self) -> None:
        write_summary(
            self.output_root, run_id=self.run_id,
            attempt_id=self.attempt_id, task_uid=self.task_uid,
            experiment_id=self.spec.experiment_id, results=self.results,
        )


def write_summary(output_root: Path, *, run_id: str, attempt_id: str,
                  task_uid: str, experiment_id: str,
                  results: list[ResultEnvelope]) -> None:
        summary = {"schema_version": 2,
                   "run_id": run_id, "attempt_id": attempt_id,
                   "experiment_id": experiment_id,
                   "arms": [summary_arm_entry(item) for item in results]}
        atomic_json(output_root / "summary.json", summary)
        path = output_root / "summary.csv"
        temporary = path.with_name(path.name + ".tmp")
        with temporary.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=["arm_id", "policy", "concurrency",
                                                        "repetition", "status", "duration_seconds"])
            writer.writeheader()
            for item in results:
                writer.writerow({"arm_id": item.arm.arm_id, "policy": item.arm.policy.name,
                                 "concurrency": item.arm.concurrency, "repetition": item.arm.repetition,
                                 "status": item.status, "duration_seconds": item.performance.get("duration_seconds")})
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        lines = [
            f"# Experiment {experiment_id}", "",
            f"Run: `{run_id}`  ",
            f"Attempt: `{attempt_id}`  ",
            f"SandboxTask UID: `{task_uid}`", "",
            "| Arm | Policy | Agents | Status | Duration (s) | Pauses | Resumes |",
            "|---|---|---:|---|---:|---:|---:|",
        ]
        for item in results:
            lines.append(
                f"| `{item.arm.arm_id}` | {item.arm.policy.name} | {item.arm.concurrency} | "
                f"{item.status.value} | {item.performance.get('duration_seconds', 0):.3f} | "
                f"{item.performance.get('pause_count', 0)} | {item.performance.get('resume_count', 0)} |"
            )
        markdown = output_root / "summary.md"
        markdown_tmp = markdown.with_name(markdown.name + ".tmp")
        markdown_tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(markdown_tmp, markdown)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one ClawBox experiment attempt")
    parser.add_argument("--spec", type=Path, default=Path(os.environ.get("CLAWBOX_EXPERIMENT_SPEC", "/config/experiment.yaml")))
    parser.add_argument("--run-id", default=os.environ.get("CLAWBOX_RUN_ID"), required=os.environ.get("CLAWBOX_RUN_ID") is None)
    parser.add_argument("--attempt-id", default=os.environ.get("CLAWBOX_ATTEMPT_ID"), required=os.environ.get("CLAWBOX_ATTEMPT_ID") is None)
    parser.add_argument("--task-uid", default=os.environ.get("CLAWBOX_TASK_UID"), required=os.environ.get("CLAWBOX_TASK_UID") is None)
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--state-root", type=Path)
    parser.add_argument("--arm-id")
    parser.add_argument("--no-summary", action="store_true")
    args = parser.parse_args(argv)
    try:
        results = ExperimentWorker(
            load_experiment(args.spec), run_id=args.run_id,
            attempt_id=args.attempt_id, task_uid=args.task_uid,
            output_root=args.output_root,
            state_root=args.state_root,
        ).run(
            arm_ids={args.arm_id} if args.arm_id else None,
            write_summary=not args.no_summary,
        )
    except Exception as exc:
        # Preserve a useful diagnostic when a pre-arm infrastructure gate
        # fails. Keep the log useful without
        # printing credentials, prompts, request bodies, or bearer tokens.
        print(
            "experiment worker failed before completion: "
            f"run_id={args.run_id} attempt_id={args.attempt_id} "
            f"task_uid={args.task_uid} error_type={type(exc).__name__} "
            f"error={exc}",
            file=sys.stderr,
            flush=True,
        )
        traceback.print_exc(file=sys.stderr)
        return 1
    return 0 if all(result.status is RunStatus.SUCCEEDED for result in results) else 1


if __name__ == "__main__":
    # This entry point is a supervised, single-use process. Explicit teardown
    # and result persistence above have finished; Python's implicit executor
    # atexit joins must not strand a failed arm behind cancelled request threads.
    # The supervisor still independently destroys/verifies owned VMs and GPU
    # services before accepting the result, including on nonzero exits.
    exit_code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code)
