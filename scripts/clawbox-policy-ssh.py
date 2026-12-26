#!/usr/bin/env python3
"""OpenSSH shim that synchronously gates ClawTune-enveloped tool calls.

The shim inherits stdin/stdout/stderr unchanged and launches the real OpenSSH
client exactly once after admission.  HTTP carries control metadata only.
"""
from __future__ import annotations

import time

_IMPORT_STARTED = time.monotonic()

import base64
import hashlib
import ipaddress
import json
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import threading
import http.client
from urllib.parse import urlsplit
import uuid


PREFIX = "__CBX_EXEC_1__"
CANCEL_PREFIX = "__CLAWBOX_CANCEL__ "
DEFERRED_TIMEOUT_PREFIX = "CLAWBOX_DEFERRED_TOOL_TIMEOUT_SECONDS="
_HOST_KEY_ALIAS = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_CONTROL_CONNECTION = None
_CONTROL_ORIGIN = None
_LAST_POST_TIMING = None


def _audit(stage: str, **fields: object) -> None:
    """Append a bounded, credential-free lifecycle record for this SSH call."""
    target = os.environ.get("CLAWBOX_POLICY_AUDIT_FILE")
    if not target:
        return
    record = {
        "stage": stage, "pid": os.getpid(), "unix_s": time.time(), **fields,
    }
    try:
        encoded = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(descriptor, encoded)
        finally:
            os.close(descriptor)
    except OSError:
        # Audit evidence must never change policy or command semantics.
        pass


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _bridge_header(metadata: dict[str, object], profile_command: str) -> str:
    bridge_metadata = {
        **metadata,
        "profile_command_b64": base64.urlsafe_b64encode(
            profile_command.encode()
        ).decode().rstrip("="),
    }
    return base64.urlsafe_b64encode(json.dumps(
        bridge_metadata, sort_keys=True, separators=(",", ":"),
    ).encode()).decode().rstrip("=")


def _split_deferred_timeout(profile_command: str) -> tuple[str, float | None]:
    """Remove the gateway marker from the command used for prediction."""
    if not profile_command.startswith(DEFERRED_TIMEOUT_PREFIX):
        return profile_command, None
    first, separator, remainder = profile_command.partition("\n")
    if not separator:
        raise ValueError("deferred Tool timeout marker has no command")
    raw = first.removeprefix(DEFERRED_TIMEOUT_PREFIX)
    try:
        requested = float(raw)
    except ValueError as exc:
        raise ValueError("deferred Tool timeout is not numeric") from exc
    if not requested > 0:
        raise ValueError("deferred Tool timeout must be positive")
    return remainder, requested


def _collector_visible_launcher(command: str, execution_id: str) -> str:
    """Express OpenClaw's literal env/sh launcher as shell builtins.

    The collector parses the executed script. An external env/sh clause owns
    the entire payload tree and hides its individual commands from learning.
    Only the standard, literal launcher is eligible; arbitrary shell programs
    and environment options retain their original execution semantics.
    """
    quote = None
    escaped = False
    for char in command:
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = None
            elif quote == '"' and char in '$`':
                return command
        elif char in "'\"":
            quote = char
        elif char in '$`;&|<>*?[]{}()~\n':
            return command
    try:
        words = shlex.split(command)
    except ValueError:
        return command
    if len(words) < 5 or words[0] != 'env' or words[-3:-1] != ['/bin/sh', '-c']:
        return command
    assignments = words[1:-3]
    allowed = {'PATH', 'HOME', 'GIT_CONFIG_GLOBAL', 'CLAWTUNE_EXECUTION_ID', 'OPENCLAW_SHELL'}
    if (not assignments or any('=' not in word or word.partition('=')[0] not in allowed
                               for word in assignments)
            or f'CLAWTUNE_EXECUTION_ID={execution_id}' not in assignments):
        return command
    # OpenClaw forwards the Runtime VM's PATH. Restore the task interpreter
    # for SWE replay without rewriting the recorded command or prediction key.
    if os.environ.get('CLAWBOX_REPLAY_TESTBED') == '1':
        # Python 3.6 in older tasks cannot decode non-ASCII -c payloads
        # under the VM's default C locale. Leave numeric and time formats alone.
        assignments.append('LC_CTYPE=C.UTF-8')
        system_path = os.environ.get('CLAWBOX_REPLAY_SYSTEM_PATH')
        for index, word in enumerate(assignments):
            if word.startswith('PATH='):
                assignments[index] = 'PATH=' + (system_path or '/opt/conda/envs/testbed/bin:' + word[5:])
        if system_path and not any(word.startswith('PATH=') for word in assignments):
            assignments.append('PATH=' + system_path)
    return 'export ' + ' '.join(shlex.quote(word) for word in assignments) + '\n' + words[-1]


