from __future__ import annotations

import base64
import hashlib
import io
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest


_SPEC = importlib.util.spec_from_file_location(
    "clawbox_policy_ssh", Path(__file__).parents[1] / "scripts" / "clawbox-policy-ssh.py",
)
assert _SPEC is not None and _SPEC.loader is not None
policy_ssh = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(policy_ssh)


@pytest.fixture(autouse=True)
def close_control_connection():
    policy_ssh._close_control_connection()
    yield
    policy_ssh._close_control_connection()


@pytest.mark.skipif(not hasattr(os, 'pidfd_open'), reason='Linux process exit notification')
def test_process_exit_notification_reaps_status_without_timed_polling(monkeypatch):
    with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(.05); raise SystemExit(7)']) as child:
        original_wait = child.wait

        def wait(timeout=None):
            assert timeout is None, 'exit notification must not return to timed polling'
            return original_wait()

        monkeypatch.setattr(child, 'wait', wait)
        assert policy_ssh._wait_for_exit(child, 5) == 7
        assert child.returncode == 7


@pytest.mark.skipif(not hasattr(os, 'pidfd_open'), reason='Linux process exit notification')
def test_process_exit_notification_timeout_does_not_reap_running_command():
    with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']) as child:
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                policy_ssh._wait_for_exit(child, .02)
            assert child.poll() is None
        finally:
            child.terminate()
            child.wait()


@pytest.mark.skipif(sys.platform == 'win32', reason='Unix pipe capture in Runtime VM')
@pytest.mark.parametrize('close_input', [False, True])
def test_placement_capture_preserves_binary_input_and_open_stdin(tmp_path, monkeypatch, close_input):
    reader, writer = os.pipe()
    payload = b'binary\x00input\xff' if close_input else b''
    if payload:
        os.write(writer, payload)
    if close_input:
        os.close(writer)
    observed = tmp_path/'observed.bin'
    code = (f'import sys,pathlib; pathlib.Path({str(observed)!r}).write_bytes(sys.stdin.buffer.read())'
            if close_input else
            'import select,sys; sys.exit(1 if select.select([sys.stdin],[],[],.1)[0] else 0)')
    capture = {}
    try:
        with os.fdopen(reader, 'rb') as stream:
            monkeypatch.setattr(policy_ssh.sys, 'stdin', stream)
            assert policy_ssh._wait_for_ssh([sys.executable, '-c', code], 'capture-test',
                                           timeout_seconds=3, capture=capture) == 0
        assert base64.b64decode(capture['stdin_b64']) == payload
        assert capture['stdin_eof'] is close_input
        assert capture['capture_error'] is None
        if close_input:
            assert observed.read_bytes() == payload
    finally:
        if not close_input:
            os.close(writer)


def test_post_accepts_sanitizer_safe_policy_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_AUTH", "auth-token")
    monkeypatch.delenv("CLAWBOX_POLICY_CONTROL_TOKEN", raising=False)
    requests = []

    class Connection:
        sock = None

        def __init__(self, host, port, timeout):
            self.timeout = timeout

        def connect(self):
            from types import SimpleNamespace
            self.sock = SimpleNamespace(getsockname=lambda: ('127.0.0.1', 12345))

        def request(self, method, path, body, headers):
            requests.append((method, path, json.loads(body), headers))

        def getresponse(self):
            from types import SimpleNamespace
            return SimpleNamespace(status=200, read=lambda: b'{"status":"ok"}')

        def close(self):
            pass

    monkeypatch.setattr(policy_ssh.http.client, "HTTPConnection", Connection)

    assert policy_ssh._post("/v1/tool/admit", {"x": 1}, attempts=1) == {"status": "ok"}
    assert requests == [("POST", "/v1/tool/admit", {"x": 1},
                         {"Authorization": "Bearer auth-token", "Content-Type": "application/json"})]


def _argv(tool_name: str = "exec") -> list[str]:
    metadata = json.dumps(
        {"v": 1, "execution_id": "exec-a", "tool_name": tool_name,
         "logical_session_id": "logical-session", "session_key": "agent:main:child",
         "agent_id": "agent", "tool_call_id": "tool-call", "run_id": "run"},
        separators=(",", ":"),
    )
    return [
        "-F", "/state/openclaw/ssh/config", "openclaw-sandbox",
        policy_ssh.PREFIX + metadata + "\nprintf /run/identity",
    ]


