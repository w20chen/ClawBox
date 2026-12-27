#!/usr/bin/env python3
"""Verify one Runtime + Tool CubeSandbox pair through native SSH.

This is a Cube-only boundary smoke. It uses the host policy control listener
for metadata admission while SSH carries commands and stdio directly to the
Tool VM. No WorkerBridge, NodePort, or HTTP command dispatcher is involved.
"""
from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
import re
import shlex
import sys
import time
import uuid
from pathlib import Path

from cubesandbox import NEVER_TIMEOUT, Sandbox, Template

from clawbox.cube import CubeCommandExecutor, CubeSandboxClient
from clawbox.cube.api_retry import read_with_backoff
from clawbox.experiments.openclaw_driver import (
    NativeSSHConfig,
    native_ssh_host_key_alias,
    native_ssh_route,
    native_tool_bridge_setup_command,
    split_native_ssh_target,
)
from clawbox.experiments.policy_control import PolicyControlServer
from clawbox.experiments.native_artifacts import _validate_clause
from clawbox.experiments.ssh_credentials import generate_ssh_credentials
from clawbox.experiments.spec import ToolRuntimeOverlaySpec
from clawbox.experiments.worker import _install_tool_runtime_overlay


ARTIFACT_ROOT = "/var/lib/clawtune/artifacts/tool-resource/"
BRIDGE_LOG = "/var/lib/clawtune/artifacts/tool-bridge.jsonl"
ENVELOPE = "__CBX_EXEC_1__"


def listed(sandbox_id: str) -> dict | None:
    return next(
        (
            item
            for item in read_with_backoff(Sandbox.list_v2, label="Sandbox.list_v2")
            if str(item.get("sandboxID") or item.get("sandbox_id")) == sandbox_id
        ),
        None,
    )


def state(sandbox_id: str) -> str:
    return str((listed(sandbox_id) or {}).get("state", "")).lower()


def require_state(sandbox_id: str, expected: str, label: str) -> None:
    actual = state(sandbox_id)
    if actual != expected:
        raise AssertionError(f"{label} is {actual!r}, expected {expected!r}")


def endpoint_route(endpoint, epoch: int = 1):
    route = native_ssh_route(endpoint, epoch=epoch)
    if route.container_port != 2222:
        raise AssertionError(
            f"CubeSandbox TCP endpoint is not the Tool SSH port: {route.container_port}"
        )
    return route


def endpoint_host(endpoint) -> str:
    """Extract the destination host from CubeSandbox's semantic TCP address."""
    host = endpoint_route(endpoint).host
    try:
        ipaddress.ip_address(host)
    except ValueError as exc:
        raise AssertionError(f"CubeSandbox TCP endpoint host is not an IP: {host!r}") from exc
    return host


def endpoint_ssh(endpoint, credentials) -> NativeSSHConfig:
    route = endpoint_route(endpoint)
    return NativeSSHConfig(
        target=route.target,
        identity_private_key=credentials.client_private,
        host_public_key=credentials.host_public,
        sandbox_id=route.sandbox_id,
        host_key_alias=native_ssh_host_key_alias(route.sandbox_id),
    )


def endpoint_record(endpoint) -> dict[str, object]:
    return {
        "sandbox_id": endpoint.sandbox_id,
        "container_port": endpoint.container_port,
        "address": endpoint.address,
    }


def run(runtime, command: str, *, timeout: float = 45):
    result = runtime.commands.run(command, timeout=timeout, cwd="/workspace")
    if result.exit_code != 0:
        raise RuntimeError(
            f"Runtime command failed with exit {result.exit_code}: {result.stderr[-2000:]}"
        )
    return result


def ssh_args(ssh: NativeSSHConfig, identity: str, known_hosts: str,
             executable: str = "/usr/bin/ssh") -> list[str]:
    user, host, port = split_native_ssh_target(ssh.target)
    host_argument = f"[{host}]" if ":" in host else host
    return [
        executable, "-i", identity,
        "-o", f"UserKnownHostsFile={known_hosts}",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostkeys=no",
        "-o", f"HostKeyAlias={ssh.host_key_alias}",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "-p", str(port), f"{user}@{host_argument}",
    ]


def setup_runtime_ssh(runtime, ssh: NativeSSHConfig, credentials,
                      session_id: str) -> tuple[str, str]:
    home = f"/state/clawbox-pair/{session_id}"
    identity = f"{home}/id_ed25519"
    known_hosts = f"{home}/known_hosts"
    known_host = f"{ssh.host_key_alias} {credentials.host_public}\n"
    command = f"mkdir -p {shlex.quote(home)}; "
    for path, value in ((identity, credentials.client_private),
                        (known_hosts, known_host)):
        encoded = base64.b64encode(value.encode()).decode()
        command += f"printf %s {shlex.quote(encoded)} | base64 -d > {shlex.quote(path)}; "
    command += f"chmod 600 {shlex.quote(identity)} {shlex.quote(known_hosts)}"
    run(runtime, command)
    return identity, known_hosts