def _envelope(argv: list[str]) -> tuple[dict[str, object], str, str] | None:
    for index, argument in enumerate(argv):
        marker = argument.find(PREFIX)
        if marker < 0:
            continue
        rest = argument[marker + len(PREFIX):]
        header, separator, payload = rest.partition("\n")
        if not separator:
            continue
        if header.startswith("b64:"):
            try:
                metadata = json.loads(_b64url_decode(header[4:]))
            except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
                continue
        else:
            try:
                metadata = json.loads(header)
            except json.JSONDecodeError:
                metadata = {"v": 1, "execution_id": header.strip()}
        if metadata.get("v") != 1 or not metadata.get("execution_id"):
            continue
        command = argument[:marker] + payload
        # OpenClaw wraps the logical command in a session-specific env/shell
        # launcher after ClawTune creates the envelope. Carry the original
        # payload separately for the call key, and expose payload clauses by
        # expressing the recognized launcher with builtins below.
        encoded_profile = metadata.get("profile_command_b64")
        if isinstance(encoded_profile, str) and encoded_profile:
            try:
                profile_command = _b64url_decode(encoded_profile).decode()
            except (UnicodeDecodeError, ValueError):
                continue
        else:
            profile_command = payload
        profile_command, deferred_timeout = _split_deferred_timeout(profile_command)
        if deferred_timeout is not None:
            metadata["deferred_tool_timeout_seconds"] = deferred_timeout
        encoded = _bridge_header(metadata, profile_command)
        command = _collector_visible_launcher(command, metadata['execution_id'])
        argv[index] = PREFIX + "b64:" + encoded + "\n" + command
        # OpenClaw's exec result is a combined stream. Merge at the remote
        # shell, before SSH's independent stdout/stderr channels can reorder
        # sequential writes. Filesystem and maintenance calls retain separate
        # channels; the logical command used for clause profiling is unchanged.
        if metadata.get("tool_name", "exec") == "exec":
            command = "{\n" + command + "\n} 2>&1"
            argv[index] = "{\n" + argv[index] + "\n} 2>&1"
        return metadata, command, profile_command
    return None


def _openclaw_unenveloped(argv: list[str]) -> tuple[dict[str, object], str, str] | None:
    """Adopt OpenClaw SSH-backend calls which cannot carry an exec envelope.

    ClawTune can put an execution envelope in the ``exec`` tool's command.
    OpenClaw's SSH filesystem bridge and backend preparation calls are emitted
    below the tool-hook boundary, so there is no command parameter for the
    plugin to wrap.  Recognize only the captured OpenClaw SSH session shape,
    mint an ID for the real SSH execution, and add the same bridge envelope
    before admission.  Arbitrary unenveloped SSH remains fail-closed.
    """
    if len(argv) < 4 or "-F" not in argv:
        return None
    alias = os.environ.get("CLAWBOX_OPENCLAW_SSH_ALIAS", "openclaw-sandbox")
    if argv[-2] != alias or argv[-2].startswith("-"):
        return None
    command = argv[-1]
    is_filesystem = "openclaw-sandbox-fs" in command
    metadata = {
        "v": 1,
        "execution_id": str(uuid.uuid4()),
        "tool_name": "filesystem" if is_filesystem else "ssh_backend_maintenance",
        "execution_scope": "agent-tool" if is_filesystem else "backend-maintenance",
        "runtime_trace_expected": False,
    }
    argv[-1] = PREFIX + "b64:" + _bridge_header(metadata, command) + "\n" + command
    return metadata, command, command


