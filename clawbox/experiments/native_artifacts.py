"""Fail-closed collection and joining of native Tool-VM artifacts.

The Runtime owns the Agent process, but the Tool VM owns the authoritative
bridge, cgroup, and eBPF records.  This module copies those records over the
same native SSH data path in an explicit non-Agent phase and validates the
exact execution-ID join before a managed result can be accepted.
"""
from __future__ import annotations

from .control_timing import span, operation

import base64
import binascii
import gzip
import io
import json
import math
import re
import shlex
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from clawbox.common.execution import CommandResult
from clawbox.tuning.schema import PmuProfile

from .openclaw_driver import (
    NativeSSHConfig, openclaw_real_ssh_path, split_native_ssh_target,
)


_ARTIFACT_MARKER = "__CLAWBOX_ARTIFACT_V1__"
_ARTIFACT_GZIP_MARKER = "__CLAWBOX_ARTIFACT_GZIP_V1__"
_ARTIFACT_TAR_GZIP_MARKER = "__CLAWBOX_ARTIFACT_TAR_GZIP_V1__"
_ARTIFACT_END = "__CLAWBOX_ARTIFACT_END__"
_SAFE_FILENAME = re.compile(r"^[A-Za-z0-9_.-]{1,255}$")
_SAFE_EXECUTION_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_EXECUTION_ENVELOPE_PREFIX = "__CBX_EXEC_1__"
# Clause telemetry for syscall-heavy traces can legitimately exceed 64 MiB in
# its pretty-printed on-disk form. The export is already gzip-compressed and
# transferred in fixed chunks, so retain a bounded safety limit without
# rejecting valid evidence from those traces.
_MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
_TOOL_RESOURCE_ROOT = "/var/lib/clawtune/artifacts/tool-resource"
_ARTIFACT_EXPORT = "/run/clawbox-ssh/artifact-export"
_ARTIFACT_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class NativeToolArtifactCollection:
    """Copied Tool records and the strict validation verdict for one session."""

    root: Path
    bridge_records: tuple[dict[str, Any], ...]
    cgroup_artifacts: dict[str, dict[str, Any]]
    clause_artifacts: dict[str, dict[str, Any]]
    validation: dict[str, Any]
    pmu_artifacts: dict[str, dict[str, Any]] = field(default_factory=dict)


def _collection_command() -> str:
    """Emit one framed tar/gzip stream of Tool artifacts.

    The command is deliberately setup/validation-only: it uses the preserved
    real OpenSSH client from the Runtime and is not an Agent operation.  The
    framing prevents JSONL contents from being confused with command output.
    """
    artifact_root = f"{_TOOL_RESOURCE_ROOT}/.."
    return (
        "set -eu; "
        f"cd {shlex.quote(artifact_root)}; "
        "[ -f tool-bridge.jsonl ]; "
        f"printf '%s\\n' {_ARTIFACT_TAR_GZIP_MARKER}; "
        "{ printf '%s\\0' tool-bridge.jsonl; "
        "find tool-resource -maxdepth 1 -type f -name '*.json' -print0 | sort -z; } "
        "| tar -czf - --null --verbatim-files-from -T - "
        "| base64 | tr -d '\\n'; printf '\\n'; "
        f"printf '%s\\n' {_ARTIFACT_END}"
    )


def _direct_ssh_command(ssh: NativeSSHConfig, identity_file: str,
                        known_hosts_file: str, remote_command: str, *,
                        ssh_executable: str = "/usr/bin/ssh") -> str:
    user, host, port = split_native_ssh_target(ssh.target)
    host_argument = f"[{host}]" if ":" in host else host
    args = [
        ssh_executable, "-i", identity_file,
        "-o", f"UserKnownHostsFile={known_hosts_file}",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostkeys=no",
        "-o", f"HostKeyAlias={ssh.host_key_alias}",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "-p", str(port), f"{user}@{host_argument}", remote_command,
    ]
    return shlex.join(args)


@operation('finalize.large_export')
def _collect_large_artifact_stream(runtime_executor: Any, ssh: NativeSSHConfig,
                                   identity_file: str, known_hosts_file: str, *,
                                   ssh_executable: str = "/usr/bin/ssh") -> CommandResult:
    """Read a fixed export in chunks below the Tool bridge's stdout limit."""
    def execute(remote: str) -> CommandResult:
        result = runtime_executor.execute(
            _direct_ssh_command(
                ssh, identity_file, known_hosts_file, remote,
                ssh_executable=ssh_executable,
            ), 60,
        )
        if result.exit_code:
            raise RuntimeError(f"Tool artifact export failed: {result.stderr[-2000:]}")
        return result

    # Capture once. Reading chunks itself creates maintenance telemetry, which
    # must not change the file being transferred between successive reads.
    with span('finalize.fixed_export'):
        size_result = execute(
            f"( {_collection_command()} ) > {_ARTIFACT_EXPORT} && "
            f"wc -c < {_ARTIFACT_EXPORT}"
        )
    size = int(size_result.stdout.strip())
    chunks = []
    for offset in range(0, size, _ARTIFACT_CHUNK_BYTES):
        with span('finalize.chunk', offset=offset) as timing:
            result = execute(
                f"dd if={_ARTIFACT_EXPORT} bs={_ARTIFACT_CHUNK_BYTES} "
                f"skip={offset // _ARTIFACT_CHUNK_BYTES} count=1 2>/dev/null"
            )
        expected_size = min(_ARTIFACT_CHUNK_BYTES, size - offset)
        if len(result.stdout.encode("ascii")) != expected_size:
            raise RuntimeError(f"Tool artifact export chunk at {offset} is incomplete")
        timing['bytes'] = expected_size
        chunks.append(result.stdout)
    return CommandResult(0, "".join(chunks), "", 0.0)