def test_long_queued_admission_does_not_retry_or_consume_command_timeout(monkeypatch, tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(self.path)
            if self.path == "/v1/tool/admit":
                time.sleep(.2)  # Longer than the ordinary callback timeout.
                response = {"decision": "ADMIT", "sandbox_id": "tool-a", "epoch": 1,
                            "container_port": 2222, "host": "192.0.2.20", "port": 20020}
            else:
                response = {"status": "COMPLETED"}
            payload = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for name, value in {
        "CLAWBOX_REAL_SSH": "/fake/ssh",
        "CLAWBOX_POLICY_CONTROL_URL": f"http://127.0.0.1:{server.server_port}",
        "CLAWBOX_POLICY_CONTROL_AUTH": "test-token",
        "CLAWBOX_POLICY_SESSION_ID": "session-a",
        "CLAWBOX_TOOL_SANDBOX_ID": "tool-a",
        "CLAWBOX_SSH_HOST_KEY_ALIAS": "clawbox-tool-tool-a",
        "CLAWBOX_POLICY_TIMEOUT_SECONDS": ".05",
        "CLAWBOX_POLICY_ADMISSION_TIMEOUT_SECONDS": "5",
        "CLAWBOX_TOOL_TIMEOUT_SECONDS": "300",
    }.items():
        monkeypatch.setenv(name, value)
    executions = tmp_path / "executions"
    timeouts = []

    def execute(_argv, _execution_id, *, timeout_seconds):
        timeouts.append(timeout_seconds)
        return subprocess.run([sys.executable, "-c",
                               "from pathlib import Path; import sys; "
                               "p=Path(sys.argv[1]); p.open('a').write('executed\\n')",
                               str(executions)], timeout=timeout_seconds).returncode

    monkeypatch.setattr(policy_ssh, "_wait_for_ssh", execute)
    monkeypatch.setattr(sys, "argv", ["clawbox-policy-ssh.py", *_argv()])
    try:
        assert policy_ssh.main() == 0
        assert requests.count("/v1/tool/admit") == 1
        assert executions.read_text().splitlines() == ["executed"]
        assert timeouts == [300]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_admission_timeout_does_not_change_callback_timeout(monkeypatch):
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_AUTH", "test-token")
    monkeypatch.setenv("CLAWBOX_POLICY_TIMEOUT_SECONDS", "3600")
    monkeypatch.setenv("CLAWBOX_POLICY_ADMISSION_TIMEOUT_SECONDS", "21660")
    timeouts = []

    instances = []

    class Connection:
        def __init__(self, host, port, timeout):
            self.timeout = timeout
            self.sock = self
            instances.append(self)

        def settimeout(self, timeout):
            timeouts.append(timeout)

        def getsockname(self):
            return ('127.0.0.1', 12345)

        def request(self, *args, **kwargs):
            assert self.timeout == timeouts[-1]

        def getresponse(self):
            from types import SimpleNamespace
            return SimpleNamespace(status=200, read=lambda: b'{}')

        def close(self):
            pass

    monkeypatch.setattr(policy_ssh.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(policy_ssh.select, "select", lambda *args: ([], [], []))
    for path in ("/v1/tool/admit", "/v1/tool/start", "/v1/tool/complete"):
        policy_ssh._post(path, {}, attempts=1)
    assert timeouts == [21660, 3600, 3600]
    assert len(instances) == 1


def test_clawtune_prediction_crosses_ssh_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    prediction = {"schema_version": "call_load.v2", "scope": "tool_call",
                  "targets": {"memory_extra_peak_bytes": {"status": "available", "p90": 1024}}}
    header = {"v": 1, "execution_id": "exec-a", "tool_name": "exec",
              "call_prediction": prediction}
    encoded = base64.urlsafe_b64encode(json.dumps(header).encode()).decode().rstrip("=")
    argv = ["tool-a", policy_ssh.PREFIX + "b64:" + encoded + "\ntrue"]
    parsed, _command, profile = policy_ssh._envelope(argv)
    assert profile == "true"
    assert parsed["call_prediction"] == prediction


def test_policy_route_is_injected_per_invocation_without_replacing_ssh_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_AUTH", "token")
    monkeypatch.setenv("CLAWBOX_POLICY_SESSION_ID", "session-a")
    monkeypatch.setenv("CLAWBOX_TOOL_SANDBOX_ID", "tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_HOST_KEY_ALIAS", "clawbox-tool-tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_CONTROL_DIR", "/state/openclaw/session-a/ssh")
    monkeypatch.setenv("CLAWBOX_SSH_CONTROL_PERSIST_SECONDS", "60")
    posted: list[tuple[str, dict]] = []

    def post(path: str, body: dict, *, attempts: int) -> dict:
        posted.append((path, body))
        if path.endswith("/admit"):
            return {
                "decision": "ADMIT", "sandbox_id": "tool-a", "epoch": 9,
                "container_port": 2222, "host": "192.0.2.20", "port": 20020,
            }
        return {"status": "COMPLETED"}

    monkeypatch.setattr(policy_ssh, '_wait_for_exit', lambda child, timeout: child.wait())

    class Child:
        def wait(self) -> int:
            return 0

    launched: list[list[str]] = []
    monkeypatch.setattr(policy_ssh, "_post", post)
    monkeypatch.setattr(policy_ssh.subprocess, "Popen", lambda argv, **_kwargs: (launched.append(argv) or Child()))
    monkeypatch.setattr(sys, "argv", ["clawbox-policy-ssh.py", *_argv()])

    assert policy_ssh.main() == 0
    assert len(launched) == 1
    command = launched[0]
    assert command[0] == "/fake/ssh"
    assert "-F" in command and "/state/openclaw/ssh/config" in command
    assert "-o" in command
    assert "HostName=192.0.2.20" in command
    assert "Port=20020" in command
    assert "HostKeyAlias=clawbox-tool-tool-a" in command
    assert "ControlMaster=auto" in command
    assert "ControlPersist=60" in command
    assert any(value.startswith("ControlPath=/state/openclaw/session-a/ssh/tool-")
               for value in command)
    assert command[-2] == "openclaw-sandbox"
    assert command[-1].endswith("\nprintf /run/identity\n} 2>&1")
    assert [path for path, _body in posted] == ["/v1/tool/admit", "/v1/tool/complete"]
    assert posted[0][1]["command"] == "printf /run/identity"
    assert posted[0][1]["command_sha256"] == hashlib.sha256(
        posted[0][1]["command"].encode()
    ).hexdigest()
    assert {name: posted[0][1][name] for name in (
        "logical_session_id", "session_key", "agent_id", "tool_call_id", "run_id",
    )} == {
        "logical_session_id": "logical-session", "session_key": "agent:main:child",
        "agent_id": "agent", "tool_call_id": "tool-call", "run_id": "run",
    }
    completion = posted[-1][1]
    assert completion["logical_session_id"] == "logical-session"
    assert completion["endpoint_sandbox_id"] == "tool-a"
    assert completion["endpoint_epoch"] == 9
    assert completion["ssh_reaped_at"] <= completion["execution_completed_at"]


def test_policy_route_replaces_stale_explicit_port_and_route_options() -> None:
    argv = [
        "-i", "/state/id", "-p", "20009",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "HostName=192.0.2.9",
        "-oPort=20009",
        "-o", "HostKeyAlias=stale-tool",
        "-o", "ControlMaster=yes",
        "-o", "ControlPath=/tmp/stale-master",
        "executor@192.0.2.9", "true",
    ]
    route = {
        "sandbox_id": "tool-a", "host": "192.0.2.20", "port": 20020,
        "host_key_alias": "clawbox-tool-tool-a", "epoch": 7,
    }
    previous = os.environ.get("CLAWBOX_SSH_CONTROL_DIR")
    previous_persist = os.environ.get("CLAWBOX_SSH_CONTROL_PERSIST_SECONDS")
    os.environ["CLAWBOX_SSH_CONTROL_DIR"] = "/state/openclaw/session-a/ssh"
    os.environ["CLAWBOX_SSH_CONTROL_PERSIST_SECONDS"] = "60"
    try:
        command = policy_ssh._ssh_args_for_route(argv, route)
    finally:
        if previous is None:
            os.environ.pop("CLAWBOX_SSH_CONTROL_DIR", None)
        else:
            os.environ["CLAWBOX_SSH_CONTROL_DIR"] = previous
        if previous_persist is None:
            os.environ.pop("CLAWBOX_SSH_CONTROL_PERSIST_SECONDS", None)
        else:
            os.environ["CLAWBOX_SSH_CONTROL_PERSIST_SECONDS"] = previous_persist

    assert "-p" not in command
    assert "20009" not in command
    assert "HostName=192.0.2.9" not in command
    assert "Port=20009" not in command
    assert "HostKeyAlias=stale-tool" not in command
    assert "ControlMaster=yes" not in command
    assert "ControlPath=/tmp/stale-master" not in command
    assert "StrictHostKeyChecking=yes" in command
    assert "HostName=192.0.2.20" in command
    assert "Port=20020" in command
    assert "HostKeyAlias=clawbox-tool-tool-a" in command
    assert "ControlMaster=auto" in command
    assert "ControlPersist=60" in command
    assert any(value.startswith("ControlPath=/state/openclaw/session-a/ssh/tool-")
               for value in command)
    assert command[-2:] == ["executor@192.0.2.9", "true"]


@pytest.mark.parametrize("persist", [0, 60, 300])
def test_verified_restore_uses_the_agent_socket_only_for_the_same_route(monkeypatch, persist):
    from clawbox.experiments.openclaw_driver import NativeSSHRoute, ssh_control_directory
    from clawbox.experiments.tool_admission import native_ssh_identity_command
    monkeypatch.setenv("CLAWBOX_SSH_CONTROL_DIR", ssh_control_directory("session"))
    monkeypatch.setenv("CLAWBOX_SSH_CONTROL_PERSIST_SECONDS", str(persist))
    paths = set()
    for epoch in (8, 9):
        route = NativeSSHRoute("tool-a", 2222, epoch, "192.0.2.20", 20020)
        args = shlex.split(native_ssh_identity_command(
            route, "session", control_persist_seconds=persist))
        assert "StrictHostKeyChecking=yes" in args and "TASK_ID" in args[-1]
        if persist:
            assert "ControlMaster=yes" in args and f"ControlPersist={persist}" in args
            path = next(x for x in args if x.startswith("ControlPath="))
            actual = policy_ssh._ssh_args_for_route(["executor@tool", "true"], {
                "sandbox_id": route.sandbox_id, "epoch": epoch, "host": route.host,
                "port": route.port, "host_key_alias": "clawbox-tool-tool-a"})
            assert path in actual and "ControlMaster=auto" in actual
            paths.add(path)
        else:
            assert not any(x.startswith("Control") for x in args)
    assert len(paths) == (2 if persist else 0)


def test_policy_route_changes_control_path_with_endpoint_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAWBOX_SSH_CONTROL_DIR", "/run/clawbox-ssh")
    monkeypatch.setenv("CLAWBOX_SSH_CONTROL_PERSIST_SECONDS", "60")
    argv = ["executor@tool", "true"]
    route = {
        "sandbox_id": "tool-a", "epoch": 7, "host": "192.0.2.20",
        "port": 20020, "host_key_alias": "clawbox-tool-tool-a",
    }
    first = policy_ssh._ssh_args_for_route(argv, route)
    route["epoch"] = 8
    second = policy_ssh._ssh_args_for_route(argv, route)
    first_path = next(value for value in first if value.startswith("ControlPath="))
    second_path = next(value for value in second if value.startswith("ControlPath="))
    assert first_path != second_path


@pytest.mark.parametrize(
    "tool_name", ("exec", "process", "read", "write", "edit", "apply_patch"),
)
def test_each_tool_vm_operation_keeps_its_native_policy_operation(
    monkeypatch: pytest.MonkeyPatch, tool_name: str,
) -> None:
    """Every OpenClaw Tool-VM operation must carry the execution envelope."""
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_TOKEN", "token")
    monkeypatch.setenv("CLAWBOX_POLICY_SESSION_ID", "session-a")
    monkeypatch.setenv("CLAWBOX_TOOL_SANDBOX_ID", "tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_HOST_KEY_ALIAS", "clawbox-tool-tool-a")
    posted: list[tuple[str, dict]] = []

    def post(path: str, body: dict, *, attempts: int) -> dict:
        posted.append((path, body))
        if path.endswith("/admit"):
            return {
                "decision": "ADMIT", "sandbox_id": "tool-a", "epoch": 1,
                "container_port": 2222, "host": "192.0.2.20", "port": 20020,
            }
        return {"status": "COMPLETED"}

    monkeypatch.setattr(policy_ssh, '_wait_for_exit', lambda child, timeout: child.wait())

    class Child:
        def wait(self) -> int:
            return 0

    monkeypatch.setattr(policy_ssh, "_post", post)
    monkeypatch.setattr(policy_ssh.subprocess, "Popen", lambda _argv, **_kwargs: Child())
    monkeypatch.setattr(sys, "argv", ["clawbox-policy-ssh.py", *_argv(tool_name)])

    assert policy_ssh.main() == 0
    assert posted[0][1]["operation"] == tool_name
    assert posted[1][1]["operation"] == tool_name


def test_unrecognized_unenveloped_ssh_is_rejected_before_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAWBOX_POLICY_REQUIRE_ENVELOPE", "1")
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setattr(sys, "argv", ["clawbox-policy-ssh.py", "tool-a", "true"])

    def fail_spawn(_argv: list[str]):
        raise AssertionError("unenveloped Agent operation reached OpenSSH")

    monkeypatch.setattr(policy_ssh.subprocess, "call", fail_spawn)
    assert policy_ssh.main() == 125


def test_openclaw_filesystem_ssh_gets_admission_and_bridge_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAWBOX_POLICY_REQUIRE_ENVELOPE", "1")
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_TOKEN", "token")
    monkeypatch.setenv("CLAWBOX_POLICY_SESSION_ID", "session-a")
    monkeypatch.setenv("CLAWBOX_TOOL_SANDBOX_ID", "tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_HOST_KEY_ALIAS", "clawbox-tool-tool-a")
    posted: list[tuple[str, dict]] = []
    launched: list[list[str]] = []

    def post(path: str, body: dict, *, attempts: int) -> dict:
        posted.append((path, body))
        if path.endswith("/admit"):
            return {
                "decision": "ADMIT", "sandbox_id": "tool-a", "epoch": 3,
                "container_port": 2222, "host": "192.0.2.20", "port": 20020,
            }
        return {"status": "COMPLETED"}

    monkeypatch.setattr(policy_ssh, '_wait_for_exit', lambda child, timeout: child.wait())

    class Child:
        def wait(self) -> int:
            return 0

    monkeypatch.setattr(policy_ssh, "_post", post)
    monkeypatch.setattr(
        policy_ssh.subprocess, "Popen", lambda argv, **_kwargs: (launched.append(argv) or Child()),
    )
    remote = "/bin/sh -c 'printf data' openclaw-sandbox-fs /workspace/a"
    monkeypatch.setattr(sys, "argv", [
        "clawbox-policy-ssh.py", "-F", "/tmp/config", "-T",
        "openclaw-sandbox", remote,
    ])

    assert policy_ssh.main() == 0
    request = posted[0][1]
    assert request["operation"] == "filesystem"
    assert request["execution_scope"] == "agent-tool"
    assert request["runtime_trace_expected"] is False
    assert request["execution_id"]
    assert launched[0][-1].startswith(policy_ssh.PREFIX + "b64:")
    assert launched[0][-1].endswith(remote)
    header = launched[0][-1].split("\n", 1)[0].removeprefix(policy_ssh.PREFIX + "b64:")
    bridge_metadata = json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))
    encoded_profile = bridge_metadata["profile_command_b64"]
    assert base64.urlsafe_b64decode(
        encoded_profile + "=" * (-len(encoded_profile) % 4)
    ).decode() == remote
    assert posted[1][1]["execution_id"] == request["execution_id"]