def _prediction(command_sha256: str) -> dict[str, object] | None:
    source = os.environ.get("CLAWBOX_RUNTIME_PREDICTION_FILE", "")
    if not source:
        return None
    try:
        with open(source, encoding="utf-8") as stream:
            value = json.load(stream)
        prediction = value.get(command_sha256)
        return prediction if isinstance(prediction, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _tool_timeout_seconds(metadata: dict[str, object]) -> float:
    """Return the execution deadline which begins only after admission."""
    configured = float(os.environ.get("CLAWBOX_TOOL_TIMEOUT_SECONDS", "300"))
    if not configured > 0:
        raise ValueError("CLAWBOX_TOOL_TIMEOUT_SECONDS must be positive")
    requested = metadata.get("deferred_tool_timeout_seconds")
    if requested is None:
        return configured
    if isinstance(requested, bool) or not isinstance(requested, (int, float)):
        raise ValueError("deferred Tool timeout is not numeric")
    if not requested > 0:
        raise ValueError("deferred Tool timeout must be positive")
    return min(configured, float(requested))


def _close_control_connection() -> None:
    global _CONTROL_CONNECTION, _CONTROL_ORIGIN
    if _CONTROL_CONNECTION is not None:
        _CONTROL_CONNECTION.close()
    _CONTROL_CONNECTION = _CONTROL_ORIGIN = None


def _post(path: str, body: dict[str, object], *, attempts: int) -> dict[str, object]:
    global _CONTROL_CONNECTION, _CONTROL_ORIGIN, _LAST_POST_TIMING
    _LAST_POST_TIMING = dict(path=path, started_unix_s=time.time(), attempts=[])
    base = os.environ["CLAWBOX_POLICY_CONTROL_URL"].rstrip("/")
    endpoint = urlsplit(base)
    if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname
            or endpoint.username is not None or endpoint.password is not None
            or endpoint.query or endpoint.fragment):
        raise ValueError("CLAWBOX_POLICY_CONTROL_URL must be an HTTP(S) endpoint without credentials, query or fragment")
    token = (
        os.environ.get("CLAWBOX_POLICY_CONTROL_AUTH")
        or os.environ["CLAWBOX_POLICY_CONTROL_TOKEN"]
    )
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    last_error: Exception | None = None
    timeout = float(os.environ.get("CLAWBOX_POLICY_TIMEOUT_SECONDS", "3600"))
    if path == "/v1/tool/admit":
        # Admission includes policy queueing, which can outlast the ordinary
        # callback timeout. The driver derives this limit from the arm deadline.
        timeout = float(os.environ.get("CLAWBOX_POLICY_ADMISSION_TIMEOUT_SECONDS", timeout))
    for attempt in range(attempts):
        timing = dict(started_unix_s=time.time())
        _LAST_POST_TIMING['attempts'].append(timing)
        started, cpu_started = time.monotonic(), time.thread_time()
        try:
            if (_CONTROL_CONNECTION is not None and _CONTROL_CONNECTION.sock is not None
                    and select.select([_CONTROL_CONNECTION.sock], [], [], 0)[0]):
                # A Tool may outlive the server's keepalive timeout. With the
                # prior response drained, readability means EOF or unsolicited
                # data: reconnect now instead of paying a failed-request retry.
                _close_control_connection()
            if _CONTROL_CONNECTION is None or _CONTROL_ORIGIN != base:
                _close_control_connection()
                connection_type = (http.client.HTTPSConnection if endpoint.scheme == "https"
                                   else http.client.HTTPConnection)
                _CONTROL_CONNECTION = connection_type(endpoint.hostname, endpoint.port, timeout=timeout)
                _CONTROL_ORIGIN = base
            connection = _CONTROL_CONNECTION
            # Admission can queue much longer than completion. A reused socket
            # must receive the timeout for this request, not its predecessor.
            connection.timeout = timeout
            if connection.sock is not None:
                connection.sock.settimeout(timeout)
            timing['reused_connection'] = connection.sock is not None
            connect_started = time.monotonic()
            if connection.sock is None:
                connection.connect()
            timing['connect_seconds'] = time.monotonic() - connect_started
            timing['connected_unix_s'] = time.time()
            timing['local_address'] = connection.sock.getsockname()
            send_started = time.monotonic()
            connection.request("POST", endpoint.path + path, body=encoded,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            timing['send_seconds'] = time.monotonic() - send_started
            timing['request_sent_unix_s'] = time.time()
            headers_started = time.monotonic()
            response = connection.getresponse()
            timing['headers_seconds'] = time.monotonic() - headers_started
            timing['headers_received_unix_s'] = time.time()
            read_started = time.monotonic()
            payload = response.read()  # Drain before reusing HTTP/1.1.
            timing['body_seconds'] = time.monotonic() - read_started
            if not 200 <= response.status < 300:
                status = response.status
                _close_control_connection()
                # Rejections are authoritative, including 5xx. Only transport
                # failures retry, with the same execution ID as before.
                raise RuntimeError(f"policy control HTTP {status}")
            return json.loads(payload)
        except (OSError, http.client.HTTPException) as exc:
            timing['error_type'] = type(exc).__name__
            _close_control_connection()
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.1 * (2 ** attempt))
        finally:
            timing['ended_unix_s'] = time.time()
            timing['seconds'] = time.monotonic() - started
            timing['thread_cpu_seconds'] = time.thread_time() - cpu_started
    raise RuntimeError(f"policy control unavailable: {last_error}")