@operation('finalize.decode')
def _decode_framed_artifacts(stdout: str) -> dict[str, bytes]:
    lines = stdout.splitlines()
    result: dict[str, bytes] = {}
    index = 0
    ended = False
    while index < len(lines):
        line = lines[index]
        if line == _ARTIFACT_END:
            ended = True
            if any(item.strip() for item in lines[index + 1:]):
                raise ValueError("Tool artifact stream has data after its end marker")
            break
        if line == _ARTIFACT_TAR_GZIP_MARKER:
            index += 1
            if index >= len(lines):
                raise ValueError("Tool artifact archive has no payload")
            try:
                archive_raw = base64.b64decode(lines[index].strip(), validate=True)
                # Stream once. In seekable gzip mode, extracting hundreds of
                # members after getmembers() repeatedly seeks/re-decompresses
                # the archive and turns a few MiB into seconds of CPU work.
                with tarfile.open(fileobj=io.BytesIO(archive_raw), mode="r|gz") as archive:
                    for member in archive:
                        parts = tuple(member.name.split("/"))
                        if (not member.isfile() or member.name.startswith("/")
                                or any(part in {"", ".", ".."} for part in parts)
                                or len(parts) not in {1, 2}):
                            raise ValueError("Tool artifact archive has an unsafe member")
                        if len(parts) == 2 and parts[0] != "tool-resource":
                            raise ValueError("Tool artifact archive has an unsafe member")
                        name = parts[-1]
                        if not _SAFE_FILENAME.fullmatch(name):
                            raise ValueError(f"unsafe Tool artifact filename: {name!r}")
                        if name in result:
                            raise ValueError(f"duplicate Tool artifact: {name}")
                        if member.size > _MAX_ARTIFACT_BYTES:
                            raise ValueError(
                                f"Tool artifact {name} is {member.size} bytes; "
                                f"limit is {_MAX_ARTIFACT_BYTES} bytes"
                            )
                        source = archive.extractfile(member)
                        if source is None:
                            raise ValueError(f"Tool artifact {name} is unreadable")
                        payload = source.read(_MAX_ARTIFACT_BYTES + 1)
                        if len(payload) != member.size:
                            raise ValueError(f"Tool artifact {name} is incomplete")
                        result[name] = payload
            except (ValueError, binascii.Error, tarfile.TarError) as exc:
                raise ValueError(
                    f"Tool artifact archive is invalid: {type(exc).__name__}: {exc}"
                ) from exc
            index += 1
            continue
        compressed = line.startswith(_ARTIFACT_GZIP_MARKER)
        marker = _ARTIFACT_GZIP_MARKER if compressed else _ARTIFACT_MARKER
        if not line.startswith(marker):
            raise ValueError("Tool artifact stream has an unexpected output line")
        name = line.removeprefix(marker)
        if not _SAFE_FILENAME.fullmatch(name):
            raise ValueError(f"unsafe Tool artifact filename: {name!r}")
        if name in result:
            raise ValueError(f"duplicate Tool artifact: {name}")
        index += 1
        if index >= len(lines):
            raise ValueError(f"Tool artifact {name} has no payload")
        encoded = lines[index].strip()
        try:
            payload = base64.b64decode(encoded, validate=True)
            if compressed:
                payload = gzip.decompress(payload)
        except (ValueError, binascii.Error) as exc:
            raise ValueError(f"Tool artifact {name} is not valid base64") from exc
        if len(payload) > _MAX_ARTIFACT_BYTES:
            raise ValueError(
                f"Tool artifact {name} is {len(payload)} bytes; "
                f"limit is {_MAX_ARTIFACT_BYTES} bytes"
            )
        result[name] = payload
        index += 1
    if not ended:
        raise ValueError("Tool artifact stream is missing its end marker")
    return result


def _json_object(raw: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _jsonl(raw: bytes, label: str) -> list[dict[str, Any]]:
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} is not UTF-8 JSONL") from exc
    records: list[dict[str, Any]] = []
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        record = _json_object(line.encode(), f"{label}:{line_number}")
        records.append(record)
    return records


def _runtime_request_failure(record: dict[str, Any]) -> tuple[str, str] | None:
    """Return an explicit pre-execution Runtime failure and its message."""
    result = (record.get("output") or {}).get("result") or {}
    details = result.get("details") or {}
    message = str(details.get("error") or "") or "\n".join(
        str(item.get("text") or "") for item in result.get("content", [])
        if isinstance(item, dict)
    )
    execution = record.get("execution") or {}
    # A payload or Tool cgroup proves the request crossed the execution
    # boundary. Such failures must remain in the exact-ID join.
    if execution.get("payload_pid") or execution.get("cgroup_path"):
        return None
    if ("command was not executed" in message
            and details.get("failureKind") == "runtime-error"):
        return "command_not_executed", message
    if (details.get("status") in ("error", "failed")
            and "exec preflight:" in message):
        return "exec_preflight_refused", message
    if (details.get("status") in ("error", "failed")
            and re.search(r"(?:ssh exited with code|Error code:) 125\b", message)):
        return "ssh_transport_failed", message
    return None


def _runtime_files(paths: list[str]):
    for rendered_path in paths:
        path = Path(rendered_path)
        if "tool-resource" in path.parts or path.suffix != ".jsonl":
            continue
        if not path.is_file():
            raise ValueError(f"Runtime ClawTune trace is missing: {path}")
        yield path