def test_openclaw_backend_preparation_is_admitted_but_not_counted_as_agent_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    argv = ["-F", "/tmp/config", "-T", "openclaw-sandbox", "pwd"]
    parsed = policy_ssh._openclaw_unenveloped(argv)
    assert parsed is not None
    metadata, command, profile_command = parsed
    assert command == "pwd"
    assert profile_command == "pwd"
    assert metadata["tool_name"] == "ssh_backend_maintenance"
    assert metadata["execution_scope"] == "backend-maintenance"
    assert argv[-1].startswith(policy_ssh.PREFIX)


def test_wrapped_exec_admits_logical_digest_and_exposes_payload_clauses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_TOKEN", "token")
    monkeypatch.setenv("CLAWBOX_POLICY_SESSION_ID", "session-a")
    monkeypatch.setenv("CLAWBOX_TOOL_SANDBOX_ID", "tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_HOST_KEY_ALIAS", "clawbox-tool-tool-a")
    posted: list[tuple[str, dict]] = []
    launched: list[list[str]] = []

    def post(path: str, body: dict, *, attempts: int) -> dict:
        posted.append((path, body))
        if path.endswith("/admit"):
            return {
                "decision": "ADMIT", "sandbox_id": "tool-a", "epoch": 4,
                "container_port": 2222, "host": "192.0.2.20", "port": 20020,
            }
        return {"status": "COMPLETED"}

    monkeypatch.setattr(policy_ssh, '_wait_for_exit', lambda child, timeout: child.wait())

    class Child:
        def wait(self) -> int:
            return 0

    logical = "printf logical"
    logical_b64 = base64.urlsafe_b64encode(logical.encode()).decode().rstrip("=")
    metadata = base64.urlsafe_b64encode(json.dumps({
        "v": 1,
        "execution_id": "exec-wrapped",
        "tool_name": "exec",
        "profile_command_b64": logical_b64,
    }, separators=(",", ":")).encode()).decode().rstrip("=")
    wrapper = (
        "env PATH=/state/session-a/bin CLAWTUNE_EXECUTION_ID=exec-wrapped "
        "/bin/sh -c 'cd /workspace && "
    )
    remote = wrapper + policy_ssh.PREFIX + "b64:" + metadata + "\n" + logical + "'"
    monkeypatch.setattr(policy_ssh, "_post", post)
    monkeypatch.setattr(
        policy_ssh.subprocess, "Popen", lambda argv, **_kwargs: (launched.append(argv) or Child()),
    )
    monkeypatch.setattr(sys, "argv", [
        "clawbox-policy-ssh.py", "-F", "/tmp/config", "openclaw-sandbox", remote,
    ])

    assert policy_ssh.main() == 0
    request = posted[0][1]
    script = "export PATH=/state/session-a/bin CLAWTUNE_EXECUTION_ID=exec-wrapped\ncd /workspace && " + logical
    effective = "{\n" + script + "\n} 2>&1"
    assert request["command_sha256"] == hashlib.sha256(logical.encode()).hexdigest()
    assert request["effective_command_sha256"] == hashlib.sha256(effective.encode()).hexdigest()
    launched_remote = launched[0][-1]
    assert launched_remote.startswith("{\n" + policy_ssh.PREFIX + "b64:")
    header = launched_remote.split(policy_ssh.PREFIX + "b64:", 1)[1].split("\n", 1)[0]
    bridge_metadata = json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4)))
    encoded_profile = bridge_metadata["profile_command_b64"]
    assert base64.urlsafe_b64decode(
        encoded_profile + "=" * (-len(encoded_profile) % 4)
    ).decode() == logical
    assert launched_remote.endswith("\n" + script + "\n} 2>&1")