def _admission_route(admission: dict[str, object]) -> dict[str, object]:
    """Validate the endpoint returned for this one admitted invocation."""
    expected_sandbox_id = os.environ.get("CLAWBOX_TOOL_SANDBOX_ID", "").strip()
    sandbox_id = str(admission.get("sandbox_id") or "").strip()
    if not expected_sandbox_id or sandbox_id != expected_sandbox_id:
        raise RuntimeError(
            f"policy route belongs to {sandbox_id!r}, expected Tool {expected_sandbox_id!r}"
        )
    epoch = admission.get("epoch")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        raise RuntimeError("policy route has no positive endpoint epoch")
    container_port = admission.get("container_port")
    if (isinstance(container_port, bool) or not isinstance(container_port, int)
            or container_port != 2222):
        raise RuntimeError("policy route is not for the Tool SSH port 2222")
    host = str(admission.get("host") or "").strip()
    try:
        ipaddress.ip_address(host)
    except ValueError as exc:
        raise RuntimeError(f"policy route host is not an IP address: {host!r}") from exc
    port = admission.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise RuntimeError("policy route has an invalid TCP port")
    alias = os.environ.get("CLAWBOX_SSH_HOST_KEY_ALIAS", "").strip()
    if not _HOST_KEY_ALIAS.fullmatch(alias):
        raise RuntimeError("stable Tool SSH host-key alias is not configured")
    return {
        "sandbox_id": sandbox_id, "epoch": epoch, "host": host,
        "port": port, "host_key_alias": alias,
    }