def _runtime_tools(path: Path):
    """Validate every line, including non-tool records, without retaining the file."""
    decode = json.JSONDecoder().decode
    number = 0
    try:
        with path.open(encoding="utf-8") as stream:
            for chunk in stream:
                for line in chunk.splitlines():
                    number += 1
                    if not line or line.isspace():
                        continue
                    try:
                        record = decode(line.removeprefix("\ufeff"))
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"{path}:{number} is not valid JSON") from exc
                    if not isinstance(record, dict):
                        raise ValueError(f"{path}:{number} must be a JSON object")
                    if record.get("kind") == "tool":
                        yield record
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not UTF-8 JSONL") from exc


def _remember_failure(failures, record, failure):
    reason, message = failure
    key = (record.get("session_id"), record.get("trace_id"),
           record.get("span_id"), record.get("name"), reason, message)
    if key not in failures:
        failures[key] = {
            "session_id": record.get("session_id"), "run_id": record.get("run_id"),
            "call_id": record.get("span_id"), "tool": record.get("name"),
            "execution_id": (record.get("execution") or {}).get("execution_id"),
            "reason": reason, "message": message,
        }


def runtime_request_failures(paths: list[str], *, runtime_id: str) -> list[dict[str, Any]]:
    """Report raw refusals even for traces that cannot pass the execution join."""
    failures = {}
    for path in _runtime_files(paths):
        for record in _runtime_tools(path):
            if (record.get("record_type") == "span_end"
                    and record.get("runtime_id") in (None, runtime_id)):
                failure = _runtime_request_failure(record)
                if failure is not None:
                    _remember_failure(failures, record, failure)
    return list(failures.values())


def _mirror_key(record):
    return (record.get("trace_id"), record.get("span_id"), record.get("session_id"),
            record.get("name"), (record.get("status") or {}).get("code"),
            (record.get("output") or {}).get("exit_code"))


def _merge_mirror(current, incoming):
    def detail(record):
        return sum(record["execution"].get(key) is not None for key in (
            "requested_command", "effective_command", "payload_command",
        ))

    def fill(preferred, fallback):
        for key, value in fallback.items():
            if preferred.get(key) is None and value is not None:
                preferred[key] = value

    if detail(incoming) > detail(current):
        current, incoming = incoming, current
    fill(current, incoming)
    fill(current["execution"], incoming["execution"])
    return current