@pytest.mark.parametrize('progress', [False, True])
def test_deferred_timeout_is_removed_from_profile_and_begins_after_admission(
    monkeypatch: pytest.MonkeyPatch, progress,
) -> None:
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_TOKEN", "token")
    monkeypatch.setenv("CLAWBOX_POLICY_SESSION_ID", "session-a")
    monkeypatch.setenv("CLAWBOX_TOOL_SANDBOX_ID", "tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_HOST_KEY_ALIAS", "clawbox-tool-tool-a")
    monkeypatch.setenv("CLAWBOX_TOOL_TIMEOUT_SECONDS", "600")
    logical = "printf logical"
    deferred = policy_ssh.DEFERRED_TIMEOUT_PREFIX + "300\n" + logical
    logical_b64 = base64.urlsafe_b64encode(deferred.encode()).decode().rstrip("=")
    metadata = base64.urlsafe_b64encode(json.dumps({
        "v": 1, "execution_id": "exec-deferred", "tool_name": "exec",
        "profile_command_b64": logical_b64,
    }, separators=(",", ":")).encode()).decode().rstrip("=")
    remote = policy_ssh.PREFIX + "b64:" + metadata + "\n" + deferred
    posted: list[tuple[str, dict]] = []
    waited: list[float] = []

    def post(path: str, body: dict, *, attempts: int) -> dict:
        posted.append((path, body))
        if path.endswith("/admit"):
            return {
                "decision": "ADMIT", "sandbox_id": "tool-a", "epoch": 1,
                "container_port": 2222, "host": "192.0.2.20", "port": 20020,
                "notify_execution_start": progress,
                "progress_timeout_seconds": 30,
            }
        return {"status": "COMPLETED"}

    def wait(_argv: list[str], _execution_id: str,
             timeout_seconds: float | None = None) -> int:
        waited.append(timeout_seconds or 0)
        encoded = _argv[-1].split(policy_ssh.PREFIX + 'b64:', 1)[1].split('\n', 1)[0]
        header = json.loads(policy_ssh._b64url_decode(encoded))
        assert ('progress_control' in header) == progress
        if progress:
            witness = header['progress_control']
            assert witness['request']['endpoint_epoch'] == 1
            assert witness['request']['command_sha256'] == hashlib.sha256(logical.encode()).hexdigest()
        return 0

    monkeypatch.setattr(policy_ssh, "_post", post)
    monkeypatch.setattr(policy_ssh, "_wait_for_ssh", wait)
    monkeypatch.setattr(sys, "argv", [
        "clawbox-policy-ssh.py", "-F", "/tmp/config", "openclaw-sandbox", remote,
    ])

    assert policy_ssh.main() == 0
    request = posted[0][1]
    assert request["command_sha256"] == hashlib.sha256(logical.encode()).hexdigest()
    assert request["tool_timeout_seconds"] == 300
    assert waited == [300]