def _wait_for_exit(child: subprocess.Popen, timeout: float) -> int:
    """Wake on Linux process exit, without Popen's up-to-50ms timed polling."""
    if not hasattr(os, "pidfd_open"):
        return child.wait(timeout=timeout)
    try:
        descriptor = os.pidfd_open(child.pid)
    except ProcessLookupError:
        # A cancellation handler may already have reaped this child.
        return child.wait()
    try:
        if not select.select([descriptor], [], [], timeout)[0]:
            raise subprocess.TimeoutExpired(child.args, timeout)
        return child.wait()
    finally:
        os.close(descriptor)


def _wait_for_ssh(argv: list[str], execution_id: str,
                  timeout_seconds: float | None = None, *, capture: dict | None = None) -> int:
    """Forward OpenClaw cancellation, but reap SSH before reporting completion."""
    child = None
    cancellation_requested = False
    cancelling = False

    def cancel(_signum, _frame):
        nonlocal cancellation_requested, cancelling
        cancellation_requested = True
        if child is None or cancelling:
            return
        cancelling = True
        try:
            # Keep the original connection alive until the bridge has stopped
            # the process group and saved its cgroup and clause artifacts.
            cancel_argv = [*argv[:-1], CANCEL_PREFIX + execution_id]
            for _ in range(3):
                try:
                    result = subprocess.run(cancel_argv, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, timeout=10,
                                            start_new_session=True)
                except (subprocess.TimeoutExpired, OSError) as exc:
                    _audit("cancel_transport_failed", execution_id=execution_id,
                           error_type=type(exc).__name__)
                    if child.poll() is not None:
                        break
                    continue
                if result.returncode == 0 or child.poll() is not None:
                    break
                time.sleep(0.2)
        finally:
            cancelling = False

    handlers = {}
    pump = None
    stop_input = threading.Event()
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGINT", "SIGHUP"):
            sig = getattr(signal, name, None)
            if sig is not None:
                handlers[sig] = signal.signal(sig, cancel)
    try:
        # A process-group kill from OpenClaw must not bypass our completion
        # callback by killing the original OpenSSH child at the same time.
        child = subprocess.Popen(argv, start_new_session=True,
                                 **({'stdin': subprocess.PIPE} if capture is not None else {}))
        if capture is not None:
            def copy_input():
                data = bytearray()
                eof = False
                error = None
                try:
                    incoming = sys.stdin.fileno()
                    outgoing = child.stdin.fileno()
                    os.set_blocking(outgoing, False)
                    pending = b''
                    while not stop_input.is_set():
                        if pending:
                            if select.select([], [outgoing], [], .05)[1]:
                                count = os.write(outgoing, pending)
                                data.extend(pending[:count])
                                pending = pending[count:]
                        elif select.select([incoming], [], [], .05)[0]:
                            pending = os.read(incoming, 65536)
                            if not pending:
                                eof = True
                                break
                except BrokenPipeError:
                    pass  # SSH finished before consuming the entire producer stream.
                except Exception as exc:
                    error = f'{type(exc).__name__}: {exc}'
                finally:
                    child.stdin.close()
                    capture.update(stdin_b64=base64.b64encode(data).decode(),
                                   stdin_eof=eof, stdin_bytes=len(data),
                                   stdin_sha256=hashlib.sha256(data).hexdigest(), capture_error=error)
            pump = threading.Thread(target=copy_input, name='placement-stdin', daemon=True)
            pump.start()
        if cancellation_requested:
            cancel(None, None)
        if timeout_seconds is None:
            return child.wait()
        try:
            return _wait_for_exit(child, timeout_seconds)
        except TypeError:
            # Lightweight test doubles may expose only wait(); production
            # subprocess.Popen always supports the timeout keyword.
            return child.wait()
        except subprocess.TimeoutExpired:
            cancel(None, None)
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            return 124
    finally:
        if pump is not None:
            stop_input.set()
            pump.join(timeout=5)
            if pump.is_alive():
                raise RuntimeError('placement input capture did not finish after SSH reap')
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def _ssh_args_for_route(argv: list[str], route: dict[str, object]) -> list[str]:
    """Override only destination routing for the current OpenSSH invocation.

    OpenClaw supplies a generated SSH config and the final two arguments are
    its stable host alias plus the remote command.  The config remains the
    source of identity and strict-host-key settings; these options only make
    the admitted CubeSandbox route current for this invocation.
    """
    if len(argv) < 2:
        raise RuntimeError("SSH invocation has no destination and remote command")
    target_index = len(argv) - 2
    if argv[target_index].startswith("-"):
        raise RuntimeError("SSH invocation has no stable destination argument")
    # OpenSSH uses the first value obtained for most options.  In particular,
    # an earlier ``-p <old-port>`` wins over a later ``-o Port=<new-port>``.
    # Strip only per-invocation routing options before adding the admitted
    # route; keep the destination alias so its config still supplies user,
    # identity file, and strict host-key policy.
    prefix: list[str] = []
    index = 0
    managed_options = {
        "hostname", "port", "hostkeyalias",
        "controlmaster", "controlpersist", "controlpath",
    }
    original_prefix = argv[:target_index]
    while index < len(original_prefix):
        argument = original_prefix[index]
        if argument == "-p":
            if index + 1 >= len(original_prefix):
                raise RuntimeError("SSH -p option has no port")
            index += 2
            continue
        if argument.startswith("-p") and len(argument) > 2:
            index += 1
            continue
        if argument == "-o":
            if index + 1 >= len(original_prefix):
                raise RuntimeError("SSH -o option has no value")
            option = original_prefix[index + 1]
            if option.split("=", 1)[0].lower() in managed_options:
                index += 2
                continue
            prefix.extend((argument, option))
            index += 2
            continue
        if argument.startswith("-o") and len(argument) > 2:
            option = argument[2:]
            if option.split("=", 1)[0].lower() in managed_options:
                index += 1
                continue
        prefix.append(argument)
        index += 1
    try:
        control_persist = int(os.environ.get("CLAWBOX_SSH_CONTROL_PERSIST_SECONDS", "0"))
    except ValueError as exc:
        raise RuntimeError("SSH control persistence must be an integer") from exc
    if not 0 <= control_persist <= 300:
        raise RuntimeError("SSH control persistence must be between 0 and 300 seconds")
    control_options = ["-o", "ControlMaster=no", "-o", "ControlPersist=no",
                       "-o", "ControlPath=none"]
    if control_persist:
        control_dir = os.environ.get("CLAWBOX_SSH_CONTROL_DIR", "")
        if not control_dir.startswith("/") or "\x00" in control_dir:
            raise RuntimeError("absolute SSH control directory is not configured")
        route_identity = ":".join(str(route[name]) for name in (
            "sandbox_id", "epoch", "host", "port", "host_key_alias",
        ))
        control_path = (
            control_dir.rstrip("/") + "/tool-"
            + hashlib.sha256(route_identity.encode()).hexdigest()[:24]
        )
        control_options = [
            "-o", "ControlMaster=auto",
            "-o", f"ControlPersist={control_persist}",
            "-o", f"ControlPath={control_path}",
        ]
    overrides = [
        "-o", f"HostName={route['host']}",
        "-o", f"Port={route['port']}",
        "-o", f"HostKeyAlias={route['host_key_alias']}",
        *control_options,
    ]
    return [*prefix, *overrides, *argv[target_index:]]