@operation('finalize.runtime_parse')
def _runtime_spans(
    paths: list[str], *, collection_runtime_id: str | None = None,
    request_failures: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Load Runtime ClawTune tool span ends from the copied trace files.

    ClawTune can persist the same logical span through its direct writer and
    its sidecar-normalized writer.  The direct schema-6 writer scopes identity
    by the per-Runtime collection root and may omit ``runtime_id`` inside each
    row.  A caller that collected one such private root supplies that identity
    explicitly; an identity present in a row is never replaced.  Collapse only
    mirrored records that have the same trace/span/execution identity and agree
    on outcome; distinct spans reusing one execution ID remain visible to the
    strict join check.
    """
    failures = {}
    spans: list[dict[str, Any]] = []
    positions: dict[str, list[int]] = {}
    rejected_span_keys: set[tuple[str, str, str, str]] = set()

    def logical_span_key(record: dict[str, Any]) -> tuple[str, str, str, str]:
        execution = record.get("execution") or {}
        return tuple(str(value or "") for value in (
            record.get("trace_id"), record.get("span_id"),
            record.get("session_id"), execution.get("execution_id"),
        ))

    for path in _runtime_files(paths):
        starts: dict[tuple, str | None] = {}
        for record in _runtime_tools(path):
            kind = record.get("record_type")
            if kind not in ("span_start", "span_end"):
                continue
            if record.get("runtime_id") is None and collection_runtime_id is not None:
                record["runtime_id"] = collection_runtime_id
                record["runtime_id_source"] = "clawbox_private_collection_scope"
            key = (record.get("gateway_id"), record.get("runtime_id"), record.get("trace_id"),
                   record.get("span_id"), record.get("session_id"))
            if kind == "span_start":
                payload = record.get("input")
                args = payload.get("requested_args") if isinstance(payload, dict) else None
                starts[key] = args.get("command") if isinstance(args, dict) else None
                continue
            execution = record.get("execution")
            report = request_failures is not None and record.get("runtime_id") == collection_runtime_id
            failure = _runtime_request_failure(record) if report else None
            if failure is not None:
                _remember_failure(failures, record, failure)
            if not isinstance(execution, dict):
                continue
            command = starts.get(key)
            if isinstance(command, str):
                execution = {"requested_command": command, **execution}
                record["execution"] = execution
            explicit_id = str(execution.get("execution_id") or "")
            envelope_id = _runtime_envelope_execution_id(
                execution.get("effective_command")
            )
            if explicit_id and envelope_id and explicit_id != envelope_id:
                raise ValueError(
                    "Runtime ClawTune structured/envelope execution identity mismatch"
                )
            if not explicit_id and envelope_id:
                execution = {
                    **execution,
                    "execution_id": envelope_id,
                    "execution_id_source": "effective_command_envelope_recovery",
                }
                record = {**record, "execution": execution}
                explicit_id = envelope_id
            if not explicit_id:
                continue
            # The direct writer can mirror a sidecar-normalized rejection as
            # a superficially successful span. Remember the logical identity
            # and remove every mirror after all trace files have been read.
            # Otherwise the successful-looking fallback becomes an invented
            # native execution with no policy or Tool-side artifact.
            if not report:
                failure = _runtime_request_failure(record)
            if failure is not None:
                key = logical_span_key(record)
                if all(key):
                    rejected_span_keys.add(key)
                continue
            indices = positions.setdefault(explicit_id, [])
            for index in indices:
                if _mirror_key(spans[index]) == _mirror_key(record):
                    spans[index] = _merge_mirror(spans[index], record)
                    break
            else:
                indices.append(len(spans))
                spans.append(record)
    if request_failures is not None:
        request_failures.extend(failures.values())
    if not rejected_span_keys:
        return [spans[index] for indices in positions.values() for index in indices]
    surviving: dict[str, list[dict[str, Any]]] = {}
    for record in spans:
        if logical_span_key(record) not in rejected_span_keys:
            surviving.setdefault(str(record["execution"]["execution_id"]), []).append(record)
    return [record for group in surviving.values() for record in group]


def _runtime_envelope_execution_id(effective_command: Any) -> str | None:
    """Recover an exact ID from ClawTune's own first-line exec envelope.

    A Runtime span can retain the wrapped command while its structured
    correlation field is null (observed under high scheduling contention).
    This is not a fuzzy command join: only the versioned ClawTune envelope at
    byte zero is accepted, and malformed or unsafe identities remain absent so
    the normal exact-ID validation fails closed.
    """
    if not isinstance(effective_command, str):
        return None
    header, separator, _payload = effective_command.partition("\n")
    if not separator or not header.startswith(_EXECUTION_ENVELOPE_PREFIX):
        return None
    encoded = header.removeprefix(_EXECUTION_ENVELOPE_PREFIX)
    if encoded.startswith("b64:"):
        value = encoded.removeprefix("b64:")
        try:
            metadata = json.loads(base64.urlsafe_b64decode(
                value + "=" * (-len(value) % 4)
            ))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(metadata, dict) or metadata.get("v") != 1:
            return None
        execution_id = str(metadata.get("execution_id") or "")
    elif encoded.startswith("{"):
        try:
            metadata = json.loads(encoded)
        except json.JSONDecodeError:
            return None
        if not isinstance(metadata, dict) or metadata.get("v") != 1:
            return None
        execution_id = str(metadata.get("execution_id") or "")
    else:
        execution_id = encoded.strip()
    return execution_id if _SAFE_EXECUTION_ID.fullmatch(execution_id) else None


def _validate_cgroup(payload: dict[str, Any], execution_id: str) -> None:
    if payload.get("schema") != "cgroup_resource_v1":
        raise ValueError(f"{execution_id}: unsupported cgroup artifact schema")
    if payload.get("execution_id") != execution_id:
        raise ValueError(f"{execution_id}: cgroup artifact identity mismatch")
    if payload.get("source") != "cgroup-v2":
        raise ValueError(f"{execution_id}: cgroup artifact is not cgroup-v2")
    for key in ("ts_start", "ts_end", "cpu_utilization_avg_cores", "memory_rss_peak_bytes"):
        value = payload.get(key)
        if value is None and key not in {"ts_start", "ts_end"}:
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value)) or value < 0):
            raise ValueError(f"{execution_id}: cgroup artifact has invalid {key}")
    if payload["ts_end"] < payload["ts_start"]:
        raise ValueError(f"{execution_id}: cgroup artifact end precedes start")


def _validate_backend_maintenance_cgroup(
    payload: dict[str, Any], execution_id: str,
) -> bool:
    """Validate maintenance telemetry, returning whether it used a fallback.

    Very short SSH-backend probes can finish before the guest cgroup sampler
    obtains its first reading. These calls are outside the measured agent-tool
    workload and never train either KB, so an explicitly ineligible
    process-tree artifact is acceptable. Agent-tool executions continue to use
    the strict cgroup-v2 validator above.
    """
    if payload.get("source") == "cgroup-v2":
        _validate_cgroup(payload, execution_id)
        return False
    if payload.get("schema") != "cgroup_resource_v1":
        raise ValueError(f"{execution_id}: unsupported cgroup artifact schema")
    if payload.get("execution_id") != execution_id:
        raise ValueError(f"{execution_id}: cgroup artifact identity mismatch")
    if payload.get("source") != "process-tree":
        raise ValueError(f"{execution_id}: unsupported maintenance cgroup fallback")
    if payload.get("fallback_used") is not True:
        raise ValueError(f"{execution_id}: maintenance cgroup fallback is not declared")
    if payload.get("sampling_quality") != "degraded":
        raise ValueError(f"{execution_id}: maintenance cgroup fallback is not degraded")
    memory_eligible = payload.get("memory_eligible")
    if memory_eligible is False:
        if not str(payload.get("memory_unavailable_reason") or "").strip():
            raise ValueError(f"{execution_id}: maintenance cgroup fallback has no reason")
    elif memory_eligible is True:
        if payload.get("memory_measurement") != "guest_memtotal_minus_memavailable":
            raise ValueError(f"{execution_id}: maintenance fallback has unknown memory measurement")
        if not str(payload.get("memory_environment_id") or "").strip():
            raise ValueError(f"{execution_id}: maintenance fallback has no memory environment")
        if payload.get("memory_unavailable_reason") is not None:
            raise ValueError(f"{execution_id}: eligible maintenance memory is marked unavailable")
        for key in (
            "memory_baseline_bytes", "memory_extra_peak_bytes", "memory_total_peak_bytes",
        ):
            value = payload.get(key)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(float(value)) or value < 0):
                raise ValueError(f"{execution_id}: maintenance fallback has invalid {key}")
        if payload["memory_total_peak_bytes"] < payload["memory_baseline_bytes"]:
            raise ValueError(f"{execution_id}: maintenance memory peak precedes baseline")
    else:
        raise ValueError(f"{execution_id}: maintenance fallback has no memory eligibility")
    if payload.get("cgroup_setup_error") or payload.get("cgroup_read_error"):
        raise ValueError(f"{execution_id}: cgroup artifact reports a read/setup error")
    if payload.get("collector_errors"):
        raise ValueError(f"{execution_id}: cgroup artifact reports collector errors")
    for key in ("ts_start", "ts_end", "cpu_utilization_avg_cores", "memory_rss_peak_bytes"):
        value = payload.get(key)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value)) or value < 0):
            raise ValueError(f"{execution_id}: cgroup artifact has invalid {key}")
    if payload["ts_end"] < payload["ts_start"]:
        raise ValueError(f"{execution_id}: cgroup artifact end precedes start")
    return True


def _validate_clause(payload: dict[str, Any], execution_id: str) -> None:
    if payload.get("version") != 2:
        raise ValueError(f"{execution_id}: unsupported clause telemetry version")
    if (payload.get("provenance") or {}).get("collector") != "ebpf_ebpf":
        raise ValueError(f"{execution_id}: clause telemetry is not from eBPF")
    if payload.get("cleanup") != "ok":
        raise ValueError(f"{execution_id}: clause collector cleanup is not ok")
    calls = payload.get("calls")
    if not isinstance(calls, list) or len(calls) != 1:
        raise ValueError(f"{execution_id}: clause telemetry call count is not exactly one")
    call = calls[0]
    if not isinstance(call, dict) or call.get("tool_call_id") != execution_id:
        raise ValueError(f"{execution_id}: clause telemetry identity mismatch")
    # A task cannot accumulate more CPU than all guest CPUs since boot.
    # This catches incompatible BCC kernel layouts that otherwise look like
    # healthy, loss-free collections while reading pointers as CPU counters.
    provenance = call.get("provenance") or {}
    uptime_ns = provenance.get("call_ended_monotonic_ns")
    cores = provenance.get("quota_cores")
    if isinstance(uptime_ns, (int, float)) and isinstance(cores, (int, float)):
        for clause in call.get("clauses") or []:
            cpu_ns = clause.get("cpu_ns_cumulative")
            if isinstance(cpu_ns, (int, float)) and not 0 <= cpu_ns <= uptime_ns * cores:
                raise ValueError(
                    f"{execution_id}: impossible eBPF CPU counter; check guest kernel headers"
                )


def _validate_non_kb_clause(payload: dict[str, Any], execution_id: str) -> None:
    """Validate identity/integrity for filesystem calls that never train a KB."""
    if payload.get("version") != 2:
        raise ValueError(f"{execution_id}: unsupported clause telemetry version")
    if (payload.get("provenance") or {}).get("collector") != "ebpf_ebpf":
        raise ValueError(f"{execution_id}: clause telemetry is not from eBPF")
    if payload.get("cleanup") != "ok":
        raise ValueError(f"{execution_id}: clause collector cleanup is not ok")
    loss = payload.get("telemetry_loss_total")
    if not isinstance(loss, dict) or loss.get("total") != 0:
        raise ValueError(f"{execution_id}: clause telemetry reports event loss")
    calls = payload.get("calls")
    if not isinstance(calls, list) or len(calls) != 1:
        raise ValueError(f"{execution_id}: clause telemetry call count is not exactly one")
    call = calls[0]
    if not isinstance(call, dict) or call.get("tool_call_id") != execution_id:
        raise ValueError(f"{execution_id}: clause telemetry identity mismatch")
    validity = payload.get("collection_validity")
    if validity == "valid":
        if call.get("eligible_for_kb") is not True:
            raise ValueError(f"{execution_id}: valid non-KB clause telemetry has inconsistent eligibility")
        return
    reasons = call.get("invalid_reasons")
    no_exec_tree = (
        isinstance(reasons, list) and len(reasons) == 1
        and isinstance(reasons[0], dict)
        and reasons[0].get("kind") == "analysis_failure"
        and "reason=no_exec_images" in str(reasons[0].get("detail") or "")
    )
    # Filesystem helpers never train a command model. A short shell helper can
    # have a complete, correctly attributed event stream while its static
    # clauses do not match an exec image (for example shell builtins). Keep
    # that model limitation as ineligible telemetry, not an execution failure.
    # Collector, identity, loss and command-tree integrity remain mandatory.
    unmatched_static_tree = (
        isinstance(reasons, list) and bool(reasons)
        and all(isinstance(reason, dict)
                and reason.get("kind") == "unmatched_static_clause"
                for reason in reasons)
        and ((call.get("provenance") or {}).get("command_tree") or {}).get("status") == "ok"
    )
    model_ineligible = (
        validity == "invalid"
        and call.get("eligible_for_kb") is False
        and (no_exec_tree or unmatched_static_tree)
        and (payload.get("collector") or {}).get("health") == "healthy"
    )
    if not model_ineligible:
        raise ValueError(f"{execution_id}: non-KB clause telemetry has an unexpected invalid state")


def _is_preflight_rejection(span: dict[str, Any]) -> bool:
    details = ((span.get("output") or {}).get("result") or {}).get("details")
    execution = span.get("execution") or {}
    return (
        span.get("name") == "exec"
        and isinstance(details, dict)
        and details.get("status") == "error"
        and str(details.get("error") or "").startswith("exec preflight:")
        and not execution.get("payload_pid")
        and not execution.get("cgroup_path")
    )


@operation('finalize.validate_join')
def validate_native_tool_join(
    *, bridge_records: list[dict[str, Any]],
    cgroup_artifacts: dict[str, dict[str, Any]],
    clause_artifacts: dict[str, dict[str, Any]],
    policy_records: list[dict[str, Any]],
    runtime_span_records: list[dict[str, Any]] | None = None,
    expected_session_id: str | None = None,
) -> dict[str, Any]:
    """Validate the policy -> bridge -> cgroup/eBPF exact-ID join."""
    expected: dict[str, dict[str, Any]] = {}
    for item in policy_records:
        request = item.get("request")
        if not isinstance(request, dict):
            raise ValueError("policy record is missing request metadata")
        if expected_session_id is not None and request.get("session_id") != expected_session_id:
            raise ValueError(
                f"policy record is routed to the wrong session: "
                f"expected={expected_session_id!r} got={request.get('session_id')!r}"
            )
        execution_id = str(request.get("execution_id") or "")
        if not _SAFE_EXECUTION_ID.fullmatch(execution_id):
            raise ValueError("policy record has an invalid execution identity")
        if item.get("admission_error"):
            error = item["admission_error"]
            raise ValueError(f"policy admission failed for {execution_id}: {error.get('type')}: {error.get('message')}")
        if item.get("completion") is None:
            raise ValueError(f"policy execution is incomplete: {execution_id}")
        if (item.get("admission") or {}).get("decision") != "ADMIT":
            raise ValueError(f"policy execution was not admitted: {execution_id}")
        if (item.get("completion") or {}).get("status") != "COMPLETED":
            raise ValueError(f"policy execution did not complete: {execution_id}")
        if execution_id in expected:
            raise ValueError(f"duplicate policy execution identity: {execution_id}")
        expected[execution_id] = request
    runtime_by_id: dict[str, list[dict[str, Any]]] = {}
    preflight_rejected: list[str] = []
    if runtime_span_records is not None:
        for span in runtime_span_records:
            if (expected_session_id is not None
                    and span.get("runtime_id") != expected_session_id):
                raise ValueError(
                    f"Runtime trace is routed to the wrong VM pair: "
                    f"expected={expected_session_id!r} got={span.get('runtime_id')!r}"
                )
            execution = span.get("execution")
            execution_id = str(
                execution.get("execution_id") if isinstance(execution, dict) else ""
            )
            runtime_by_id.setdefault(execution_id, []).append(span)
        # OpenClaw assigns an ID before its exec preflight. A rejected call
        # never reaches SSH admission or the Tool VM, so it has no eBPF span.
        # Keep the native records and report these attempts separately.
        for execution_id, spans in list(runtime_by_id.items()):
            if execution_id in expected:
                continue
            if all(_is_preflight_rejection(span) for span in spans):
                preflight_rejected.append(execution_id)
                del runtime_by_id[execution_id]
        trace_expected = {
            execution_id for execution_id, request in expected.items()
            if request.get("runtime_trace_expected", True) is not False
        }
        if set(runtime_by_id) != trace_expected:
            missing = sorted(trace_expected - set(runtime_by_id))
            extra = sorted(set(runtime_by_id) - trace_expected)
            raise ValueError(
                f"native Runtime trace identity mismatch; missing={missing}, extra={extra}"
            )
        if any(len(items) != 1 for items in runtime_by_id.values()):
            raise ValueError("duplicate Runtime ClawTune execution identities")

    runtime_records = [
        item for item in bridge_records
        if item.get("execution_source") == "runtime-envelope"
    ]
    by_id: dict[str, list[dict[str, Any]]] = {}
    for item in runtime_records:
        execution_id = str(item.get("execution_id") or "")
        by_id.setdefault(execution_id, []).append(item)
    if set(by_id) != set(expected):
        missing = sorted(set(expected) - set(by_id))
        extra = sorted(set(by_id) - set(expected))
        raise ValueError(f"native Tool bridge identity mismatch; missing={missing}, extra={extra}")

    maintenance_fallbacks: list[str] = []
    telemetry_loss_total = 0
    for execution_id, request in expected.items():
        records = by_id[execution_id]
        if len(records) != 1:
            raise ValueError(f"{execution_id}: duplicate Tool bridge executions")
        bridge = records[0]
        if (expected_session_id is not None
                and bridge.get("task_id") != expected_session_id):
            raise ValueError(
                f"{execution_id}: Tool bridge is routed to the wrong session: "
                f"expected={expected_session_id!r} got={bridge.get('task_id')!r}"
            )
        if bridge.get("command_sha256") != request.get("command_sha256"):
            raise ValueError(f"{execution_id}: policy and bridge command digests differ")
        effective_digest = request.get("effective_command_sha256")
        if (effective_digest is not None
                and bridge.get("effective_command_sha256") != effective_digest):
            raise ValueError(
                f"{execution_id}: policy and bridge effective command digests differ"
            )
        if (runtime_span_records is not None
                and request.get("runtime_trace_expected", True) is not False):
            span_execution = runtime_by_id[execution_id][0]["execution"]
            span_digest = span_execution.get("command_digest")
            if span_digest is not None and span_digest != request.get("command_sha256"):
                raise ValueError(f"{execution_id}: policy and Runtime command digests differ")
        if bridge.get("telemetry_state") != "complete":
            raise ValueError(f"{execution_id}: Tool telemetry is not complete")
        backend_maintenance = request.get("execution_scope") == "backend-maintenance"
        if backend_maintenance:
            if _validate_backend_maintenance_cgroup(
                cgroup_artifacts.get(execution_id, {}), execution_id,
            ):
                maintenance_fallbacks.append(execution_id)
        else:
            _validate_cgroup(cgroup_artifacts.get(execution_id, {}), execution_id)
        clause = clause_artifacts.get(execution_id) or bridge.get('telemetry_evidence') or {}
        # Structured OpenClaw file operations execute a bridge helper rather
        # than an Agent shell command. They use a fixed reservation and never
        # train either KB, so an empty command tree is expected for some fast
        # calls. Preserve all identity/loss/cleanup checks without requiring a
        # model-eligible clause tree. Shell exec calls remain fail-closed.
        filesystem_non_kb = (
            request.get("operation") == "filesystem"
            and request.get("runtime_trace_expected") is False
        )
        if filesystem_non_kb or backend_maintenance:
            _validate_non_kb_clause(clause, execution_id)
        else:
            _validate_clause(clause, execution_id)
            # Shell observations can be partial even when the exact-ID join succeeds.
            loss = clause.get("telemetry_loss_total")
            count = loss.get("total") if isinstance(loss, dict) else None
            if type(count) is not int or count < 0:
                raise ValueError(f"{execution_id}: invalid clause telemetry loss count")
            telemetry_loss_total += count

    return {
        "valid": True,
        "expected_execution_ids": sorted(expected),
        "policy_execution_count": len(expected),
        "preflight_rejected_execution_ids": sorted(preflight_rejected),
        "preflight_rejected_execution_count": len(preflight_rejected),
        "runtime_envelope_execution_count": len(runtime_records),
        "runtime_trace_execution_count": (
            len(runtime_by_id) if runtime_span_records is not None else None
        ),
        "runtime_trace_recovered_execution_count": (
            sum(
                (span.get("execution") or {}).get("execution_id_source")
                == "effective_command_envelope_recovery"
                for spans in runtime_by_id.values() for span in spans
            ) if runtime_span_records is not None else None
        ),
        "runtime_trace_expected_execution_count": (
            sum(request.get("runtime_trace_expected", True) is not False
                for request in expected.values())
            if runtime_span_records is not None else None
        ),
        "runtime_trace_exempt_execution_count": (
            sum(request.get("runtime_trace_expected", True) is False
                for request in expected.values())
            if runtime_span_records is not None else None
        ),
        "exact_id_join_rate": 1.0,
        "duplicate_tool_execution_count": 0,
        "telemetry_loss_total": telemetry_loss_total,
        "non_kb_filesystem_execution_ids": sorted(
            execution_id for execution_id, request in expected.items()
            if request.get("operation") == "filesystem"
            and request.get("runtime_trace_expected") is False
        ),
        "backend_maintenance_cgroup_fallback_execution_ids": sorted(
            maintenance_fallbacks
        ),
        "backend_maintenance_cgroup_fallback_execution_count": len(
            maintenance_fallbacks
        ),
        "wrong_session_routing": 0,
    }


@operation('finalize.tool_collection')
def collect_and_validate_native_tool_artifacts(
    *, runtime_executor: Any, ssh: NativeSSHConfig, session_id: str,
    output_dir: Path, policy_records: list[dict[str, Any]],
    runtime_trace_paths: list[str] | None = None,
    runtime_span_records: list[dict[str, Any]] | None = None,
) -> NativeToolArtifactCollection:
    """Collect Tool artifacts over direct SSH and fail closed on any gap."""
    if runtime_trace_paths is not None and runtime_span_records is not None:
        raise ValueError("supply Runtime trace paths or parsed spans, not both")
    identity_file = f"/state/openclaw/{session_id}/ssh/id_ed25519"
    known_hosts_file = f"/state/openclaw/{session_id}/ssh/known_hosts"
    ssh_executable = openclaw_real_ssh_path(session_id)
    command = _direct_ssh_command(
        ssh, identity_file, known_hosts_file, _collection_command(),
        ssh_executable=ssh_executable,
    )
    result: CommandResult | None = None
    collection_attempt = 0
    max_collection_attempts = 8
    for collection_attempt in range(1, max_collection_attempts + 1):
        try:
            with span('finalize.initial_export', attempt=collection_attempt) as timing:
                candidate: CommandResult = runtime_executor.execute(command, 60)
                timing.update(exit_code=candidate.exit_code, stdout_chars=len(candidate.stdout))
            if (candidate.exit_code == 0 and _ARTIFACT_END not in candidate.stdout
                    and len(candidate.stdout) >= _ARTIFACT_CHUNK_BYTES):
                candidate = _collect_large_artifact_stream(
                    runtime_executor, ssh, identity_file, known_hosts_file,
                    ssh_executable=ssh_executable,
                )
        except Exception as exc:
            if collection_attempt == max_collection_attempts:
                raise RuntimeError(
                    "Tool artifact collection transport failed after "
                    f"{max_collection_attempts} attempts"
                ) from exc
            with span('finalize.retry_sleep', attempt=collection_attempt):
                time.sleep(min(0.1 * (2 ** (collection_attempt - 1)), 1.0))
            continue
        if candidate.exit_code != 0:
            # OpenSSH can return a status instead of raising on an initial
            # handshake timeout. Retry only this read-only final export. A
            # banner timeout already costs 15s per attempt, so limit it to 3.
            if (collection_attempt < 3 and candidate.exit_code == 255
                    and not candidate.stdout
                    and 'Connection timed out during banner exchange' in candidate.stderr.splitlines()):
                with span('finalize.retry_sleep', attempt=collection_attempt,
                          reason='ssh_banner_timeout'):
                    time.sleep(0.1 * 2 ** (collection_attempt - 1))
                continue
            raise RuntimeError(
                f"Tool artifact collection failed with exit {candidate.exit_code}: "
                f"{candidate.stderr[-2000:]}"
            )
        if "__CLAWBOX_ARTIFACT_END__" not in candidate.stdout:
            diagnostics = output_dir / "tool-artifacts" / session_id
            diagnostics.mkdir(parents=True, exist_ok=True)
            (diagnostics / "collection-incomplete.stdout").write_text(candidate.stdout)
            (diagnostics / "collection-incomplete.stderr").write_text(candidate.stderr)
            if collection_attempt == max_collection_attempts:
                raise RuntimeError(
                    "Tool artifact collection produced no complete framed stream "
                    f"after {max_collection_attempts} attempts"
                )
            with span('finalize.retry_sleep', attempt=collection_attempt):
                time.sleep(min(0.1 * (2 ** (collection_attempt - 1)), 1.0))
            continue
        result = candidate
        break
    if result is None:  # Defensive: the final retry branch above always raises.
        raise RuntimeError("Tool artifact collection produced no result")
    raw_files = _decode_framed_artifacts(result.stdout)
    root = output_dir / "tool-artifacts" / session_id
    root.mkdir(parents=True, exist_ok=True)
    with span('finalize.write_files', files=len(raw_files), bytes=sum(map(len, raw_files.values()))):
        def write_file(item: tuple[str, bytes]) -> None:
            name, raw = item
            target = root / name
            # This run/session directory is private and is not published as a
            # collected result until every file has been parsed and validated.
            # Parallel direct writes retain the established file layout while
            # avoiding a serial metadata tail for hundreds of small files.
            target.write_bytes(raw)
        with ThreadPoolExecutor(
            max_workers=min(16, max(1, len(raw_files))),
            thread_name_prefix="artifact-write",
        ) as writes:
            list(writes.map(write_file, raw_files.items()))
    bridge_raw = raw_files.pop("tool-bridge.jsonl", None)
    if bridge_raw is None:
        raise ValueError("Tool artifact collection is missing tool-bridge.jsonl")
    with span('finalize.parse_tool'):
        bridge_records = _jsonl(bridge_raw, "tool-bridge.jsonl")
        cgroup_artifacts: dict[str, dict[str, Any]] = {}
        clause_artifacts: dict[str, dict[str, Any]] = {}
        pmu_artifacts: dict[str, dict[str, Any]] = {}
        pmu_artifact_errors: list[str] = []
        for name, raw in raw_files.items():
            if name.startswith("cgroup-resource-") and name.endswith(".json"):
                payload = _json_object(raw, name)
                execution_id = str(payload.get("execution_id") or "")
                if execution_id in cgroup_artifacts:
                    raise ValueError(f"duplicate cgroup artifact identity: {execution_id}")
                cgroup_artifacts[execution_id] = payload
            elif name.startswith("clause-telemetry-") and name.endswith(".json"):
                payload = _json_object(raw, name)
                calls = payload.get("calls") or []
                first_call = calls[0] if isinstance(calls, list) and calls else {}
                execution_id = str(
                    first_call.get("tool_call_id") if isinstance(first_call, dict) else ""
                )
                if execution_id in clause_artifacts:
                    raise ValueError(f"duplicate clause artifact identity: {execution_id}")
                clause_artifacts[execution_id] = payload
            elif name.startswith("pmu-profile-") and name.endswith(".json"):
                try:
                    payload = _json_object(raw, name)
                    execution_id = str(payload.get("execution_id") or "")
                    PmuProfile.model_validate(payload)
                except (TypeError, ValueError):
                    pmu_artifact_errors.append(name)
                    continue
                if execution_id in pmu_artifacts:
                    raise ValueError(f"duplicate PMU artifact identity: {execution_id}")
                pmu_artifacts[execution_id] = payload

    if runtime_trace_paths is not None:
        runtime_span_records = _runtime_spans(
            runtime_trace_paths, collection_runtime_id=session_id,
        )
    # The bridge embeds PMU in new cgroup artifacts; accept the standalone
    # artifact as an exact-ID compatibility path for partially rolled images.
    for execution_id, pmu in pmu_artifacts.items():
        cgroup = cgroup_artifacts.get(execution_id)
        if cgroup is not None and not isinstance(cgroup.get("pmu"), dict):
            cgroup["pmu"] = pmu
    try:
        validation = validate_native_tool_join(
            bridge_records=bridge_records, cgroup_artifacts=cgroup_artifacts,
            clause_artifacts=clause_artifacts, policy_records=policy_records,
            runtime_span_records=runtime_span_records,
            expected_session_id=session_id,
        )
    except Exception as exc:
        (root / "validation.json").write_text(json.dumps({
            "valid": False,
            "artifact_collection_attempts": collection_attempt,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        raise
    validation["artifact_collection_attempts"] = collection_attempt
    validation["pmu"] = {
        "valid_artifacts": len(pmu_artifacts),
        "invalid_artifacts": pmu_artifact_errors,
    }
    validation_path = root / "validation.json"
    validation_path.write_text(
        json.dumps(validation, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return NativeToolArtifactCollection(
        root=root, bridge_records=tuple(bridge_records),
        cgroup_artifacts=cgroup_artifacts, clause_artifacts=clause_artifacts,
        validation=validation,
        pmu_artifacts=pmu_artifacts,
    )
