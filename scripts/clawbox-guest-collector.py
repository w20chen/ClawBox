"""Authenticated Unix-socket service for guest-local ClawTune collection."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import signal
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from clawbox.clawtune_integration import use_clawtune
use_clawtune()

from tool_resource.telemetry import (  # noqa: E402
    _bpf_runtime_diagnostics,
    prepare_shared_bpf_source,
)
from clawbox.experiments.knowledge.collector import HostClauseTelemetryCollector as ClauseTelemetryCollector
from clawtune_sidecar.monitoring.pmu import (  # noqa: E402
    PmuCollector,
    auto_fd_budget,
    write_pmu_profile,
)

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 1024 * 1024
MAX_COMMAND_BYTES = 128 * 1024


def _prepare_guest_mounts() -> None:
    """Make the guest kernel interfaces required by BCC usable."""
    if os.geteuid() != 0:
        raise RuntimeError("guest collector must run as root")
    # Mount the kernel's canonical tracefs. ClawTune normalizes older packaged
    # BCC bindings whose Python TRACEFS constant still names debugfs.
    tracing = Path("/sys/kernel/tracing")
    tracing.mkdir(parents=True, exist_ok=True)
    exit_tracepoint = tracing / "events" / "sched" / "sched_process_exit" / "id"
    if not exit_tracepoint.exists():
        subprocess.run(
            ["mount", "-t", "tracefs", "tracefs", "/sys/kernel/tracing"],
            check=True,
        )
    # Ubuntu 22.04's BCC 0.18 Python wrapper asks libbcc to resolve
    # tracepoints through the historical debugfs path even when its Python
    # TRACEFS constant is corrected.  A Firecracker guest starts with debugfs
    # unmounted, so provide the legacy view as a second tracefs mount.  Mount
    # debugfs first because /sys itself is read-only inside the pod and the
    # tracing mountpoint must therefore be created on a writable filesystem.
    # Do not use debugfs as that writable overlay: debugfs accepts the mount
    # but rejects userspace mkdir(2) with EPERM.  A private tmpfs supplies only
    # the legacy directory layout libbcc needs; the data itself still comes
    # from the guest kernel's tracefs mounted below it.
    legacy_tracing = Path("/sys/kernel/debug/tracing")
    legacy_exit_tracepoint = (
        legacy_tracing / "events" / "sched" / "sched_process_exit" / "id"
    )
    if not legacy_exit_tracepoint.exists():
        # Kata may present /sys/kernel/debug as an unusable read-only mask
        # which still reports itself as a mount point.  The tracepoint is the
        # readiness signal; overlay a private writable directory whenever that
        # signal is absent.
        subprocess.run(
            [
                "mount",
                "-t",
                "tmpfs",
                "-o",
                "mode=0755,nosuid,nodev,noexec",
                "tmpfs",
                "/sys/kernel/debug",
            ],
            check=True,
        )
        legacy_tracing.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["mount", "-t", "tracefs", "tracefs", "/sys/kernel/debug/tracing"],
            check=True,
        )
    subprocess.run(
        ["mount", "-o", "remount,rw", "/sys/fs/cgroup"],
        check=True,
    )


def _safe_execution_id(value: Any) -> str:
    execution_id = str(value or "")
    if not execution_id or len(execution_id) > 128:
        raise ValueError("invalid_execution_id")
    if any(not (char.isalnum() or char in "-_.:") for char in execution_id):
        raise ValueError("invalid_execution_id")
    return execution_id


def _optional_positive_int_env(name: str) -> int | None:
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return None
    return value if value > 0 else None


def _ratio_env(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return value if 0.0 <= value <= 1.0 else default


class CollectorService:
    def __init__(self, *, token: str, artifact_root: Path, max_active: int,
                 pmu_enabled: bool = True, pmu_max_fds: int | None = None,
                 pmu_reliable_ratio: float = 0.95) -> None:
        if len(token) < 32:
            raise ValueError("collector token must contain at least 32 characters")
        self._token = token
        self._artifact_root = artifact_root.resolve()
        self._artifact_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._max_active = max_active
        self._lock = threading.RLock()
        self._active: dict[str, tuple[ClauseTelemetryCollector, Any, Path]] = {}
        self._closed = False
        self._retain = os.environ.get('CLAWBOX_RETAIN_CLAUSE_TELEMETRY', '0') == '1'
        self._pmu = PmuCollector(
            enabled=pmu_enabled,
            max_active=max_active,
            max_fds=(pmu_max_fds if pmu_max_fds is not None
                     else auto_fd_budget(max_active)),
            reliable_ratio=pmu_reliable_ratio,
        )

    def _authenticate(self, request: Mapping[str, Any]) -> None:
        supplied = str(request.get("token") or "")
        if not hmac.compare_digest(supplied, self._token):
            raise PermissionError("authentication_failed")
        if request.get("v") != PROTOCOL_VERSION:
            raise ValueError("unsupported_protocol_version")

    def dispatch(self, request: Mapping[str, Any]) -> dict[str, Any]:
        self._authenticate(request)
        op = str(request.get("op") or "")
        if op == "health":
            with self._lock:
                return {
                    "ok": True,
                    "v": PROTOCOL_VERSION,
                    "state": "closed" if self._closed else "ready",
                    "active": len(self._active),
                    "max_active": self._max_active,
                    "bpf_runtime": _bpf_runtime_diagnostics(),
                    "host_kb_protocols": ["clawtune.host-kb.v1"],
                    "pmu": self._pmu.diagnostics(),
                }
        if op == "pmu_begin":
            return self.pmu_begin(request)
        if op == "pmu_finish":
            return self.pmu_finish(request)
        if op == "pmu_abort":
            return self.pmu_abort(request)
        if op == "begin":
            return self.begin(request)
        if op == "finish":
            return self.finish(request)
        if op == "abort":
            return self.abort(request)
        if op == "shutdown":
            self.close()
            return {"ok": True, "v": PROTOCOL_VERSION, "state": "closed"}
        raise ValueError("unsupported_operation")

    def pmu_begin(self, request: Mapping[str, Any]) -> dict[str, Any]:
        execution_id = _safe_execution_id(request.get("execution_id"))
        trusted_root_pid = int(request.get("trusted_root_pid") or 0)
        if trusted_root_pid <= 0:
            raise ValueError("invalid_trusted_root_pid")
        profile = self._pmu.begin(execution_id, trusted_root_pid)
        return {
            "ok": True,
            "v": PROTOCOL_VERSION,
            "execution_id": execution_id,
            "state": (
                "observing"
                if profile is None
                else profile.coverage.status
            ),
            "pmu_profile": None if profile is None else profile.to_dict(),
        }

    def pmu_finish(self, request: Mapping[str, Any]) -> dict[str, Any]:
        execution_id = _safe_execution_id(request.get("execution_id"))
        profile = self._pmu.finish(execution_id)
        artifact_path = self._artifact_root / f"pmu-profile-{execution_id}.json"
        written = False
        if os.environ.get("CLAWBOX_RETAIN_PMU_ARTIFACTS", "0") == "1":
            written = write_pmu_profile(artifact_path, profile)
        self._pmu.take(execution_id)
        return {
            "ok": True,
            "v": PROTOCOL_VERSION,
            "execution_id": execution_id,
            "state": "complete",
            "pmu_quality": profile.coverage.status,
            "artifact_path": str(artifact_path) if written else "",
            "pmu_profile": profile.to_dict(),
        }

    def pmu_abort(self, request: Mapping[str, Any]) -> dict[str, Any]:
        execution_id = _safe_execution_id(request.get("execution_id"))
        profile = self._pmu.abort(execution_id)
        self._pmu.take(execution_id)
        return {
            "ok": True,
            "v": PROTOCOL_VERSION,
            "execution_id": execution_id,
            "state": "aborted",
            "pmu_quality": profile.coverage.status,
            "pmu_profile": profile.to_dict(),
        }

    def begin(self, request: Mapping[str, Any]) -> dict[str, Any]:
        execution_id = _safe_execution_id(request.get("execution_id"))
        command = str(request.get("command") or "")
        if not command or len(command.encode("utf-8")) > MAX_COMMAND_BYTES:
            raise ValueError("invalid_command")
        execution_command = str(request.get("execution_command") or command)
        if (not execution_command
                or len(execution_command.encode("utf-8")) > MAX_COMMAND_BYTES):
            raise ValueError("invalid_execution_command")
        # Only supervised calls have a distinct shell subtree to map. Keep
        # execution_command intact for whole-call accounting and verification.
        supervised = request.get("transparent_supervisor", False)
        if not isinstance(supervised, bool):
            raise ValueError("invalid_transparent_supervisor")
        if supervised:
            payload = request.get("mapping_command")
            if (not isinstance(payload, str) or not payload
                    or len(payload.encode("utf-8")) > MAX_COMMAND_BYTES):
                raise ValueError("invalid_mapping_command")
        cgroup_path = str(request.get("cgroup_path") or "")
        if not cgroup_path or Path(cgroup_path).resolve() == Path("/sys/fs/cgroup"):
            raise ValueError("invalid_cgroup_path")
        trusted_root_pid = int(request.get("trusted_root_pid") or 0)
        if trusted_root_pid <= 0:
            raise ValueError("invalid_trusted_root_pid")
        repo = str(request.get("repo") or "unknown/unknown")
        artifact_path = self._artifact_root / f"clause-telemetry-{execution_id}.json"
        with self._lock:
            if self._closed:
                raise RuntimeError("collector_service_closed")
            if execution_id in self._active:
                raise ValueError("execution_already_active")
            if len(self._active) >= self._max_active:
                raise RuntimeError("active_execution_limit_reached")
            collector = ClauseTelemetryCollector(
                container_id=None,
                container_executable="docker",
                repo=repo,
                artifact_path=artifact_path,
                cgroup_path=cgroup_path,
                trusted_root_pid=trusted_root_pid,
            )
            try:
                if supervised:
                    token = collector.begin_tool_call(
                        execution_id, command, execution_command=execution_command,
                        mapping_command=payload, transparent_supervisor=True,
                    )
                else:
                    token = collector.begin_tool_call(
                        execution_id, command, execution_command=execution_command,
                    )
            except BaseException:
                collector.finalize(replay_execution="incomplete", write_artifact=self._retain)
                raise
            self._active[execution_id] = (collector, token, artifact_path)
        return {
            "ok": True,
            "v": PROTOCOL_VERSION,
            "execution_id": execution_id,
            "artifact_path": str(artifact_path) if self._retain else "",
            "state": "observing",
        }

    def _pop(self, execution_id: str) -> tuple[ClauseTelemetryCollector, Any, Path]:
        with self._lock:
            active = self._active.pop(execution_id, None)
        if active is None:
            raise ValueError("execution_not_active")
        return active

    def finish(self, request: Mapping[str, Any]) -> dict[str, Any]:
        execution_id = _safe_execution_id(request.get("execution_id"))
        return_code = int(request.get("return_code") or 0)
        collector, token, artifact_path = self._pop(execution_id)
        retain = request.get("retain_artifact", self._retain) is True
        timings = {}
        def measured(name, operation, *args, **kwargs):
            started, cpu = time.monotonic(), time.thread_time()
            try:
                return operation(*args, **kwargs)
            finally:
                timings[name] = {"seconds": time.monotonic() - started,
                                 "thread_cpu_seconds": time.thread_time() - cpu}
        try:
            call = measured('finish_tool_call', collector.finish_tool_call,
                token,
                replay_response={
                    "result": str(request.get("result") or ""),
                    "stderr": str(request.get("stderr") or ""),
                    "returncode": return_code,
                },
            )
            timings.update(getattr(collector, 'analysis_timings', {}))
            artifact = measured('finalize', collector.finalize,
                                replay_execution="completed", write_artifact=retain)
            # Keep the integrity witnesses used by result validation, without
            # raw process events, maps, timelines, or a telemetry file.
            evidence = {key: artifact.get(key) for key in
                ('version', 'provenance', 'cleanup', 'collection_validity', 'telemetry_loss_total')}
            evidence['collector'] = {'health': (artifact.get('collector') or {}).get('health')}
            evidence['calls'] = [{key: call.get(key) for key in
                ('tool_call_id', 'eligible_for_kb', 'invalid_reasons', 'provenance')}]
            evidence['calls'][0]['clauses'] = [{'cpu_ns_cumulative': row.get('cpu_ns_cumulative')}
                                             for row in call.get('clauses', [])]
            observation = None
            observation_error = None
            if request.get('prediction_receipt'):
                from clawbox.experiments.knowledge.observation import compact_observation
                try:
                    observation = measured('compact_observation', compact_observation, call=call, artifact=artifact, stats=request['resource_stats'],
                        repository=request['repository'], session_id=request['session_id'],
                        execution_id=execution_id, receipt=request['prediction_receipt'], command=call['command'],
                        exit_code=return_code, timed_out=bool(request.get('timed_out')),
                        cancelled=bool(request.get('cancelled')), tool_name=request.get('tool_name') or 'exec')
                except Exception as exc:
                    observation_error = f"{type(exc).__name__}: {exc}"
            return {
                "ok": True,
                "timings": timings,
                "v": PROTOCOL_VERSION,
                "execution_id": execution_id,
                "artifact_path": str(artifact_path) if retain else "",
                "observation": observation,
                "observation_error": observation_error,
                "telemetry_evidence": evidence,
                "eligible_for_kb": call.get("eligible_for_kb") is True,
                "telemetry_quality": call.get("telemetry_quality"),
                "collection_validity": artifact.get("collection_validity"),
                "cleanup": artifact.get("cleanup"),
                "loss_total": int(
                    (artifact.get("telemetry_loss_total") or {}).get("total") or 0
                ),
            }
        except BaseException:
            try:
                collector.finalize(replay_execution="incomplete", write_artifact=self._retain)
            except BaseException:
                pass
            raise

    def abort(self, request: Mapping[str, Any]) -> dict[str, Any]:
        execution_id = _safe_execution_id(request.get("execution_id"))
        collector, _token, artifact_path = self._pop(execution_id)
        collector.finalize(replay_execution="incomplete", write_artifact=self._retain)
        return {
            "ok": True,
            "v": PROTOCOL_VERSION,
            "execution_id": execution_id,
            "artifact_path": str(artifact_path) if self._retain else "",
            "state": "aborted",
        }

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            active = list(self._active.items())
            self._active.clear()
        for _execution_id, (collector, _token, _path) in active:
            try:
                collector.finalize(replay_execution="incomplete", write_artifact=self._retain)
            except BaseException:
                pass
        self._pmu.close()


if hasattr(socketserver, "ThreadingUnixStreamServer"):

    class _Server(socketserver.ThreadingUnixStreamServer):  # type: ignore[attr-defined]
        daemon_threads = True
        allow_reuse_address = False

        def __init__(self, path: str, service: CollectorService) -> None:
            self.service = service
            super().__init__(path, _Handler)

else:

    class _Server:  # pragma: no cover - the service only runs in Linux guests
        def __init__(self, path: str, service: CollectorService) -> None:
            raise RuntimeError("Unix sockets are unavailable on this platform")


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
        if not raw or len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
            response = {"ok": False, "error": "invalid_request_frame"}
        else:
            try:
                request = json.loads(raw)
                if not isinstance(request, Mapping):
                    raise ValueError("request_must_be_object")
                response = self.server.service.dispatch(request)  # type: ignore[attr-defined]
                if request.get("op") == "shutdown" and response.get("ok") is True:
                    threading.Thread(
                        target=self.server.shutdown, daemon=True  # type: ignore[attr-defined]
                    ).start()
            except BaseException as exc:
                response = {
                    "ok": False,
                    "v": PROTOCOL_VERSION,
                    "error": f"{type(exc).__name__}: {exc}",
                }
        self.wfile.write(json.dumps(response, sort_keys=True).encode("utf-8") + b"\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--artifact-root", type=Path, required=True)
    parser.add_argument("--max-active", type=int, default=16)
    parser.add_argument("--pmu-max-fds", type=int)
    parser.add_argument("--prewarm", action="store_true",
                        help="compile and attach BPF before publishing readiness")
    parser.add_argument("--token-file", type=Path,
                        help="create a root-only token for a resident guest collector")
    parser.add_argument("--ready-file", type=Path,
                        help="publish readiness after initialization and socket binding")
    args = parser.parse_args(argv)
    if args.ready_file:
        args.ready_file.unlink(missing_ok=True)
    _prepare_guest_mounts()
    token = os.environ.get("CLAWTUNE_GUEST_COLLECTOR_TOKEN", "")
    if args.token_file:
        token = secrets.token_hex(32)
        args.token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(args.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(token)
    if args.prewarm:
        # The process and guest kernel are snapshotted together. No execution
        # scope or measurement window is opened while preparing the template.
        prepare_shared_bpf_source()
    service = CollectorService(
        token=token,
        artifact_root=args.artifact_root,
        max_active=max(1, args.max_active),
        pmu_enabled=os.environ.get("CLAWTUNE_PMU_ENABLED", "true").lower()
        in {"1", "true", "yes", "on"},
        pmu_max_fds=(args.pmu_max_fds if args.pmu_max_fds is not None
                     else _optional_positive_int_env("CLAWTUNE_PMU_MAX_FDS")),
        pmu_reliable_ratio=_ratio_env(
            "CLAWTUNE_PMU_RELIABLE_RUNNING_RATIO", 0.95
        ),
    )
    args.socket.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        args.socket.unlink()
    except FileNotFoundError:
        pass
    server = _Server(str(args.socket), service)
    os.chmod(args.socket, 0o600)

    def stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        if args.ready_file:
            args.ready_file.write_text(json.dumps({
                "pid": os.getpid(), "prewarmed": args.prewarm,
                "bpf_runtime": _bpf_runtime_diagnostics(),
            }))
        server.serve_forever(poll_interval=0.1)
    finally:
        if args.ready_file:
            args.ready_file.unlink(missing_ok=True)
        server.server_close()
        service.close()
        try:
            args.socket.unlink()
        except FileNotFoundError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