def _main() -> int:
    real_ssh = os.environ.get("CLAWBOX_REAL_SSH", "/usr/bin/ssh")
    ssh_argv = list(sys.argv[1:])
    parsed = _envelope(ssh_argv)
    policy_url = os.environ.get("CLAWBOX_POLICY_CONTROL_URL")
    policy_token = (
        os.environ.get("CLAWBOX_POLICY_CONTROL_AUTH")
        or os.environ.get("CLAWBOX_POLICY_CONTROL_TOKEN")
    )
    session_id = os.environ.get("CLAWBOX_POLICY_SESSION_ID")
    _audit("invoked", argument_count=len(ssh_argv), envelope=parsed is not None,
           bootstrap_seconds=time.monotonic() - _IMPORT_STARTED)
    if parsed is None:
        if os.environ.get("CLAWBOX_POLICY_REQUIRE_ENVELOPE") == "1":
            parsed = _openclaw_unenveloped(ssh_argv)
            if parsed is None:
                _audit("rejected_unenveloped")
                print("ClawBox policy rejected SSH command without an execution envelope", file=sys.stderr)
                return 125
        else:
            return subprocess.call([real_ssh, *ssh_argv])
    if not policy_url or not policy_token or not session_id:
        _audit("rejected_unconfigured")
        print("ClawBox policy control is not configured", file=sys.stderr)
        return 125

    metadata, command, profile_command = parsed
    try:
        tool_timeout_seconds = _tool_timeout_seconds(metadata)
    except ValueError as exc:
        _audit("rejected_timeout", error=str(exc))
        print(f"ClawBox Tool timeout is invalid: {exc}", file=sys.stderr)
        return 125
    execution_id = str(metadata["execution_id"])
    command_sha256 = hashlib.sha256(profile_command.encode()).hexdigest()
    effective_command_sha256 = hashlib.sha256(command.encode()).hexdigest()
    request = {
        "session_id": session_id,
        "execution_id": execution_id,
        "operation": str(metadata.get("tool_name") or "exec"),
        "execution_scope": str(metadata.get("execution_scope") or "agent-tool"),
        "runtime_trace_expected": bool(metadata.get("runtime_trace_expected", True)),
        "command_sha256": command_sha256,
        "command": profile_command,
        "prediction_receipt": metadata.get("prediction_receipt"),
        "effective_command_sha256": effective_command_sha256,
        "prediction": _prediction(command_sha256) or (
            {"call_prediction": metadata.get("call_prediction"),
             "raw_command_sha256": command_sha256}
            if isinstance(metadata.get("call_prediction"), dict)
            else {"raw_command_sha256": command_sha256}
        ),
        "runtime_request_at": time.time(),
        "tool_timeout_seconds": tool_timeout_seconds,
    }
    for name in ("logical_session_id", "session_key", "agent_id", "tool_call_id", "run_id"):
        value = metadata.get(name)
        if isinstance(value, str) and value:
            request[name] = value
    capture = None
    capture_path = None
    capture_root = os.environ.get('CLAWBOX_PLACEMENT_CAPTURE_ROOT')
    if capture_root and request['execution_scope'] == 'agent-tool':
        from pathlib import Path
        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', execution_id):
            raise ValueError('unsafe placement capture identity')
        capture_path = Path(capture_root) / (execution_id + '.json')
        capture = {'execution_id': execution_id, 'profile_command_sha256': command_sha256,
                   'effective_command_sha256': effective_command_sha256,
                   'remote_command': ssh_argv[-1], 'complete': False}
        capture_path.write_text(json.dumps(capture), encoding='utf-8')
        request['placement_capture_path'] = str(capture_path)
    try:
        _audit("admission_requested", execution_id=execution_id,
               operation=request["operation"], execution_scope=request["execution_scope"])
        admission = _post("/v1/tool/admit", request, attempts=3)
        if admission.get("decision") != "ADMIT":
            raise RuntimeError(f"unexpected policy decision: {admission.get('decision')!r}")
        if admission.get("duplicate") is True:
            # The admission ledger is idempotent, but an idempotent response
            # is not permission to execute the side effect again.  A caller
            # that lost the first response must fail closed; exact-ID result
            # validation will reject the incomplete operation and cleanup
            # will reclaim the owning sandbox.
            raise RuntimeError(
                "duplicate policy admission cannot launch a second SSH subprocess"
            )
        route = _admission_route(admission)
        _audit("admitted", execution_id=execution_id,
               endpoint_epoch=route["epoch"], endpoint_port=route["port"],
               control_http=_LAST_POST_TIMING)
    except Exception as exc:
        _audit("admission_failed", execution_id=execution_id,
               error_type=type(exc).__name__, error=str(exc))
        print(f"ClawBox policy admission failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 125

    execution_started_at = time.time()
    if admission.get('notify_execution_start'):
        progress = {'url': policy_url, 'token': policy_token,
                    'signals': bool(admission.get('signal_progress')),
                    'adapter': str(admission.get('progress_adapter') or ''),
                    'timeout_seconds': admission['progress_timeout_seconds'], 'request': {
            'session_id': session_id, 'execution_id': execution_id,
            'command_sha256': command_sha256, 'endpoint_sandbox_id': route['sandbox_id'],
            'endpoint_epoch': route['epoch'],
            **{name: request[name] for name in
               ('logical_session_id', 'session_key', 'agent_id', 'tool_call_id', 'run_id')
               if name in request},
        }}
        for index, argument in enumerate(ssh_argv):
            marker = argument.find(PREFIX + 'b64:')
            if marker < 0:
                continue
            start = marker + len(PREFIX + 'b64:')
            end = argument.index('\n', start)
            header = json.loads(_b64url_decode(argument[start:end]))
            header['progress_control'] = progress
            encoded = base64.urlsafe_b64encode(json.dumps(header).encode()).decode().rstrip('=')
            ssh_argv[index] = argument[:start] + encoded + argument[end:]
            break
        else:
            raise RuntimeError('progress control requires a Tool execution envelope')
    try:
        return_code = _wait_for_ssh(
            [real_ssh, *_ssh_args_for_route(ssh_argv, route)], execution_id,
            timeout_seconds=tool_timeout_seconds,
            **({'capture': capture} if capture is not None else {}),
        )
    except Exception as exc:
        _audit("ssh_start_failed", execution_id=execution_id, error=str(exc))
        print(f"ClawBox real SSH could not start: {exc}", file=sys.stderr)
        return_code = 127
    ssh_reaped_at = time.time()
    execution_completed_at = time.time()
    if capture is not None:
        capture['complete'] = 'stdin_b64' in capture and capture.get('capture_error') is None
        capture_path.write_text(json.dumps(capture), encoding='utf-8')
    completion = {
        **request,
        "execution_started_at": execution_started_at,
        "execution_completed_at": execution_completed_at,
        "exit_code": return_code,
        "endpoint_sandbox_id": route["sandbox_id"],
        "endpoint_epoch": route["epoch"],
        "endpoint_host": route["host"],
        "endpoint_port": route["port"],
        "ssh_reaped_at": ssh_reaped_at,
    }
    try:
        completion_post_started = time.monotonic()
        _post("/v1/tool/complete", completion, attempts=3)
        _audit("completed", execution_id=execution_id, exit_code=return_code,
               ssh_reaped_at=ssh_reaped_at,
               control_http=_LAST_POST_TIMING,
               completion_post_seconds=time.monotonic() - completion_post_started)
    except Exception as exc:
        # The command has already run. Never retry it to repair a missing
        # completion; fail the caller and let exact-ID acceptance reject the run.
        _audit("completion_failed", execution_id=execution_id,
               exit_code=return_code, error_type=type(exc).__name__, error=str(exc))
        print(f"ClawBox policy completion failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 125
    return return_code


def _run() -> int:
    capture_root = os.environ.get('CLAWBOX_PLACEMENT_CAPTURE_ROOT')
    if not capture_root:
        return _main()
    # Serializing the entire SSH lifecycle also prevents a later prefix command
    # from competing with replicas while the preceding completion is measured.
    import fcntl
    from pathlib import Path
    root = Path(capture_root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / 'session.lock').open('a') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        return _main()


def main() -> int:
    try:
        return _run()
    finally:
        _close_control_connection()


if __name__ == "__main__":
    raise SystemExit(main())