def direct_ssh_probe(runtime, ssh: NativeSSHConfig, identity: str,
                     known_hosts: str, remote_command: str = "true") -> dict:
    command = shlex.join([*ssh_args(ssh, identity, known_hosts), remote_command])
    started = time.monotonic()
    result = run(runtime, command, timeout=45)
    return {"target": ssh.target, "seconds": time.monotonic() - started,
            "exit_code": result.exit_code, "stdout": result.stdout,
            "stderr": result.stderr}


def failed_ssh_probe(runtime, ssh: NativeSSHConfig, identity: str,
                     known_hosts: str, remote_command: str) -> dict:
    command = shlex.join([*ssh_args(ssh, identity, known_hosts), remote_command])
    started = time.monotonic()
    result = runtime.commands.run(command, timeout=45, cwd="/workspace")
    return {"target": ssh.target, "seconds": time.monotonic() - started,
            "exit_code": result.exit_code, "stdout": result.stdout,
            "stderr": result.stderr}


def ssh_config_dump(runtime, ssh: NativeSSHConfig, identity: str,
                    known_hosts: str) -> dict[str, object]:
    """Inspect the effective OpenSSH policy without opening a connection."""
    args = ssh_args(ssh, identity, known_hosts)
    args.insert(1, "-G")
    command = shlex.join(args)
    result = run(runtime, command, timeout=30)
    rendered = result.stdout.lower()
    if "stricthostkeychecking yes" not in rendered and \
            "stricthostkeychecking true" not in rendered:
        raise AssertionError("ssh -G did not retain strict host-key checking")
    if f"hostkeyalias {ssh.host_key_alias.lower()}" not in rendered:
        raise AssertionError("ssh -G did not retain the stable Tool host-key alias")
    if f"userknownhostsfile {known_hosts.lower()}" not in rendered:
        raise AssertionError("ssh -G did not retain the dedicated known_hosts file")
    return {"target": ssh.target, "output": result.stdout}