def test_real_ssh_timeout_is_reported_as_124_and_sends_cancel(monkeypatch) -> None:
    monkeypatch.setattr(policy_ssh, '_wait_for_exit', lambda child, timeout: child.wait())

    class Child:
        waits = 0

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits == 1:
                raise subprocess.TimeoutExpired("ssh", timeout)
            return 0

        def poll(self):
            return None

        def kill(self):
            raise AssertionError("cooperative cancel should reap SSH")

    child = Child()
    monkeypatch.setattr(policy_ssh, "_wait_for_exit", lambda child, timeout: child.wait(timeout=timeout))
    cancellations: list[list[str]] = []
    monkeypatch.setattr(policy_ssh.subprocess, "Popen", lambda *_args, **_kwargs: child)
    monkeypatch.setattr(
        policy_ssh.subprocess, "run",
        lambda argv, **_kwargs: (
            cancellations.append(argv)
            or subprocess.CompletedProcess(argv, 0)
        ),
    )

    assert policy_ssh._wait_for_ssh(
        ["ssh", "target", "command"], "exec-timeout", timeout_seconds=300,
    ) == 124
    assert cancellations == [["ssh", "target", policy_ssh.CANCEL_PREFIX + "exec-timeout"]]


@pytest.mark.parametrize("cancel_error", [
    subprocess.TimeoutExpired("cancel-ssh", 10), OSError("transport unavailable"),
])
def test_cancel_transport_failure_still_kills_and_reaps_original_ssh(monkeypatch, cancel_error, tmp_path):
    class Child:
        killed = False
        reaped = False

        def wait(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired("ssh", timeout)
            assert self.killed
            self.reaped = True
            return -9

        def poll(self):
            return None

        def kill(self):
            self.killed = True

    child = Child()
    cancellations = []

    def cancel(argv, **kwargs):
        cancellations.append(argv)
        raise cancel_error

    audit = tmp_path / "policy-ssh.jsonl"
    monkeypatch.setenv("CLAWBOX_POLICY_AUDIT_FILE", str(audit))
    monkeypatch.setattr(policy_ssh, "_wait_for_exit", lambda child, timeout: child.wait(timeout))
    monkeypatch.setattr(policy_ssh.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(policy_ssh.subprocess, "run", cancel)
    assert policy_ssh._wait_for_ssh(["ssh", "target", "command"], "exec-timeout", 300) == 124
    assert child.killed and child.reaped
    assert len(cancellations) == 3
    assert all(argv[-1] == policy_ssh.CANCEL_PREFIX + "exec-timeout" for argv in cancellations)
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    assert [(r["stage"], r["execution_id"], r["error_type"]) for r in records] == [
        ("cancel_transport_failed", "exec-timeout", type(cancel_error).__name__)
    ] * 3


def test_policy_rejects_cross_tool_endpoint_before_spawning_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_TOKEN", "token")
    monkeypatch.setenv("CLAWBOX_POLICY_SESSION_ID", "session-a")
    monkeypatch.setenv("CLAWBOX_TOOL_SANDBOX_ID", "tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_HOST_KEY_ALIAS", "clawbox-tool-tool-a")
    posted: list[str] = []

    def post(path: str, _body: dict, *, attempts: int) -> dict:
        posted.append(path)
        return {
            "decision": "ADMIT", "sandbox_id": "tool-b", "epoch": 1,
            "container_port": 2222, "host": "192.0.2.21", "port": 20021,
        }

    def fail_spawn(_argv: list[str]):
        raise AssertionError("cross-Tool route reached subprocess")

    monkeypatch.setattr(policy_ssh, "_post", post)
    monkeypatch.setattr(policy_ssh.subprocess, "Popen", fail_spawn)
    monkeypatch.setattr(sys, "argv", ["clawbox-policy-ssh.py", *_argv()])

    assert policy_ssh.main() == 125
    assert posted == ["/v1/tool/admit"]


def test_policy_rejects_duplicate_admission_before_spawning_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idempotent admission must not duplicate the Tool side effect."""
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_TOKEN", "token")
    monkeypatch.setenv("CLAWBOX_POLICY_SESSION_ID", "session-a")
    monkeypatch.setenv("CLAWBOX_TOOL_SANDBOX_ID", "tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_HOST_KEY_ALIAS", "clawbox-tool-tool-a")
    posted: list[str] = []

    def post(path: str, _body: dict, *, attempts: int) -> dict:
        posted.append(path)
        return {
            "decision": "ADMIT", "duplicate": True, "sandbox_id": "tool-a",
            "epoch": 1, "container_port": 2222,
            "host": "192.0.2.20", "port": 20020,
        }

    def fail_spawn(_argv: list[str]):
        raise AssertionError("duplicate admission reached subprocess")

    monkeypatch.setattr(policy_ssh, "_post", post)
    monkeypatch.setattr(policy_ssh.subprocess, "Popen", fail_spawn)
    monkeypatch.setattr(sys, "argv", ["clawbox-policy-ssh.py", *_argv()])

    assert policy_ssh.main() == 125
    assert posted == ["/v1/tool/admit"]


def test_policy_rejects_non_ssh_container_port_before_spawning_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_TOKEN", "token")
    monkeypatch.setenv("CLAWBOX_POLICY_SESSION_ID", "session-a")
    monkeypatch.setenv("CLAWBOX_TOOL_SANDBOX_ID", "tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_HOST_KEY_ALIAS", "clawbox-tool-tool-a")
    posted: list[str] = []

    def post(path: str, _body: dict, *, attempts: int) -> dict:
        posted.append(path)
        return {
            "decision": "ADMIT", "sandbox_id": "tool-a", "epoch": 1,
            "container_port": 49983, "host": "192.0.2.20", "port": 20020,
        }

    def fail_spawn(_argv: list[str]):
        raise AssertionError("non-SSH container port reached subprocess")

    monkeypatch.setattr(policy_ssh, "_post", post)
    monkeypatch.setattr(policy_ssh.subprocess, "Popen", fail_spawn)
    monkeypatch.setattr(sys, "argv", ["clawbox-policy-ssh.py", *_argv()])

    assert policy_ssh.main() == 125
    assert posted == ["/v1/tool/admit"]


@pytest.mark.skipif(sys.platform == "win32", reason="native commands use a POSIX shell")
@pytest.mark.parametrize("tool_name", ["exec", "filesystem"])
def test_output_order_is_merged_only_for_exec(tool_name):
    logical = "printf 'first\\n' >&2; printf 'second\\n'; cat <<'EOF'\nthird\nEOF"
    args = [policy_ssh.PREFIX + json.dumps({
        "v": 1, "execution_id": "exec-order", "tool_name": tool_name,
    }) + "\n" + logical]
    _, effective, profile = policy_ssh._envelope(args)
    assert profile == logical
    for _ in range(10):
        result = subprocess.run(["/bin/sh", "-c", effective], capture_output=True, text=True)
        assert result.returncode == 0
        if tool_name == "exec":
            assert result.stdout == "first\nsecond\nthird\n"
            assert result.stderr == ""
        else:
            assert result.stdout == "second\nthird\n"
            assert result.stderr == "first\n"


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX shell")
def test_visible_launcher_preserves_environment_cwd_input_and_status(tmp_path):
    payload = "cd " + shlex.quote(str(tmp_path)) + " && " + (
        "printf '%s\\n' \"$HOME\" \"$PWD\"; cat; printf 'error\\n' >&2; exit 7")
    wrapper = "env " + " ".join(map(shlex.quote, [
        'HOME=/tmp/a $literal `not-executed`', 'CLAWTUNE_EXECUTION_ID=exec-test',
        'OPENCLAW_SHELL=exec'])) + " /bin/sh -c " + shlex.quote(payload)
    visible = policy_ssh._collector_visible_launcher(wrapper, 'exec-test')
    assert visible != wrapper
    original, corrected = [subprocess.run(['/bin/sh', '-c', script], input='input\n',
        capture_output=True, text=True) for script in (wrapper, visible)]
    assert (original.returncode, original.stdout, original.stderr) == (
        corrected.returncode, corrected.stdout, corrected.stderr)
    assert corrected.returncode == 7


@pytest.mark.parametrize('command', [
    "env HOME=$HOME CLAWTUNE_EXECUTION_ID=exec-test /bin/sh -c 'echo ok'",
    "env IFS=x CLAWTUNE_EXECUTION_ID=exec-test /bin/sh -c 'echo ok'",
    "env -i CLAWTUNE_EXECUTION_ID=exec-test /bin/sh -c 'echo ok'",
    "env HOME=/tmp CLAWTUNE_EXECUTION_ID=other /bin/sh -c 'echo ok'",
    "env HOME=/tmp CLAWTUNE_EXECUTION_ID=exec-test /bin/sh -c 'echo ok'; echo after",
])
def test_visible_launcher_leaves_other_shell_programs_intact(command):
    assert policy_ssh._collector_visible_launcher(command, 'exec-test') == command


def test_replay_testbed_path_preserves_payload_and_other_launchers(monkeypatch):
    payload = 'cd /testbed && python3 -c \'print("📁")\''
    launcher = 'env PATH=/usr/bin:/bin CLAWTUNE_EXECUTION_ID=exec-test /bin/sh -c ' + shlex.quote(payload)
    for flag, prefix in [('0', ''), ('1', '/opt/conda/envs/testbed/bin:')]:
        monkeypatch.setenv('CLAWBOX_REPLAY_TESTBED', flag)
        visible = policy_ssh._collector_visible_launcher(launcher, 'exec-test')
        locale = ' LC_CTYPE=C.UTF-8' if flag == '1' else ''
        assert visible == f'export PATH={prefix}/usr/bin:/bin CLAWTUNE_EXECUTION_ID=exec-test{locale}\n{payload}'


@pytest.mark.parametrize('path', ['PATH=/opt/conda/envs/testbed/bin:/usr/bin ', ''])
def test_system_python_replay_keeps_install_and_explicit_test_command_intact(monkeypatch, path):
    payload = 'python3 -m pip install pytest && /usr/bin/python3 -m pytest -q'
    launcher = 'env ' + path + 'CLAWTUNE_EXECUTION_ID=exec-test /bin/sh -c ' + shlex.quote(payload)
    monkeypatch.setenv('CLAWBOX_REPLAY_TESTBED', '1')
    monkeypatch.setenv('CLAWBOX_REPLAY_SYSTEM_PATH', '/usr/bin:/bin')
    result = policy_ssh._collector_visible_launcher(launcher, 'exec-test')
    assignments, original = result.split('\n')
    assert 'PATH=/usr/bin:/bin' in assignments.split()
    assert 'conda' not in assignments and original == payload
    assert policy_ssh._collector_visible_launcher(launcher, 'other') == launcher


def test_cancellation_keeps_ssh_alive_until_remote_cleanup(monkeypatch):
    handlers = {}
    events = []

    def install(sig, handler):
        previous = handlers.get(sig)
        handlers[sig] = handler
        return previous

    monkeypatch.setattr(policy_ssh, '_wait_for_exit', lambda child, timeout: child.wait())

    class Child:
        def wait(self):
            handlers[policy_ssh.signal.SIGTERM](None, None)
            events.append("reaped")
            return 130

    def spawn(argv, **kwargs):
        assert kwargs["start_new_session"] is True
        return Child()

    def cancel(argv, **kwargs):
        assert argv[-1] == "__CLAWBOX_CANCEL__ exec-a"
        events.append("cancel sent")
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(policy_ssh.signal, "signal", install)
    monkeypatch.setattr(policy_ssh.subprocess, "Popen", spawn)
    monkeypatch.setattr(policy_ssh.subprocess, "run", cancel)
    assert policy_ssh._wait_for_ssh(["ssh", "target", "command"], "exec-a") == 130
    assert events == ["cancel sent", "reaped"]
    assert all(value is None for value in handlers.values())


def test_policy_does_not_complete_while_ssh_child_is_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAWBOX_REAL_SSH", "/fake/ssh")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_URL", "http://policy.test")
    monkeypatch.setenv("CLAWBOX_POLICY_CONTROL_TOKEN", "token")
    monkeypatch.setenv("CLAWBOX_POLICY_SESSION_ID", "session-a")
    monkeypatch.setenv("CLAWBOX_TOOL_SANDBOX_ID", "tool-a")
    monkeypatch.setenv("CLAWBOX_SSH_HOST_KEY_ALIAS", "clawbox-tool-tool-a")
    posted: list[tuple[str, dict]] = []
    child_started = threading.Event()
    release_child = threading.Event()

    def post(path: str, body: dict, *, attempts: int) -> dict:
        posted.append((path, body))
        if path.endswith("/admit"):
            return {
                "decision": "ADMIT", "sandbox_id": "tool-a", "epoch": 10,
                "container_port": 2222, "host": "192.0.2.20", "port": 20020,
            }
        return {"status": "COMPLETED"}

    monkeypatch.setattr(policy_ssh, '_wait_for_exit', lambda child, timeout: child.wait())

    class Child:
        def wait(self) -> int:
            child_started.set()
            if not release_child.wait(timeout=2):
                raise AssertionError("test child was not released")
            return 0

    monkeypatch.setattr(policy_ssh, "_post", post)
    monkeypatch.setattr(policy_ssh.subprocess, "Popen", lambda _argv, **_kwargs: Child())
    monkeypatch.setattr(sys, "argv", ["clawbox-policy-ssh.py", *_argv()])

    result: list[int] = []
    thread = threading.Thread(target=lambda: result.append(policy_ssh.main()))
    thread.start()
    assert child_started.wait(timeout=2)
    time.sleep(0.02)
    assert [path for path, _body in posted] == ["/v1/tool/admit"]
    release_child.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert result == [0]
    assert [path for path, _body in posted] == ["/v1/tool/admit", "/v1/tool/complete"]
    completion = posted[-1][1]
    assert completion["ssh_reaped_at"] <= completion["execution_completed_at"]

def test_frozen_p50_manifest_overrides_runtime_envelope(monkeypatch):
    for key, value in {'CLAWBOX_REAL_SSH': '/fake/ssh', 'CLAWBOX_POLICY_CONTROL_URL': 'http://policy.test',
        'CLAWBOX_POLICY_CONTROL_AUTH': 'token', 'CLAWBOX_POLICY_SESSION_ID': 'session-a',
        'CLAWBOX_TOOL_SANDBOX_ID': 'tool-a', 'CLAWBOX_SSH_HOST_KEY_ALIAS': 'clawbox-tool-tool-a'}.items():
        monkeypatch.setenv(key, value)
    frozen = {'prediction_source': 'frozen_clawbox_p50', 'raw_command_sha256': 'identity'}
    monkeypatch.setattr(policy_ssh, '_prediction', lambda _: frozen)
    posted = []
    def post(path, body, **kwargs):
        posted.append(body)
        return {'decision': 'ADMIT', 'sandbox_id': 'tool-a', 'epoch': 1,
                'container_port': 2222, 'host': '192.0.2.20', 'port': 20020}
    monkeypatch.setattr(policy_ssh, '_post', post)
    monkeypatch.setattr(policy_ssh, '_wait_for_exit', lambda child, timeout: child.wait())

    class Child:
        def wait(self): return 0
    monkeypatch.setattr(policy_ssh.subprocess, 'Popen', lambda *a, **k: Child())
    header = {'v': 1, 'execution_id': 'exec-a', 'tool_name': 'exec',
              'call_prediction': {'schema_version': 'call_load.v2', 'targets': {}}}
    argv = _argv()
    argv[-1] = policy_ssh.PREFIX + 'b64:' + base64.urlsafe_b64encode(json.dumps(header).encode()).decode().rstrip('=') + '\nprintf /run/identity'
    monkeypatch.setattr(sys, 'argv', ['clawbox-policy-ssh.py', *argv])
    assert policy_ssh.main() == 0
    assert posted[0]['prediction'] == frozen