def policy_ssh_call(runtime, ssh: NativeSSHConfig, identity: str, known_hosts: str,
                    session, execution_id: str, remote_command: str, *, cancel: bool = False,
                    workdir: bool = False):
    fields = {"v": 1, "execution_id": execution_id, "tool_name": "exec"}
    if workdir:
        fields["profile_command_b64"] = base64.urlsafe_b64encode(remote_command.encode()).decode()
        remote_command = "cd /workspace && " + remote_command
    metadata = json.dumps(fields, separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(metadata).decode().rstrip("=")
    envelope = ENVELOPE + "b64:" + encoded + "\n" + remote_command
    command = (
        "export "
        f"CLAWBOX_POLICY_CONTROL_URL={shlex.quote(session.url)} "
        f"CLAWBOX_POLICY_CONTROL_TOKEN={shlex.quote(session.token)} "
        f"CLAWBOX_POLICY_SESSION_ID={shlex.quote(session.session_id)} "
        f"CLAWBOX_TOOL_SANDBOX_ID={shlex.quote(ssh.sandbox_id)} "
        f"CLAWBOX_SSH_HOST_KEY_ALIAS={shlex.quote(ssh.host_key_alias)} "
        "CLAWBOX_POLICY_REQUIRE_ENVELOPE=1; "
        + shlex.join([*ssh_args(ssh, identity, known_hosts, "/usr/local/bin/ssh"), envelope])
    )
    if cancel:
        # Match OpenClaw's process-group termination of a background exec.
        command = (
            f"setsid /bin/sh -c {shlex.quote(command)} & child=$!; "
            "sleep 3; kill -TERM -- -$child; wait $child"
        )
    return runtime.commands.run(command, timeout=45, cwd="/workspace")


def unwrapped_ssh_call(runtime, ssh: NativeSSHConfig, identity: str,
                       known_hosts: str, session):
    command = (
        "export "
        f"CLAWBOX_POLICY_CONTROL_URL={shlex.quote(session.url)} "
        f"CLAWBOX_POLICY_CONTROL_TOKEN={shlex.quote(session.token)} "
        f"CLAWBOX_POLICY_SESSION_ID={shlex.quote(session.session_id)} "
        f"CLAWBOX_TOOL_SANDBOX_ID={shlex.quote(ssh.sandbox_id)} "
        f"CLAWBOX_SSH_HOST_KEY_ALIAS={shlex.quote(ssh.host_key_alias)} "
        "CLAWBOX_POLICY_REQUIRE_ENVELOPE=1; "
        + shlex.join([*ssh_args(ssh, identity, known_hosts, "/usr/local/bin/ssh"),
                      "printf should-not-run"])
    )
    return runtime.commands.run(command, timeout=45, cwd="/workspace")


def read_jsonl(raw: str, label: str) -> list[dict]:
    records = []
    for line_number, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError(f"{label}:{line_number} is not an object")
        records.append(value)
    return records


def validate_tool_artifacts(tool, policy_session, expected_ids: set[str]) -> dict:
    bridge = read_jsonl(tool.files.read(BRIDGE_LOG), BRIDGE_LOG)
    agent_records = [
        item for item in bridge if item.get("execution_source") == "runtime-envelope"
    ]
    by_id: dict[str, list[dict]] = {}
    for item in agent_records:
        by_id.setdefault(str(item.get("execution_id") or ""), []).append(item)
    if set(by_id) != expected_ids:
        raise AssertionError(
            f"Tool bridge IDs differ: expected={sorted(expected_ids)} "
            f"actual={sorted(by_id)}"
        )
    if any(len(items) != 1 for items in by_id.values()):
        raise AssertionError("Tool bridge contains duplicate runtime-envelope execution IDs")
    eligibility: dict[str, dict[str, bool]] = {}
    for execution_id in sorted(expected_ids):
        record = by_id[execution_id][0]
        if record.get("telemetry_state") != "complete":
            raise AssertionError(
                f"{execution_id}: incomplete Tool telemetry: "
                f"{json.dumps(record, sort_keys=True)}"
            )
        if record.get("telemetry_cleanup") != "ok":
            raise AssertionError(f"{execution_id}: Tool telemetry cleanup failed")
        if int(record.get("telemetry_loss_total") or 0) != 0:
            raise AssertionError(f"{execution_id}: Tool telemetry loss is non-zero")
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", execution_id)
        cgroup = json.loads(tool.files.read(f"{ARTIFACT_ROOT}cgroup-resource-{safe_id}.json"))
        if cgroup.get("execution_id") != execution_id or cgroup.get("source") != "cgroup-v2":
            raise AssertionError(f"{execution_id}: invalid cgroup identity/source: {cgroup}")
        if cgroup.get("sampling_quality") != "valid":
            raise AssertionError(f"{execution_id}: invalid cgroup sampling")
        artifact_path = str(record.get("telemetry_artifact") or "")
        if not artifact_path.startswith(ARTIFACT_ROOT):
            raise AssertionError(f"{execution_id}: unsafe telemetry path")
        telemetry = json.loads(tool.files.read(artifact_path))
        if record.get("telemetry_collection_validity") != "valid":
            raise AssertionError(
                f"{execution_id}: invalid Tool telemetry collection: "
                f"record={json.dumps(record, sort_keys=True)} "
                f"artifact={json.dumps(telemetry, sort_keys=True)}"
            )
        _validate_clause(telemetry, execution_id)
        calls = telemetry.get("calls") or []
        if len(calls) != 1 or calls[0].get("tool_call_id") != execution_id:
            raise AssertionError(f"{execution_id}: invalid telemetry call identity")
        eligibility[execution_id] = {
            "bridge": record.get("telemetry_eligible_for_kb") is True,
            "clause": calls[0].get("eligible_for_kb") is True,
        }
    policy_records = policy_session.records()
    if {item["request"]["execution_id"] for item in policy_records} != expected_ids:
        raise AssertionError("policy and expected execution IDs differ")
    if any(item["completion"] is None for item in policy_records):
        raise AssertionError("policy contains an incomplete execution")
    return {
        "exact_id_join_rate": 1.0,
        "execution_ids": sorted(expected_ids),
        "bridge_runtime_envelope_records": len(agent_records),
        "telemetry_loss_total": 0,
        "collector_timings": {
            execution_id: by_id[execution_id][0].get("collector_timings") or {}
            for execution_id in sorted(expected_ids)
        },
        "eligible_for_kb": eligibility,
        "duplicate_tool_execution_count": 0,
    }


def check_wrapped_curl(tool, execute, signals):
    """Use a guest-local transfer and an executable with a missing interpreter."""
    server = """
from http.server import HTTPServer, BaseHTTPRequestHandler
import time
class Download(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', '1048576')
        self.end_headers()
        for _ in range(32):
            self.wfile.write(b'x' * 32768)
            time.sleep(.15)
with HTTPServer(('127.0.0.1', 0), Download) as http:
    http.timeout = 30
    print(http.server_port, flush=True)
    http.handle_request()
"""
    directory = "/tmp/clawbox-progress-qualification"
    setup = tool.commands.run(
        f"set -eu; cd {directory}; command -v curl >/dev/null; "
        "printf '#!/nonexistent-clawbox-interpreter\\n' > curl; chmod +x curl; "
        f"python3 -c {shlex.quote(server)} > port 2> server.log </dev/null & "
        "for i in $(seq 1 100); do if test -s port; then cat port; exit 0; fi; sleep .05; done; exit 1",
        timeout=10, cwd="/workspace",
    )
    if setup.exit_code or not setup.stdout.strip().isdigit():
        raise AssertionError(f"curl fixture setup failed: {setup.stderr}")
    url = f"http://127.0.0.1:{int(setup.stdout)}/payload"
    key, result = execute(f"curl -q --noproxy '*' -o /dev/null {url}")
    updates = [row["payload"]["remaining_duration_ms"] for row in signals
               if row["identity"]["execution_id"] == key and row["type"] == "execution.progress"
               and row["payload"]["remaining_source"] == "curl.time_left"]
    if result.exit_code or not updates or min(updates) <= 0:
        received = [row['payload'] for row in signals if row['identity']['execution_id'] == key]
        raise AssertionError(f"wrapped curl failed: {result.exit_code}, signals={received}, "
                             f"stdout={result.stdout[-1500:]!r}, stderr={result.stderr[-500:]!r}")
    failed_id, failed = execute(f"{directory}/curl {url}")
    telemetry = json.loads(tool.files.read(ARTIFACT_ROOT + f"clause-telemetry-{failed_id}.json"))
    call, = telemetry["calls"]
    attempts = [attempt for item in call.get("no_runtime_exec", [])
                if item["status"]["state"] == "exec_failed"
                for attempt in item["provenance"]["failed_exec_attempts"]]
    if failed.exit_code != 127 or not attempts or not call["eligible_for_kb"]:
        raise AssertionError(f"missing failed exec evidence: {failed.exit_code}, {call.get('no_runtime_exec')}")
    return {"remaining_ms": updates, "failed_exit": failed.exit_code,
            "failed_exec_attempts": len(attempts), "failed_call_eligible": True}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-template", required=True)
    parser.add_argument("--tool-template", required=True)
    parser.add_argument("--node", required=True)
    parser.add_argument(
        "--control-host", default=os.environ.get("CLAWBOX_CONTROL_HOST", ""),
        help="host IP reachable from Runtime for the metadata-only policy listener",
    )
    parser.add_argument("--policy-port", type=int,
                        default=int(os.environ.get("CLAWBOX_POLICY_PORT", "18080")))
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--cancel-probe", action="store_true",
                        help="Also verify cancellation and telemetry after process-group termination")
    parser.add_argument("--tool-progress-probe", action="store_true",
                        help="Verify pytest, wrapped curl progress and failed exec evidence in the Tool VM")
    parser.add_argument("--tool-runtime-overlay", type=Path)
    parser.add_argument("--tool-runtime-overlay-sha256")
    args = parser.parse_args()
    if bool(args.tool_runtime_overlay) != bool(args.tool_runtime_overlay_sha256):
        parser.error(
            "--tool-runtime-overlay and --tool-runtime-overlay-sha256 are required together"
        )
    if not args.control_host:
        parser.error("--control-host or CLAWBOX_CONTROL_HOST is required")
    owner = f"pair-smoke-{uuid.uuid4().hex}"
    session_id = f"{owner}-session"
    credentials = generate_ssh_credentials()
    cube = CubeSandboxClient(sandbox_class=Sandbox)
    runtime = None
    tool = None
    policy_session = None
    expected_ids: set[str] = set()
    restore_count = 0
    restore_seconds: list[float] = []
    admission_routes: list[dict[str, object]] = []
    tool_holder: dict[str, object] = {}
    timings: dict[str, float] = {}
    overlay_evidence = None
    try:
        for template_id in (args.runtime_template, args.tool_template):
            status = str(Template.get(template_id).status).lower()
            if status not in {"ready", "succeeded"}:
                raise RuntimeError(f"template {template_id} is not ready: {status}")
        started = time.monotonic()
        tool = Sandbox.create(
            template=args.tool_template, timeout=NEVER_TIMEOUT,
            lifecycle={"on_timeout": "kill", "auto_resume": False},
            metadata={"clawbox.owner": owner, "clawbox.role": "tool"},
            distribution_scope=[args.node],
            env_vars={
                "CLAWBOX_VM_ROLE": "tool", "TOOL_BRIDGE_LOG_PATH": BRIDGE_LOG,
                "TOOL_BRIDGE_WORKDIR": "/workspace", "TOOL_MAX_CONCURRENCY": "1",
                # This diagnostic reads clause artifacts; normal runs may omit them.
                "CLAWBOX_RETAIN_CLAUSE_TELEMETRY": "1",
                "CLAWBOX_TOOL_HOST_KEY_B64": base64.b64encode(
                    credentials.host_private.encode()).decode(),
                "CLAWBOX_TOOL_AUTHORIZED_KEY_B64": base64.b64encode(
                    (credentials.client_public + "\n").encode()).decode(),
                "TASK_ID": owner, "CELL_ID": "pair-smoke",
                "CLAWBOX_REPOSITORY": "clawbox/pair-smoke",
            },
        )
        timings["tool_create_seconds"] = time.monotonic() - started
        tool_holder["sandbox"] = tool
        tool_id = tool.sandbox_id
        if args.tool_runtime_overlay is not None:
            overlay = ToolRuntimeOverlaySpec(
                path=args.tool_runtime_overlay.as_posix(),
                sha256=args.tool_runtime_overlay_sha256,
            )
            overlay_evidence = _install_tool_runtime_overlay(
                cube, tool, CubeCommandExecutor(cube, lambda: tool, cwd="/workspace"),
                overlay, emit=lambda _event: None, session_id=session_id,
                bridge_options=dict(require_tool_progress_signals=args.tool_progress_probe),
            )
        if not overlay_evidence or not overlay_evidence['skipped_exact_match']:
            setup_result = tool.commands.run(
                native_tool_bridge_setup_command(
                    restart=args.tool_runtime_overlay is not None,
                    require_tool_progress_signals=args.tool_progress_probe,
                ), timeout=30, cwd="/workspace",
            )
            if setup_result.exit_code != 0:
                raise RuntimeError(
                    "Tool setup could not start native SSH bridge: "
                    + setup_result.stderr[-1000:]
                )
        marker = "/run/clawbox-ssh/clawbox-tool-sandbox-id"
        marker_result = tool.commands.run(
            f"printf %s {shlex.quote(tool_id)} > {marker}",
            timeout=30, cwd="/workspace",
        )
        if marker_result.exit_code != 0:
            raise RuntimeError("Tool identity marker setup failed")
        endpoint_before = cube.get_tcp_endpoint(tool, 2222)
        endpoint_host_value = endpoint_host(endpoint_before)
        runtime_allow_out = []
        for value in (args.control_host, endpoint_host_value):
            try:
                address = ipaddress.ip_address(value)
            except ValueError as exc:
                raise AssertionError(f"expected an IP address, got {value!r}") from exc
            runtime_allow_out.append(
                f"{address}/{32 if address.version == 4 else 128}"
            )
        runtime_allow_out = list(dict.fromkeys(runtime_allow_out))

        started = time.monotonic()
        runtime = Sandbox.create(
            template=args.runtime_template, timeout=NEVER_TIMEOUT,
            lifecycle={"on_timeout": "kill", "auto_resume": False},
            metadata={"clawbox.owner": owner, "clawbox.role": "runtime"},
            distribution_scope=[args.node], env_vars={"CLAWBOX_VM_ROLE": "runtime"},
            network={"allow_out": runtime_allow_out, "deny_out": ["0.0.0.0/0"]},
        )
        timings["runtime_create_seconds"] = time.monotonic() - started
        # Use the current launcher, just as the experiment driver does.
        launcher = (Path(__file__).parent / "clawbox-policy-ssh.py").read_text(encoding="utf-8").encode("utf-8")
        encoded_launcher = base64.b64encode(launcher).decode()
        run(runtime, f"printf %s {encoded_launcher} | base64 -d > /usr/local/bin/ssh; "
                     "chmod +x /usr/local/bin/ssh")
        ssh = endpoint_ssh(endpoint_before, credentials)
        initial_ssh = ssh
        identity, known_hosts = setup_runtime_ssh(runtime, ssh, credentials, session_id)
        ssh_policy_before = ssh_config_dump(runtime, ssh, identity, known_hosts)
        probe = direct_ssh_probe(runtime, ssh, identity, known_hosts, f"cat {marker}")
        if probe["stdout"].strip() != tool_id:
            raise AssertionError(
                f"initial native SSH reached the wrong Tool: expected={tool_id!r} "
                f"actual={probe['stdout']!r}"
            )

        server = PolicyControlServer(
            advertise_host=args.control_host, advertised_port=args.policy_port,
            bind_host="0.0.0.0", bind_port=args.policy_port,
        )
        if args.policy_port == 0:
            server.advertised_port = server.actual_port
        with server:
            progress_signals: list[dict] = []
            progress_adapters: dict[str, str] = {}

            def admit(request: dict) -> dict:
                nonlocal restore_count
                current_tool = tool_holder["sandbox"]
                if state(current_tool.sandbox_id) == "paused":
                    started_restore = time.monotonic()
                    current_tool = cube.connect_sandbox(current_tool.sandbox_id)
                    tool_holder["sandbox"] = current_tool
                    restore_seconds.append(time.monotonic() - started_restore)
                    restore_count += 1
                route = endpoint_route(
                    cube.get_tcp_endpoint(current_tool, 2222),
                    epoch=len(admission_routes) + 1,
                )
                if route.sandbox_id != tool_id:
                    raise AssertionError(
                        f"admission route reached wrong Tool: {route.sandbox_id!r}"
                    )
                rendered = {
                    "sandbox_id": route.sandbox_id, "epoch": route.epoch,
                    "container_port": route.container_port,
                    "host": route.host, "port": route.port,
                }
                admission_routes.append(rendered)
                adapter = progress_adapters.get(request.get("execution_id"))
                return {
                    "decision": "ADMIT", "restore_count": restore_count, **rendered,
                    "notify_execution_start": bool(adapter),
                    "signal_progress": bool(adapter),
                    "progress_adapter": adapter,
                    "progress_timeout_seconds": 1.0,
                }

            def complete(_request: dict) -> dict:
                return {"status": "COMPLETED"}

            policy_session = server.register(
                session_id, admit=admit, complete=complete,
                start=lambda _request: None, signal=progress_signals.append,
            )
            before_id = f"{session_id}-before-{uuid.uuid4().hex}"
            after_id = f"{session_id}-after-{uuid.uuid4().hex}"
            expected_ids.add(before_id)
            result = policy_ssh_call(
                runtime, initial_ssh, identity, known_hosts, policy_session, before_id,
                f"cat {marker}",
            )
            if result.exit_code != 0 or result.stdout.strip() != tool_id:
                raise AssertionError(f"native SSH reached the wrong Tool before pause: {result}")
            progress_validation = None
            progress_id = None
            if args.tool_progress_probe:
                test_source = (
                    "import time, pytest\n"
                    "@pytest.mark.parametrize('i', range(94))\n"
                    "def test_excluded(i): assert False\n"
                    "def test_01(): time.sleep(0.7)\n"
                    "def test_02(): time.sleep(0.7)\n"
                    "def test_03(): time.sleep(0.7)\n"
                    "def test_04(): time.sleep(0.7)\n"
                    "def test_05(): time.sleep(0.7)\n"
                    "def test_06(): time.sleep(0.7)\n"
                )
                encoded_test = base64.b64encode(test_source.encode()).decode()
                created = tool.commands.run(
                    "mkdir -p /tmp/clawbox-progress-qualification; "
                    f"printf %s {shlex.quote(encoded_test)} | base64 -d > "
                    "/tmp/clawbox-progress-qualification/test_progress.py",
                    timeout=30, cwd="/workspace",
                )
                if created.exit_code != 0:
                    raise AssertionError(f"progress probe setup failed: {created.stderr}")
                progress_command = (
                    "/opt/conda/envs/testbed/bin/python -m pytest "
                    "/tmp/clawbox-progress-qualification/test_progress.py -vv -s "
                    "-o console_output_style=classic -k 'not excluded'"
                )
                progress_baseline_id = "exec-progress-baseline-" + uuid.uuid4().hex
                expected_ids.add(progress_baseline_id)
                baseline_started = time.monotonic()
                baseline_result = policy_ssh_call(
                    runtime, initial_ssh, identity, known_hosts, policy_session,
                    progress_baseline_id, progress_command,
                )
                baseline_seconds = time.monotonic() - baseline_started
                if baseline_result.exit_code != 0:
                    raise AssertionError(
                        f"pytest progress baseline failed: {baseline_result.stderr}"
                    )
                progress_id = "exec-progress-" + uuid.uuid4().hex
                progress_adapters[progress_id] = "PytestProgress"
                expected_ids.add(progress_id)
                supervised_started = time.monotonic()
                result = policy_ssh_call(
                    runtime, initial_ssh, identity, known_hosts, policy_session,
                    progress_id, progress_command,
                )
                supervised_seconds = time.monotonic() - supervised_started
                if result.exit_code != 0:
                    raise AssertionError(f"pytest progress probe failed: {result.stderr}")
                matching = [row for row in progress_signals
                            if (row.get("identity") or {}).get("execution_id") == progress_id]
                progress_rows = [row for row in matching if row.get("type") == "execution.progress"]
                if not matching or matching[0].get("type") != "execution.started":
                    raise AssertionError(f"progress probe lacks execution.started: {matching}")
                if len(progress_rows) < 2:
                    raise AssertionError(
                        "progress probe produced fewer than two revisions: "
                        f"signals={matching} stdout={result.stdout!r} stderr={result.stderr!r}"
                    )
                remainings = [row["payload"]["remaining_duration_ms"] for row in progress_rows]
                # With 0.7 s between outcomes, using all 100 tests instead of the
                # six selected tests would predict over a minute of work.
                if ("94 deselected" not in result.stdout or "6 passed" not in result.stdout
                        or any(row["payload"]["remaining_source"] != "pytest.completed_tests"
                        for row in progress_rows)
                        or not 0 < min(remainings) <= max(remainings) < 10000):
                    raise AssertionError(f"invalid selected-test progress: {remainings}")
                overhead_seconds = supervised_seconds - baseline_seconds
                overhead_fraction = overhead_seconds / baseline_seconds
                if overhead_seconds > max(.1, baseline_seconds * .05):
                    raise AssertionError(
                        "progress supervision overhead exceeds qualification bound: "
                        f"baseline={baseline_seconds:.6f}s supervised={supervised_seconds:.6f}s"
                    )
                progress_validation = {
                    "adapter": "PytestProgress", "started": 1,
                    "collected": 100, "selected": 6,
                    "progress_updates": len(progress_rows),
                    "remaining_ms_first": remainings[0],
                    "remaining_ms_last": remainings[-1],
                    "positive_remaining": True,
                    "overhead_screen": {
                        "baseline_seconds": baseline_seconds,
                        "supervised_seconds": supervised_seconds,
                        "overhead_seconds": overhead_seconds,
                        "overhead_fraction": overhead_fraction,
                        "single_measurement_each": True,
                        "acceptance": "delta <= max(0.1 seconds, 5 percent)",
                    },
                }
                def run_curl(command):
                    key = "exec-curl-" + uuid.uuid4().hex
                    expected_ids.add(key)
                    progress_adapters[key] = "CurlProgress"
                    return key, policy_ssh_call(
                        runtime, initial_ssh, identity, known_hosts, policy_session,
                        key, command, workdir=True,
                    )

                progress_validation["wrapped_curl"] = check_wrapped_curl(tool, run_curl, progress_signals)
            pre_pause_validation = validate_tool_artifacts(tool, policy_session, expected_ids)
            unwrapped = unwrapped_ssh_call(
                runtime, initial_ssh, identity, known_hosts, policy_session,
            )
            if unwrapped.exit_code != 125:
                raise AssertionError(f"unenveloped Agent operation was not rejected: {unwrapped}")

            started = time.monotonic()
            tool.pause(wait=True, timeout=90)
            timings["tool_pause_seconds"] = time.monotonic() - started
            require_state(tool_id, "paused", "Tool after checkpoint")
            require_state(runtime.sandbox_id, "running", "Runtime while Tool paused")
            # A paused sandbox has no live HostPort mapping.  CubeSandbox may
            # therefore withdraw the semantic endpoint entirely instead of
            # returning the last (now stale) address.  Record that withdrawal;
            # correctness is established below by proving that the endpoint
            # issued before pause can no longer execute against the Tool.
            try:
                paused_endpoint = cube.get_tcp_endpoint(tool, 2222)
            except RuntimeError as exc:
                paused_endpoint_record = {
                    "available": False,
                    "reason": str(exc),
                    "sandbox_id": tool_id,
                    "container_port": 2222,
                }
            else:
                if paused_endpoint.sandbox_id != tool_id:
                    raise AssertionError("paused endpoint identity changed")
                paused_endpoint_record = {
                    "available": True,
                    **endpoint_record(paused_endpoint),
                }
            stale_probe = failed_ssh_probe(
                runtime, initial_ssh, identity, known_hosts, f"cat {marker}",
            )
            if stale_probe["exit_code"] == 0:
                raise AssertionError(
                    "stale native SSH endpoint remained usable while Tool was paused: "
                    f"{stale_probe}"
                )

            started = time.monotonic()
            tool = cube.connect_sandbox(tool_id)
            tool_holder["sandbox"] = tool
            restore_seconds.append(time.monotonic() - started)
            restore_count += 1
            bridge_restart = tool.commands.run(
                native_tool_bridge_setup_command(restart=True),
                timeout=45, cwd="/workspace",
            )
            if bridge_restart.exit_code != 0:
                raise RuntimeError(
                    "Tool telemetry bridge did not recover after restore: "
                    + bridge_restart.stderr[-1000:]
                )
            endpoint_after = cube.get_tcp_endpoint(tool, 2222)
            if endpoint_after.sandbox_id != tool_id:
                raise AssertionError("resumed endpoint identity changed")
            ssh = endpoint_ssh(endpoint_after, credentials)
            resumed_probe = direct_ssh_probe(
                runtime, ssh, identity, known_hosts, f"cat {marker}",
            )
            ssh_policy_after = ssh_config_dump(runtime, ssh, identity, known_hosts)
            if resumed_probe["stdout"].strip() != tool_id:
                raise AssertionError(
                    f"resumed native SSH reached the wrong Tool: {resumed_probe}"
                )

            expected_ids.add(after_id)
            result = policy_ssh_call(
                runtime, initial_ssh, identity, known_hosts, policy_session, after_id,
                f"cat {marker}",
            )
            if result.exit_code != 0 or result.stdout.strip() != tool_id:
                raise AssertionError(f"native SSH reached the wrong Tool after restore: {result}")
            expected_routes = len(expected_ids)
            if len(admission_routes) != expected_routes:
                raise AssertionError(
                    f"expected {expected_routes} admission endpoint resolutions: "
                    f"{admission_routes}"
                )
            if any(route["sandbox_id"] != tool_id for route in admission_routes):
                raise AssertionError(f"admission endpoint identity mismatch: {admission_routes}")
            if int(admission_routes[-1]["epoch"]) <= int(admission_routes[0]["epoch"]):
                raise AssertionError(f"endpoint epoch did not advance after restore: {admission_routes}")
            timings["tool_restore_seconds"] = restore_seconds[-1]
            require_state(tool_id, "running", "Tool after demand restore")
            require_state(runtime.sandbox_id, "running", "Runtime after Tool restore")

            tool = tool_holder["sandbox"]
            resource_id = "exec-resource-" + uuid.uuid4().hex
            expected_ids.add(resource_id)
            program = (
                "import time; data=bytearray(64*1024*1024); "
                "data[::4096]=b'x'*(len(data)//4096); end=time.monotonic()+2\n"
                "while time.monotonic()<end: pass"
            )
            result = policy_ssh_call(
                runtime, initial_ssh, identity, known_hosts, policy_session,
                resource_id, "python3 -c " + shlex.quote(program),
            )
            if result.exit_code:
                raise AssertionError(f"resource probe failed: {result.stderr}")
            resource_artifact = json.loads(tool.files.read(
                ARTIFACT_ROOT + "clause-telemetry-" + resource_id + ".json"))
            resource_clauses = resource_artifact["calls"][0]["clauses"]
            if len(resource_clauses) != 1:
                raise AssertionError("resource probe must produce one observed Python clause")
            resource = resource_clauses[0]
            cpu_ns = resource.get("cpu_ns_cumulative")
            if not isinstance(cpu_ns, (int, float)) or not 0.5e9 < cpu_ns < 5e9:
                raise AssertionError(f"invalid two-second busy-loop CPU measurement: {cpu_ns}")
            peak_cpu = resource.get("peak_cpu_cores")
            peak_rss = resource.get("sampled_peak_rss_mb")
            if not isinstance(peak_cpu, (int, float)) or not 0.25 < peak_cpu < 2.5:
                raise AssertionError(f"invalid busy-loop eBPF CPU peak: {peak_cpu}")
            if not isinstance(peak_rss, (int, float)) or not 50 < peak_rss < 200:
                raise AssertionError(f"invalid 64 MiB allocation eBPF RSS peak: {peak_rss}")
            if args.cancel_probe:
                cancelled_id = "exec-cancel-" + uuid.uuid4().hex
                expected_ids.add(cancelled_id)
                result = policy_ssh_call(
                    runtime, initial_ssh, identity, known_hosts, policy_session,
                    cancelled_id, "sleep 30", cancel=True,
                )
                if not policy_session.close(timeout=15):
                    raise AssertionError("cancelled SSH did not report completion")
                completed = next(item for item in policy_session.records()
                                 if item["request"]["execution_id"] == cancelled_id)
                if completed["completion"]["exit_code"] != 130:
                    raise AssertionError(f"wrong cancellation completion: {completed}")
            validation = validate_tool_artifacts(tool, policy_session, expected_ids)
            if progress_validation is not None and progress_id is not None:
                analysis = validation["collector_timings"][progress_id]
                transparent = analysis.get("transparent_supervisor_mapping") or {}
                progress_validation["clause_mapping_seconds"] = transparent.get("seconds")
                if (not isinstance(progress_validation["clause_mapping_seconds"], (int, float))
                        or progress_validation["clause_mapping_seconds"] > .1):
                    raise AssertionError(
                        "transparent clause mapping exceeded 100 ms: "
                        f"{progress_validation['clause_mapping_seconds']!r}"
                    )
                eligibility = validation["eligible_for_kb"][progress_id]
                if eligibility != {"bridge": True, "clause": True}:
                    raise AssertionError(
                        "transparent progress call is not eligible for the online clause KB: "
                        f"{eligibility}"
                    )
                progress_validation["eligible_for_kb"] = True
            policy_json = json.dumps(server.requests, sort_keys=True)
            if any(secret in policy_json for secret in (tool_id, "should-not-run")):
                raise AssertionError("policy control records contain command/output data")
            if not policy_session.close(timeout=5):
                raise RuntimeError("policy session did not drain")
            policy_session = None
            payload = {
                "status": "PASS", "owner": owner,
                "runtime_id": runtime.sandbox_id, "tool_id": tool_id,
                "tcp_endpoint_before": endpoint_record(endpoint_before),
                "tcp_endpoint_paused": paused_endpoint_record,
                "tcp_endpoint_after": endpoint_record(endpoint_after),
                "admission_routes": admission_routes,
                "stale_endpoint_probe": stale_probe,
                "native_identity": {
                    "expected_tool_id": tool_id,
                    "before": probe["stdout"].strip(),
                    "after": resumed_probe["stdout"].strip(),
                },
                "policy_endpoint": server.url, "native_probe": probe,
                "ssh_config_before": ssh_policy_before,
                "ssh_config_after": ssh_policy_after,
                "restore_count": restore_count, "timings": timings,
                "tool_runtime_overlay": overlay_evidence,
                "telemetry": validation,
                "pre_pause_telemetry": pre_pause_validation,
                "exact_id_validation": True,
                "cancellation_verified": args.cancel_probe,
                "tool_progress": progress_validation,
                "ebpf_resource_probe": resource,
            }
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(payload, sort_keys=True) + "\n")
            print(json.dumps(payload, sort_keys=True))
            return 0
    finally:
        if policy_session is not None:
            try:
                policy_session.close(timeout=2)
            except Exception:
                pass
        cleanup_error: Exception | None = None
        for sandbox in (tool, runtime):
            if sandbox is None:
                continue
            try:
                read_with_backoff(lambda sandbox=sandbox: sandbox.kill(),
                                  label=f"kill {sandbox.sandbox_id}", attempts=4)
            except Exception as exc:
                cleanup_error = cleanup_error or exc
        try:
            remaining = read_with_backoff(Sandbox.list_v2, label="final owner audit")
            leaked = [
                item for item in remaining
                if (item.get("metadata") or {}).get("clawbox.owner") == owner
            ]
            if leaked:
                raise RuntimeError(f"pair smoke cleanup incomplete for owner {owner}: {leaked}")
        except Exception as exc:
            cleanup_error = cleanup_error or exc
        if cleanup_error is not None and sys.exc_info()[0] is None:
            raise cleanup_error


if __name__ == "__main__":
    raise SystemExit(main())
