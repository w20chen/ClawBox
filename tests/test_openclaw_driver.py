from __future__ import annotations


def test_async_kb_bootstrap_requires_explicit_bridge_capability():
    from clawbox.experiments.openclaw_driver import native_tool_bridge_setup_command
    command = native_tool_bridge_setup_command(kb_observation_mode='async')
    assert 'kb_async_ack' in command
    assert 'execution.kb_observation_mode=sync' in command
    assert 'kb_async_ack' not in native_tool_bridge_setup_command(kb_observation_mode='sync')


def test_tool_progress_signal_bridge_requires_new_supervisor_capability():
    from clawbox.experiments.openclaw_driver import native_tool_bridge_setup_command
    default = native_tool_bridge_setup_command()
    enabled = native_tool_bridge_setup_command(require_tool_progress_signals=True)
    assert 'tool_progress_signals' not in default
    assert 'tool_progress_signals' in enabled
    assert enabled.index('tool_progress_signals') < enabled.index('nohup env ')

import base64
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from clawbox.experiments.openclaw_driver import (
    NativeSSHConfig,
    NativeSSHRoute,
    RUNTIME_LOCAL_TOOLS,
    TOOL_VM_TOOLS,
    native_ssh_host_key_alias,
    openclaw_real_ssh_path,
    OPENCLAW_SSH_RUNTIME_ROOT,
    OPENCLAW_AUTH_PRELOAD,
    openclaw_auth_preload,
    native_tool_workspace_setup_command,
    native_ssh_route,
    native_ssh_target,
    native_tool_bridge_setup_command,
    openclaw_shared_ssh_runtime_directory,
    run_openclaw,
    replay_uses_background_execution,
    split_native_ssh_target,
    compact_policy_control_records,
)
from clawbox.common.execution import CommandResult
from clawbox.experiments.runtime_model_relay import RUNTIME_MODEL_RELAY_SCRIPT


@pytest.mark.parametrize("evidence", ["process", "explicit_background", "explicit_yield", "running_result", "synchronous", "api"])
def test_replay_preserves_recorded_background_semantics(evidence):
    call = {"function": {"name": "exec", "arguments": json.dumps({"command": "pip install pytest"})}}
    messages = [{"role": "tool", "content": "Successfully installed pytest\nExit code: 0"}]
    if evidence == "process":
        call["function"] = {"name": "process", "arguments": '{}'}
    if evidence == "explicit_background":
        call["function"]["arguments"] = json.dumps({"command": "sleep 30", "background": True})
    if evidence == "explicit_yield":
        call["function"]["arguments"] = json.dumps({"command": "sleep 30", "yieldMs": 1000})
    if evidence == "running_result":
        messages[0]["content"] = "Command still running (session warm-daisy, pid 20). Use process for follow-up."
    session = SimpleNamespace(gateway=SimpleNamespace(
        mode="api" if evidence == "api" else "replay",
        actions=[SimpleNamespace(output={"tool_calls": [call]}, input=messages)],
    ))
    assert replay_uses_background_execution(session) is (evidence != "synchronous")


def test_openclaw_shared_runtime_marker_matches_installed_backend() -> None:
    assert openclaw_shared_ssh_runtime_directory("/workspace/") == (
        "/workspace/openclaw-ssh-shared-8198076c"
    )
    assert OPENCLAW_SSH_RUNTIME_ROOT == "/workspace"
    assert native_tool_workspace_setup_command('/testbed').startswith(
        'set -eu; test -d /testbed; '
        'mkdir -p -- /testbed/openclaw-ssh-shared-8198076c'
    )
    assert native_tool_workspace_setup_command('/workspace').startswith(
        'set -eu; test -d /workspace; '
        'mkdir -p -- /workspace/openclaw-ssh-shared-8198076c'
    )
    assert '/workspace/repository/openclaw-ssh-shared-' in (
        native_tool_workspace_setup_command('/workspace/repository'))
    with pytest.raises(ValueError, match="absolute POSIX"):
        native_tool_workspace_setup_command('relative')
    assert openclaw_real_ssh_path("session-a") == (
        "/state/openclaw/session-a/bin/ssh.real"
    )


def test_tool_bootstrap_uses_the_same_python_hash_seed_for_record_and_replay():
    command = native_tool_bridge_setup_command()
    assert "export PYTHONHASHSEED=0" in command
    assert "/etc/profile.d/clawbox-experiment.sh" in command
    assert "PYTHONHASHSEED=0 " in command


def test_system_interpreter_selected_only_for_testbed_replay():
    with pytest.raises(ValueError, match='requires a recorded /testbed'):
        native_tool_bridge_setup_command(replay_system_python=True)
    for restart in (True, False):
        command = native_tool_bridge_setup_command(replay_testbed=True, restart=restart,
                                                   replay_system_python=True)
        assert 'test -x /usr/bin/python3' in command and 'export PATH=/usr/bin:' in command
        assert '/opt/conda/envs/testbed/bin' not in command
        if os.name == 'posix':
            subprocess.run(['/bin/sh', '-n', '-c', command], check=True)


@pytest.mark.skipif(os.name != 'posix', reason='Tool VM uses a POSIX login profile')
@pytest.mark.parametrize('replay,installed', [(False, True), (True, False), (True, True)])
def test_testbed_login_profile_preserves_the_replay_interpreter(tmp_path, replay, installed):
    command = native_tool_bridge_setup_command(replay_testbed=replay, restart=True)
    subprocess.run(['/bin/sh', '-n', '-c', command], check=True)
    root = tmp_path / 'bin'
    root.mkdir()
    if installed:
        (root / 'python3').symlink_to('/bin/true')
    output = tmp_path / 'profile'
    setup = command.split('mkdir -p /etc/profile.d; ', 1)[1].split('mkdir -p /run/clawbox-ssh;', 1)[0]
    setup = setup.replace('/etc/profile.d/clawbox-experiment.sh', str(output))
    setup = setup.replace('/opt/conda/envs/testbed/bin', str(root))
    login = tmp_path / 'bash_profile'
    setup = setup.replace('/root/.bash_profile', str(login))
    def configure():
        subprocess.run(['/bin/sh', '-ec', setup], check=True, env={'PATH': '/usr/bin:/bin'})
    configure()
    assert not login.exists()
    login.write_text('export PATH=/custom/bin\n')
    configure()
    assert login.read_text() == 'export PATH=/custom/bin\n'
    standard = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
    login.write_text('export PATH=' + standard + '\nexport KEEP_ME=yes')
    configure()
    configure()
    assert login.read_text().count('. ' + str(output)) == int(replay)
    # A second sourcing must not duplicate the testbed prefix.
    result = subprocess.check_output(
        ['/bin/sh', '-euc', '. "$1"; . "$1"; echo "$PYTHONHASHSEED $PATH"', 'sh', str(output)],
        text=True, env={'PATH': '/usr/bin:/bin'})
    prefix = f'{root}:' if replay and installed else ''
    assert result.strip() == f'0 {prefix}/usr/bin:/bin'
    nested = subprocess.check_output(
        ['/bin/sh', '-euc', '. "$1"; . "$2"; echo "$KEEP_ME $PATH"', 'sh', str(output), str(login)],
        text=True, env={'PATH': '/usr/bin:/bin'})
    assert nested.strip() == f'yes {prefix}{standard}'


@pytest.mark.parametrize('delay', [0, 1, 50])
@pytest.mark.parametrize('restart', [False, True])
def test_tool_bootstrap_passes_collector_delay_on_start_and_restart(delay, restart):
    command = native_tool_bridge_setup_command(
        guest_collector_drain_ms=delay, restart=restart,
    )
    launch = command[command.index('nohup env '):]
    assert f'CLAWBOX_GUEST_COLLECTOR_DRAIN_MS={delay} ' in launch
    assert launch.index('CLAWBOX_GUEST_COLLECTOR_DRAIN_MS=') < launch.index('/usr/local/bin/tool-bridge ')
    assert ('collector_drain_zero' in command) == (delay == 0)
    if delay == 0:
        assert command.index('collector_drain_zero') < command.index('nohup env ')


def test_tool_workspace_restores_recorded_conda_prefix_and_isolates_git_config():
    command = native_tool_workspace_setup_command("/testbed")
    assert "ln -s /opt/conda /opt/miniconda3" in command
    assert "/run/clawbox-replay.gitconfig" in command
    assert "user.name" in command and "user.email" in command
    assert "safe.directory" not in command


@pytest.mark.skipif(os.name != 'posix' or not shutil.which('git'), reason='requires POSIX Git')
def test_replay_git_identity_is_vm_local_and_preserves_image_values(tmp_path):
    image = tmp_path / 'original'
    config = tmp_path / 'replay'
    env = dict(PATH=os.environ['PATH'], HOME=str(tmp_path), GIT_CONFIG_NOSYSTEM='1',
               GIT_CONFIG_GLOBAL=str(image))
    command = native_tool_workspace_setup_command(str(tmp_path))
    setup = command[command.index('git_config='):].replace('/run/clawbox-replay.gitconfig', str(config))
    for original, name, email in [
        ('', 'committer.name=ClawBox Replay', 'committer.email=replay@clawbox.invalid'),
        ('[user]\n name = Image User\n', 'user.name=Image User', 'committer.email=replay@clawbox.invalid'),
        ('[user]\n name = Image User\n email = image@example.org\n[safe]\n directory = *\n',
         'user.name=Image User', 'user.email=image@example.org'),
    ]:
        image.write_text(original)
        subprocess.run(['/bin/sh', '-ec', setup], env=env, check=True)
        assert image.read_text() == original
        assert subprocess.check_output(['git', 'config', '--file', config, '--list'],
                                       env=env, text=True).splitlines() == [name, email]


def test_tool_bootstrap_honors_explicit_apt_cache_when_internet_is_enabled() -> None:
    default = native_tool_bridge_setup_command()
    assert "rm -f /etc/apt/apt.conf.d/01clawbox-package-cache" in default

    configured = native_tool_bridge_setup_command(
        apt_cache_proxy_url="http://193.124.7.2:3142",
    )
    assert 'Acquire::http::Proxy "http://193.124.7.2:3142";' in configured
    assert "rm -f /etc/apt/apt.conf.d/01clawbox-package-cache" not in configured
    assert "http_proxy=" not in configured
    assert "https_proxy=" not in configured


def test_tool_bootstrap_uses_explicit_caches_for_closed_network_vms() -> None:
    configured = native_tool_bridge_setup_command(
        apt_cache_proxy_url="http://193.124.7.2:3142",
        pypi_cache_index_url="http://193.124.7.2:3141/root/pypi/+simple/",
        allow_internet_access=False,
    )
    assert 'Acquire::http::Proxy "http://193.124.7.2:3142";' in configured
    assert "rm -f /etc/apt/apt.conf.d/01clawbox-package-cache" not in configured
    assert (
        "PIP_INDEX_URL=http://193.124.7.2:3141/root/pypi/+simple/"
        in configured
    )
    assert "PIP_TRUSTED_HOST=193.124.7.2" in configured


def test_tool_bridge_uses_official_pypi_when_internet_is_enabled() -> None:
    default = native_tool_bridge_setup_command()
    assert "PIP_INDEX_URL=https://pypi.org/simple" in default
    assert "PIP_TRUSTED_HOST=" not in default

    configured = native_tool_bridge_setup_command(
        pypi_cache_index_url="http://193.124.7.2:3141/root/pypi/+simple/",
    )
    assert "PIP_INDEX_URL=http://193.124.7.2:3141/root/pypi/+simple/" in configured
    assert "PIP_TRUSTED_HOST=193.124.7.2" in configured
    assert "http_proxy=" not in configured
    assert "https_proxy=" not in configured


class PolicySession:
    url = "http://192.0.2.10:18080"
    token = "policy-token"

    @staticmethod
    def records() -> list[dict]:
        return [{"request": {}, "admission": {}, "completion": {
            "execution_started_at": 10.0, "execution_completed_at": 10.25,
        }}]


def test_policy_archive_omits_repeated_command_and_prediction_payloads() -> None:
    prediction = {
        "raw_command_sha256": "a" * 64,
        "prediction_source": "runtime_clawtune_immutable_kb",
        "call_prediction": {"contexts": ["large"] * 100},
    }
    request = {
        "session_id": "session-a",
        "execution_id": "exec-a",
        "command_sha256": "a" * 64,
        "command": "python -m pytest " * 100,
        "prediction_receipt": "receipt-a",
        "prediction": prediction,
    }
    records = compact_policy_control_records([{
        "request": request,
        "admission": {"decision": "ADMIT"},
        "completion": {
            **request,
            "status": "COMPLETED",
            "execution_started_at": 1.0,
            "execution_completed_at": 2.0,
        },
        "timing": {"admission_service_seconds": 0.1},
    }])
    archived = records[0]
    for section in ("request", "completion"):
        assert "command" not in archived[section]
        assert "prediction" not in archived[section]
        assert archived[section]["command_bytes"] > 0
        assert len(archived[section]["prediction_sha256"]) == 64
        assert archived[section]["prediction_receipt"] == "receipt-a"
    assert archived["completion"]["execution_completed_at"] == 2.0


@pytest.mark.parametrize("auth_saved", [True, False])
@pytest.mark.parametrize("inherited_options", [None, "--no-warnings"])
@pytest.mark.parametrize("fast_module_resolution", [False, True])
def test_auth_preload_uses_exported_store_in_agent_process(
    tmp_path, auth_saved, inherited_options, fast_module_resolution,
):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed to execute the native agent preload")
    package = tmp_path / "node_modules" / "openclaw"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({
        "name": "openclaw", "type": "module",
        "exports": {"./plugin-sdk/provider-auth": "./provider-auth.mjs"},
    }))
    (package / "provider-auth.mjs").write_text("""
export async function upsertAuthProfileWithLock(value) {
  console.log(JSON.stringify({value, pid: process.pid,
    options: process.env.NODE_OPTIONS ?? null,
    helperEnvPresent: 'CLAWBOX_OPENCLAW_NODE_OPTIONS' in process.env}));
  return process.env.AUTH_SAVED === 'yes' ? {profiles: {}} : null;
}
""")
    agent = package / "openclaw.mjs"
    agent.write_text("console.log(JSON.stringify({agentPid: process.pid}));")
    preload = tmp_path / "auth.mjs"
    preload.write_text(openclaw_auth_preload(fast_module_resolution=fast_module_resolution))
    environment = dict(os.environ)
    environment.update({
        "NODE_OPTIONS": f'--import="{preload.as_uri()}"',
        "CLAWBOX_OPENCLAW_NODE_OPTIONS_SET": "x" if inherited_options is not None else "",
        "CLAWBOX_OPENCLAW_NODE_OPTIONS": inherited_options or "",
        "CLAWTUNE_RUNTIME_ID": "separate-session-b",
        "OPENCLAW_STATE_DIR": str(tmp_path / "session-b-state"),
        "AUTH_SAVED": "yes" if auth_saved else "no",
    })
    result = subprocess.run(
        [node, str(agent), "agent"], env=environment,
        capture_output=True, text=True, timeout=20,
    )
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert records[0]["value"] == {
        "profileId": "vllm:default",
        "credential": {"type": "api_key", "provider": "vllm",
                       "key": "clawtune-runtime.separate-session-b"},
        "agentDir": str(tmp_path / "session-b-state" / "agents" / "main" / "agent"),
    }
    assert records[0]["options"] == inherited_options
    assert records[0]["helperEnvPresent"] is False
    if auth_saved:
        assert result.returncode == 0, result.stderr
        assert records[1]["agentPid"] == records[0]["pid"]
    else:
        assert result.returncode != 0
        assert len(records) == 1
        assert "native session credential initialization failed" in result.stderr


@pytest.mark.parametrize("diagnostic_available", [True, False])
def test_sidecar_readiness_failure_preserves_log_and_original_error(
    monkeypatch, tmp_path, diagnostic_available,
):
    original = TimeoutError("sidecar startup deadline")

    class RuntimeExecutor:
        def execute(self, command, timeout):
            if "sidecar.pid" in command and "/health/ready" not in command:
                assert timeout == 310
            if "/health/ready" in command:
                assert timeout == 310
                loop = command[command.index('deadline=$(('):]
                result = subprocess.run(['sh', '-c', '''
                    ticks=0
                    date() { echo "$ticks"; }
                    sleep() { echo "$1"; ticks=$((ticks + 60)); }
                    curl() { return 1; }
                ''' + loop], capture_output=True, text=True, timeout=2)
                assert result.returncode == 1
                assert result.stdout.split() == ['0.025', '0.050', '0.100', '0.100', '0.100']
                raise original
            if "tail -c 65536" in command:
                if not diagnostic_available:
                    raise RuntimeError("guest unreachable")
                return CommandResult(0, "sidecar startup traceback\n", "", 0.01)
            return CommandResult(0, "", "", 0.01)

    monkeypatch.setenv("OPENCLAW_API_KEY", "secret")
    with pytest.raises(TimeoutError) as caught:
        run_openclaw(
            prompt="test", session_id="session-a",
            configuration={"base_url": "http://model.test/v1", "model": "test-model",
                           "runtime_startup_timeout_seconds": 300},
            ssh=NativeSSHConfig(target="executor@192.0.2.20:2222",
                identity_private_key="PRIVATE KEY\n", host_public_key="ssh-ed25519 AAAATEST",
                sandbox_id="tool-a", host_key_alias="clawbox-tool-tool-a"),
            policy_control=PolicySession(), runtime_executor=RuntimeExecutor(),
            output_dir=tmp_path, timeout_seconds=600,
        )
    assert caught.value is original
    directory = tmp_path / "openclaw/session-a"
    if diagnostic_available:
        assert (directory / "sidecar-startup.log").read_text() == "sidecar startup traceback\n"
    else:
        assert (directory / "sidecar-startup-unavailable.txt").read_text() == "guest unreachable"


def test_native_ssh_route_has_an_explicit_epoch_and_stable_tool_alias() -> None:
    route = NativeSSHRoute("tool-a", 2222, 7, "192.0.2.10", 20010)
    assert route.target == "executor@192.0.2.10:20010"
    assert native_ssh_host_key_alias("tool-a") == "clawbox-tool-tool-a"
    with pytest.raises(ValueError, match="epoch"):
        NativeSSHRoute("tool-a", 2222, 0, "192.0.2.10", 20010)


def test_native_ssh_route_requires_cube_mapped_port() -> None:
    with pytest.raises(ValueError, match="mapped port"):
        native_ssh_route(
            type("Endpoint", (), {
                "sandbox_id": "tool-a", "container_port": 2222,
                "address": "192.0.2.10",
            })(),
            epoch=1,
        )


@pytest.mark.parametrize("workspace", ["/workspace", "/testbed"])
@pytest.mark.parametrize("gateway_mode", [None, "api", "replay"])
@pytest.mark.parametrize("diagnostic_artifacts", [False, True])
@pytest.mark.parametrize('compile_cache', [None, True])
def test_openclaw_runner_uses_native_ssh_for_all_workspace_tools(
    monkeypatch, tmp_path: Path, gateway_mode, workspace, diagnostic_artifacts, compile_cache,
) -> None:
    commands = []
    startup_events = []
    startup_begins = []
    startup_waits = []

    class Gateway:
        url = "http://model.test/v1"
        gateway = SimpleNamespace(mode=gateway_mode, actions=[SimpleNamespace(output={}, input=[])])

        @staticmethod
        def records():
            return []

        @staticmethod
        def replay_completeness():
            return {"complete": True} if gateway_mode == "replay" else None

    class RuntimeExecutor:
        def execute(self, command, _timeout):
            commands.append(command)
            if " agent " in command:
                return CommandResult(
                    0, '{"meta":{"toolSummary":{"failures":0}}}\n', "", 0.1,
                )
            if "cat /state/openclaw/session-a/logs/sidecar.log" in command:
                return CommandResult(0, "sidecar evidence\n", "", 0.01)
            if "tar -cPzhf" in command:
                stream = io.BytesIO()
                with tarfile.open(fileobj=stream, mode="w:gz") as archive:
                    for name, content in (
                        ("/state/clawtune/session-a/traces/native/trace.jsonl",
                         b'{"trace":true}\n'),
                        ("/state/openclaw/session-a/logs/sidecar.log",
                         b'not json\n'
                         b'{"event":"host_kb_client_prediction","event_id":"e-1",'
                         b'"tool_call_id":"t-1","status":"ok","seconds":0.25,'
                         b'"http_seconds":0.2,"schema_seconds":0.001,'
                         b'"large_detail":"omitted"}\n'
                         b'{"event":"sidecar_http_timing","path":"/v1/decisions/tool",'
                         b'"seconds":0.3,"stages":[{"stage":"prediction",'
                         b'"seconds":0.25,"thread_cpu_seconds":0.01,"secret":"omitted"}]}\n'
                         b'{"event":"unrelated","payload":"omitted"}\n'),
                    ):
                        member = tarfile.TarInfo(name)
                        member.size = len(content)
                        archive.addfile(member, io.BytesIO(content))
                payload = base64.b64encode(stream.getvalue()).decode()
                return CommandResult(0, payload, "", 0.01)
            return CommandResult(0, "", "", 0.01)

    monkeypatch.setenv("OPENCLAW_API_KEY", "secret")
    system_python = gateway_mode == 'replay' and workspace == '/testbed' and diagnostic_artifacts
    result = run_openclaw(
        prompt="Create /workspace/result.txt", session_id="session-a",
        configuration={"base_url": "http://model.test/v1", "model": "test-model",
                       "openclaw_exec_yield_ms": 120000, "repository": "repo-a",
                       "replay_system_python": system_python,
                       "runtime_trace_flush_span_start": diagnostic_artifacts,
                       **({'clawtune_console_mode': 'verbose'} if diagnostic_artifacts else {}),
                       **({'runtime_node_compile_cache': compile_cache} if compile_cache is not None else {}),
                       "runtime_fast_module_resolution": not diagnostic_artifacts,
                       "runtime_workdir_validation": 'per_call' if diagnostic_artifacts else 'root_once',
                       "runtime_signal_validation": 'python' if diagnostic_artifacts else 'compiled'},
        ssh=NativeSSHConfig(
            target="executor@2222-tool.cube.local:2222",
            identity_private_key="PRIVATE KEY\n",
            host_public_key="ssh-ed25519 AAAATEST",
            sandbox_id="tool-a", host_key_alias="clawbox-tool-tool-a",
            workspace_root=workspace,
        ),
        policy_control=PolicySession(), runtime_executor=RuntimeExecutor(),
        output_dir=tmp_path, timeout_seconds=60,
        model_gateway=Gateway() if gateway_mode else None,
        startup_begin=lambda: startup_begins.append(len(commands)),
        startup_wait=lambda: startup_waits.append(len(commands)),
        startup_event=startup_events.append,
        diagnostic_artifacts=diagnostic_artifacts,
    )
    patch_command = next(command for command in commands if "set -eu; umask 077" in command)
    encoded = re.search(r"printf %s ([A-Za-z0-9+/=]+) \|", patch_command).group(1)
    config = json.loads(base64.b64decode(encoded))
    preloads = re.findall(r"printf %s ([A-Za-z0-9+/=]+) \|", patch_command)
    assert base64.b64decode(preloads[1]).decode() == openclaw_auth_preload(
        fast_module_resolution=not diagnostic_artifacts,
        workdir_validation='per_call' if diagnostic_artifacts else 'root_once',
    )
    assert result['runtime_workdir_validation'] == ('per_call' if diagnostic_artifacts else 'root_once')
    assert result['runtime_signal_validation'] == ('python' if diagnostic_artifacts else 'compiled')
    sandbox = config["agents"]["defaults"]["sandbox"]
    assert sandbox["backend"] == "ssh"
    assert sandbox["ssh"]["target"] == "executor@2222-tool.cube.local:2222"
    assert sandbox["ssh"]["workspaceRoot"] == workspace
    assert sandbox["docker"]["env"]["HOME"] == "/root"
    assert sandbox["docker"]["env"].get("GIT_CONFIG_GLOBAL") == (
        "/run/clawbox-replay.gitconfig" if gateway_mode == "replay" else None
    )
    assert f"CLAWBOX_REPLAY_NO_AUTO_COMPACTION={int(gateway_mode == 'replay')} " in patch_command
    assert f"CLAWBOX_REPLAY_NO_REMOTE_SKILLS={int(gateway_mode == 'replay')} " in patch_command
    assert f"CLAWBOX_REPLAY_TESTBED={int(gateway_mode == 'replay' and workspace == '/testbed')} " in patch_command
    assert ('CLAWBOX_REPLAY_SYSTEM_PATH=/usr/bin:' in patch_command) == system_python
    assert result['replay_system_python'] == system_python
    allowed = [name for name in TOOL_VM_TOOLS if name != "process" or gateway_mode != "replay"]
    assert config["tools"]["allow"] == [*allowed, *RUNTIME_LOCAL_TOOLS]
    assert config["tools"]["sandbox"]["tools"]["allow"] == allowed
    assert ("process" in config["tools"]["deny"]) is (gateway_mode == "replay")
    assert config["tools"]["exec"]["backgroundMs"] == 120000
    assert config["tools"]["exec"]["timeoutSec"] == 120
    assert config["plugins"]["load"]["paths"] == [
        "/opt/clawtune/packages/clawtune-plugin"
    ]
    clawtune = config["plugins"]["entries"]["clawtune"]["config"]
    assert clawtune['consoleMode'] == ('verbose' if diagnostic_artifacts else 'quiet')
    assert clawtune['trace']['flush_span_start'] is diagnostic_artifacts
    assert clawtune["failOpen"] is False
    assert clawtune["trace"]["redact_sensitive_data"] is False
    assert clawtune["trace"] | {"trace_dir": None} == {
        "schema_version": 6,
        "include_raw_events": False,
        "include_llm_messages": False,
        "include_model_outputs": False,
        "include_tool_outputs": True,
        "tool_output_retention": "failures",
        "redact_sensitive_data": False,
        "flush_span_start": diagnostic_artifacts,
        "max_messages_bytes": 131072,
        "max_string_bytes": 16384,
        "max_tool_output_bytes": 65536,
        "trace_dir": None,
    }
    assert clawtune["sandboxExecEnvelope"] is True
    assert clawtune["sandboxExecPredictionModel"] == "lattice"
    assert clawtune["instrumentTools"] == list(TOOL_VM_TOOLS)
    assert clawtune["instrumentHosts"] == ["sandbox", "gateway"]
    assert clawtune["repo"] == "repo-a"
    assert "clawbox-cube-tool" not in json.dumps(config)
    assert "CLAWBOX_POLICY_CONTROL_URL=http://192.0.2.10:18080" in "\n".join(commands)
    assert (tmp_path / "runtime-traces/session-a/native/trace.jsonl").read_bytes() == b'{"trace":true}\n'
    assert sum("tar -cPzhf" in command for command in commands) == 1
    bundle_command = next(command for command in commands if 'tar -cPzhf' in command)
    assert ('-prune -o' in bundle_command) is (not diagnostic_artifacts)
    assert 'kill -TERM' in bundle_command and '--hard-dereference' in bundle_command
    assert "CLAWBOX_POLICY_CONTROL_AUTH=policy-token" in "\n".join(commands)
    assert "CLAWBOX_POLICY_REQUIRE_ENVELOPE=1" in "\n".join(commands)
    assert "CLAWBOX_TOOL_TIMEOUT_SECONDS=300" in "\n".join(commands)
    assert "CLAWBOX_REAL_SSH=/state/openclaw/session-a/bin/ssh.real" in "\n".join(commands)
    assert "CLAWBOX_SSH_CONTROL_PERSIST_SECONDS=60" in "\n".join(commands)
    assert "CLAWBOX_SSH_CONTROL_DIR=/tmp/clawbox-ssh-" in "\n".join(commands)
    assert "OPENCLAW_BASH_YIELD_MS=120000" in "\n".join(commands)
    assert "XDG_CACHE_HOME=/opt/clawtune/cache" in "\n".join(commands)
    assert (
        "CLAWTUNE_KB_SEED=/opt/clawtune/cold-start/tool-resource"
        in "\n".join(commands)
    )
    assert "CLAWTUNE_TOOL_RESOURCE_EBPF_ENABLED=false" in "\n".join(commands)
    assert "CLAWTUNE_REPO_KEY=repo-a" in "\n".join(commands)
    assert "CLAWTUNE_TOOL_RESOURCE_REPO=repo-a" in "\n".join(commands)
    assert "CLAWTUNE_TRACE_INCLUDE_LLM_MESSAGES=false" in "\n".join(commands)
    assert "CLAWTUNE_TRACE_INCLUDE_MODEL_OUTPUTS=false" in "\n".join(commands)
    assert "CLAWTUNE_TRACE_TOOL_OUTPUT_RETENTION=failures" in "\n".join(commands)
    assert "CLAWTUNE_TRACE_MAX_MESSAGES_BYTES=131072" in "\n".join(commands)
    assert "timed-clawtune-sidecar.py" in "\n".join(commands)
    assert "sidecar-startup-timing.json" in "\n".join(commands)
    assert "CLAWTUNE_LLM_PROXY_EXPOSE_MODEL=test-model" in "\n".join(commands)
    assert "CLAWTUNE_LLM_PROXY_UPSTREAM_MODEL=test-model" in "\n".join(commands)
    assert "/bin/ssh" in "\n".join(commands)
    assert "install -m 0755 /usr/bin/ssh /state/openclaw/session-a/bin/ssh.real" in "\n".join(commands)
    assert "install -m 0755 /state/openclaw/session-a/bin/ssh /usr/local/bin/ssh" in "\n".join(commands)
    assert "install -m 0755 /state/openclaw/session-a/bin/ssh /usr/bin/ssh" in "\n".join(commands)
    assert "command" not in sandbox["ssh"]
    assert config["agents"]["defaults"]["workspace"] == "/workspace"
    assert config["agents"]["defaults"]["model"] == {"primary": "vllm/test-model"}
    assert result["policy_ssh_control_persist_seconds"] == 60
    assert "skipBootstrap" not in config["agents"]["defaults"]
    assert config["auth"]["profiles"] == {
        "vllm:default": {"provider": "vllm", "mode": "api_key"},
    }
    assert config["plugins"]["entries"]["vllm"] == {"enabled": True}
    assert config["hooks"]["internal"]["entries"]["session-memory"] == {"enabled": True}
    assert config["tools"]["profile"] == "coding"
    assert "CLAWBOX_POLICY_CONTROL_TOKEN=policy-token" in "\n".join(commands)
    provider = config["models"]["providers"]["vllm"]
    assert provider["timeoutSeconds"] == 120
    assert provider["baseUrl"] == "http://127.0.0.1:8765/v1"
    assert provider["apiKey"] == "VLLM_API_KEY"
    assert provider["api"] == "openai-completions"
    assert provider["models"][0]["id"] == "test-model"
    assert "reasoning" not in provider["models"][0]
    assert not any("config unset" in command or "config set" in command
                   for command in commands)
    assert not any("plugins install" in command or "plugins enable" in command
                   for command in commands)
    assert "clawtune-kb.tar.gz" not in "\n".join(commands)
    assert "clawtune-extra" not in "\n".join(commands)
    assert any(b'"command": profile_command' in base64.b64decode(encoded)
               for command in commands
               for encoded in re.findall(r"printf %s ([A-Za-z0-9+/=]+) \|", command))
    launcher_payloads = [
        base64.b64decode(encoded)
        for command in commands
        for encoded in re.findall(r"printf %s ([A-Za-z0-9+/=]+) \|", command)
        if base64.b64decode(encoded).startswith(b"#!/usr/bin/env python3")
    ]
    assert launcher_payloads
    assert any(b'rights->cmsg_type = SCM_RIGHTS' in base64.b64decode(encoded)
               for command in commands if 'clawbox-policy-preload.c' in command
               for encoded in re.findall(r"printf %s ([A-Za-z0-9+/=]+) \|", command))
    assert all(b"\r\n" not in payload for payload in launcher_payloads)
    agent_command = next(command for command in commands if " agent " in command)
    assert "--model vllm/test-model" in agent_command
    assert "CLAWTUNE_RUNTIME_ID=session-a" in agent_command
    assert "CLAWTUNE_GATEWAY_ID=session-a" in agent_command
    assert "--import=/state/openclaw/session-a/bin/openclaw-auth.mjs" in agent_command
    cache_setting = ('unset NODE_DISABLE_COMPILE_CACHE;' if compile_cache
                     else 'export NODE_DISABLE_COMPILE_CACHE=1;')
    assert cache_setting in agent_command
    assert agent_command.index('--disable-warning=ExperimentalWarning') < agent_command.index('CLAWBOX_OPENCLAW_NODE_OPTIONS_SET=')
    assert "OPENCLAW_STATE_DIR=/state/openclaw/session-a/.openclaw/.openclaw" in agent_command
    assert not any(" onboard " in command or "config patch" in command for command in commands)
    assert "--message 'Create /workspace/result.txt'" in agent_command
    assert "Use only sandboxed" not in agent_command
    assert "agent.pid" in agent_command
    assert "exec " in agent_command
    assert result["tool_calls"] == 1
    assert result["tool_latencies"] == [0.25]
    assert result["agent_tool_failures"] == 0
    stage_events = [item for item in startup_events if "stage" in item]
    assert [item["stage"] for item in stage_events] == [
        "runtime_setup", "sidecar_ready", "openclaw_config",
        "agent_runnable",
    ]
    assert all(item["status"] == "ok" for item in stage_events)
    assert len(startup_begins) == 1
    assert len(startup_waits) == 1
    assert startup_begins[0] < startup_waits[0]
    assert startup_waits[0] == commands.index(agent_command)
    assert not (tmp_path / "openclaw/session-a/sidecar.log").exists()
    assert not (tmp_path / "openclaw/session-a/agent.stderr.log").exists()
    assert not (tmp_path / "openclaw/session-a/policy-ssh.jsonl").exists()
    assert (tmp_path / "openclaw/session-a/sidecar-client-timing.jsonl").read_text() == (
        '{"event":"host_kb_client_prediction","event_id":"e-1",'
        '"tool_call_id":"t-1","status":"ok","seconds":0.25,'
        '"http_seconds":0.2,"schema_seconds":0.001}\n'
        '{"event":"sidecar_http_timing","seconds":0.3,"path":"/v1/decisions/tool",'
        '"stages":[{"stage":"prediction","seconds":0.25,"thread_cpu_seconds":0.01}]}\n'
    )
    assert "CLAWTUNE_TRACE_INCLUDE_RESOURCE_TIMELINE=false" in "\n".join(commands)
    assert result["retained_full_runtime_logs"] is False


@pytest.mark.parametrize("runtime_log_retention,tool_failures", [
    ("all", 0),
    ("failures", 1),
])
def test_openclaw_full_audit_or_failure_retains_runtime_logs(
    monkeypatch, tmp_path: Path, runtime_log_retention, tool_failures,
) -> None:
    commands: list[str] = []

    class RuntimeExecutor:
        def execute(self, command, _timeout):
            commands.append(command)
            if " agent " in command:
                return CommandResult(
                    0, json.dumps({
                        "meta": {"toolSummary": {"failures": tool_failures}},
                    }) + "\n", "", 0.1,
                )
            if "tar -cPzhf" in command:
                stream = io.BytesIO()
                with tarfile.open(fileobj=stream, mode="w:gz") as archive:
                    for name, content in (
                        ("/state/openclaw/session-a/logs/agent.stderr", b"agent detail\n"),
                        ("/state/openclaw/session-a/logs/sidecar.log", b"sidecar detail\n"),
                        ("/state/openclaw/session-a/logs/policy-ssh.jsonl", b"policy detail\n"),
                    ):
                        member = tarfile.TarInfo(name)
                        member.size = len(content)
                        archive.addfile(member, io.BytesIO(content))
                return CommandResult(
                    0, base64.b64encode(stream.getvalue()).decode(), "", 0.01,
                )
            return CommandResult(0, "", "", 0.01)

    monkeypatch.setenv("OPENCLAW_API_KEY", "secret")
    result = run_openclaw(
        prompt="test", session_id="session-a",
        configuration={
            "base_url": "http://model.test/v1", "model": "test-model",
            "runtime_trace_content_retention": "all",
            "runtime_log_retention": runtime_log_retention,
            "retain_tool_resource_timelines": True,
        },
        ssh=NativeSSHConfig(
            target="executor@192.0.2.20:2222",
            identity_private_key="PRIVATE KEY\n",
            host_public_key="ssh-ed25519 AAAATEST",
            sandbox_id="tool-a", host_key_alias="clawbox-tool-tool-a",
        ),
        policy_control=PolicySession(), runtime_executor=RuntimeExecutor(),
        output_dir=tmp_path, timeout_seconds=60,
    )

    patch_command = next(command for command in commands if "set -eu; umask 077" in command)
    encoded = re.search(r"printf %s ([A-Za-z0-9+/=]+) \|", patch_command).group(1)
    trace = json.loads(base64.b64decode(encoded))["plugins"]["entries"]["clawtune"]["config"]["trace"]
    assert trace["include_raw_events"] is True
    assert trace["include_llm_messages"] is True
    assert trace["include_model_outputs"] is True
    assert trace["tool_output_retention"] == "all"
    assert trace["max_messages_bytes"] == 67108864
    joined = "\n".join(commands)
    assert "CLAWTUNE_TRACE_INCLUDE_LLM_MESSAGES=true" in joined
    assert "CLAWTUNE_TRACE_INCLUDE_MODEL_OUTPUTS=true" in joined
    assert "CLAWTUNE_TRACE_INCLUDE_RESOURCE_TIMELINE=true" in joined
    assert "CLAWTUNE_TRACE_TOOL_OUTPUT_RETENTION=all" in joined
    assert (tmp_path / "openclaw/session-a/agent.stderr.log").read_text() == "agent detail\n"
    assert (tmp_path / "openclaw/session-a/sidecar.log").read_text() == "sidecar detail\n"
    assert (tmp_path / "openclaw/session-a/policy-ssh.jsonl").read_text() == "policy detail\n"
    assert result["retained_full_runtime_logs"] is True


@pytest.mark.parametrize("timeout_seconds", [60, 21600, None])
@pytest.mark.parametrize("native_stat", [False, True, 'notification'])
def test_openclaw_runner_detaches_agent_when_runtime_can_pause(
    monkeypatch, tmp_path: Path, timeout_seconds, native_stat,
) -> None:
    commands: list[str] = []
    probes = []
    readiness = iter((None, False, True))

    def file_nonempty(path, timeout):
        probes.append((path, timeout))
        return True if native_stat == 'notification' else next(readiness)

    monkeypatch.setattr("clawbox.experiments.openclaw_driver.time.sleep", lambda _: None)

    class RuntimeExecutor:
        def execute(self, command, _timeout):
            commands.append(command)
            return CommandResult(0, "", "", 0.01)

    def resident_poll(command: str, _timeout: float) -> CommandResult:
        commands.append("POLL " + command)
        if "cat /state/openclaw/session-a/completion/agent.exit" in command:
            return CommandResult(0, "0\n", "", 0.01)
        if "cat /state/openclaw/session-a/logs/agent.stdout" in command:
            return CommandResult(0, '{"ok":true}\n', "", 0.01)
        if "cat /state/openclaw/session-a/logs/agent.stderr" in command:
            return CommandResult(0, "", "", 0.01)
        return CommandResult(0, "", "", 0.01)

    monkeypatch.setenv("OPENCLAW_API_KEY", "secret")
    result = run_openclaw(
        prompt="Create /workspace/result.txt", session_id="session-a",
        configuration={"base_url": "http://model.test/v1", "model": "test-model"},
        ssh=NativeSSHConfig(
            target="executor@192.0.2.20:2222",
            identity_private_key="PRIVATE KEY\n",
            host_public_key="ssh-ed25519 AAAATEST",
            sandbox_id="tool-a", host_key_alias="clawbox-tool-tool-a",
        ),
        policy_control=PolicySession(), runtime_executor=RuntimeExecutor(),
        output_dir=tmp_path, timeout_seconds=timeout_seconds,
        resident_poll=resident_poll,
        resident_file_nonempty=(lambda *_: pytest.fail('notification mode must not establish directory watches'))
            if native_stat == 'notification' else file_nonempty if native_stat else None,
        resident_file_check=file_nonempty if native_stat == 'notification' else None,
        completion_wait=(lambda phase, _seconds: phase == 'agent') if native_stat == 'notification' else None,
    )

    launch = next(command for command in commands if "nohup /bin/sh" in command)
    assert "agent.exit" in launch
    assert "agent.pid" in launch
    admission_timeout = max(3600, (timeout_seconds or 0) + 60)
    assert f"CLAWBOX_POLICY_ADMISSION_TIMEOUT_SECONDS={admission_timeout} " in launch
    assert "CLAWBOX_TOOL_TIMEOUT_SECONDS=300 " in launch
    assert "--import=/state/openclaw/session-a/bin/openclaw-auth.mjs" in launch
    assert f"--timeout {timeout_seconds if timeout_seconds is not None else 0}" in launch
    assert result["stdout"] == '{"ok":true}\n'
    if native_stat == 'notification':
        assert len(probes) == 1
        assert 'runtime-complete.py agent' in launch
        assert launch.index('completion/agent.exit') < launch.rindex('runtime-complete.py agent')
    elif native_stat:
        assert probes == [("/state/openclaw/session-a/completion/agent.exit", 10)] * 3
        assert not any(item.startswith("POLL test -s ") for item in commands)


def test_openclaw_runner_cancels_detached_agent_after_arm_failure(
    monkeypatch, tmp_path: Path,
) -> None:
    commands: list[str] = []

    class RuntimeExecutor:
        def execute(self, command, _timeout):
            commands.append(command)
            return CommandResult(0, "", "", 0.01)

    def resident_poll(command: str, _timeout: float) -> CommandResult:
        commands.append("POLL " + command)
        return CommandResult(0, "", "", 0.01)

    monkeypatch.setenv("OPENCLAW_API_KEY", "secret")
    with pytest.raises(InterruptedError, match="cancelled after arm failure"):
        run_openclaw(
            prompt="test", session_id="session-a",
            configuration={"base_url": "http://model.test/v1", "model": "test-model"},
            ssh=NativeSSHConfig(
                target="executor@192.0.2.20:2222",
                identity_private_key="PRIVATE KEY\n",
                host_public_key="ssh-ed25519 AAAATEST",
                sandbox_id="tool-a", host_key_alias="clawbox-tool-tool-a",
            ),
            policy_control=PolicySession(), runtime_executor=RuntimeExecutor(),
            output_dir=tmp_path, timeout_seconds=60,
            resident_poll=resident_poll, cancelled=lambda: True,
            resident_file_nonempty=lambda *_: pytest.fail("cancelled before stat"),
        )

    assert any("POLL kill -TERM" in command for command in commands)


@pytest.mark.parametrize("failure", [None, "identity", "launch", "cancelled", "timeout"])
def test_detached_agent_loads_during_warmup_but_requests_wait_for_identity(
    monkeypatch, tmp_path, failure,
):
    from concurrent.futures import Future, ThreadPoolExecutor
    from threading import Barrier
    from clawbox.experiments import openclaw_driver
    from clawbox.experiments.model_gateway import SessionGatewayState
    from clawbox.experiments.policy_control import PolicyControlSession, _Session

    # Synchronize on both real request entry points, without timing sleeps.
    blocked = Barrier(3, timeout=5)
    calls, pending, stages, events, stops = [], [], [], [], []
    now = [100.]
    monkeypatch.setattr(openclaw_driver, 'time', SimpleNamespace(monotonic=lambda: now[0]))

    class ObservedGate(Future):
        def result(self, timeout=None):
            if not self.done():
                blocked.wait()
            return super().result(timeout=5)

    monkeypatch.setattr(openclaw_driver, "Future", ObservedGate)
    gateway = SessionGatewayState(
        session_id="session-a", token="model", store_path=tmp_path / "gateway",
        mode="api", trace=None, time_scale=1, upstream_base_url="http://model.test",
        upstream_api_key="test", upstream_model="test-model",
    )
    gateway.url = "http://gateway.test/v1"
    gateway.gateway.complete_http = lambda *a, **kw: calls.append("model")
    state = _Session("session-a", "token", admit=lambda _: calls.append("tool") or {},
                     complete=lambda _: {})
    policy = PolicyControlSession(PolicySession(), state)
    request = {"execution_id": "early", "command_sha256": "a" * 64}

    def execute(command, timeout):
        if "nohup /bin/sh -c" in command:
            assert stages == ["prewarming"]
            stages.append("launched")
            pending.extend([pool.submit(gateway.complete_http, {}),
                            pool.submit(state.admission, request)])
            blocked.wait()
            assert not calls and not state.executions
            if failure == "launch":
                return CommandResult(1, "", "launch failed", 0)
        return CommandResult(0, "", "", 0)

    def join():
        assert stages == ["prewarming", "launched"]
        if failure == "identity":
            raise RuntimeError("identity failed")
        now[0] += 61 if failure == "timeout" else 4
        stages.append("verified")

    def startup_event(event):
        events.append(event)
        if event['event'] == 'agent_runnable':
            stages.append('agent_runnable')

    def wait_for_agent(*args):
        assert args[1] == 56
        for item in pending:
            item.result(timeout=5)
        assert stages[-1] == "agent_runnable"
        assert sorted(calls) == ["model", "tool"]
        assert gateway.startup_gate is state.startup_gate is None
        # Stop before collecting guest artifacts.
        raise RuntimeError("requests passed")

    with ThreadPoolExecutor(max_workers=2) as pool:
        error, message = {
            'timeout': (TimeoutError, 'timed out during startup'),
            'cancelled': (InterruptedError, 'cancelled during startup'),
        }.get(failure, (RuntimeError, f"{failure} failed" if failure else "requests passed"))
        with pytest.raises(error, match=message):
            run_openclaw(
                prompt="test", session_id="session-a", configuration={"model": "test-model"},
                ssh=NativeSSHConfig(target="executor@192.0.2.20:2222",
                                    identity_private_key="key", host_public_key="ssh-ed25519 test",
                                    sandbox_id="tool-a", host_key_alias="clawbox-tool-tool-a"),
                policy_control=policy, runtime_executor=SimpleNamespace(execute=execute),
                output_dir=tmp_path, timeout_seconds=60, model_gateway=gateway,
                resident_poll=lambda command, _: stops.append(command), resident_wait=wait_for_agent,
                startup_begin=lambda: stages.append("prewarming"), startup_wait=join,
                startup_event=startup_event, cancelled=lambda: failure == "cancelled",
            )
        if failure:
            for item in pending:
                with pytest.raises(error, match=message):
                    item.result(timeout=5)
            with pytest.raises(error, match=message):
                state.admission(request)
            with pytest.raises(error, match=message):
                gateway.complete_http({})
            assert not calls and not state.executions and "agent_runnable" not in stages
        assert bool(stops) == (failure in {'identity', 'timeout', 'cancelled'})
        assert all('kill -TERM' in cmd for cmd in stops)
        assert any(e['event'] == 'model_startup_wait' and e['startup_gate_seconds'] >= 0
                   for e in events)


def test_openclaw_resident_wait_replaces_repeated_status_polling(
    monkeypatch, tmp_path: Path,
) -> None:
    commands: list[str] = []
    waits: list[tuple[str, float]] = []

    class RuntimeExecutor:
        def execute(self, command, _timeout):
            commands.append(command)
            return CommandResult(0, "", "", 0.01)

    def resident_poll(command: str, _timeout: float) -> CommandResult:
        commands.append("POLL " + command)
        if "cat /state/openclaw/session-a/completion/agent.exit" in command:
            return CommandResult(0, "0\n", "", 0.01)
        if "cat /state/openclaw/session-a/logs/agent.stdout" in command:
            return CommandResult(0, '{"ok":true}\n', "", 0.01)
        return CommandResult(0, "", "", 0.01)

    def resident_wait(path: str, timeout: float) -> CommandResult:
        waits.append((path, timeout))
        return CommandResult(0, "", "", 0.01)

    monkeypatch.setenv("OPENCLAW_API_KEY", "secret")
    run_openclaw(
        prompt="test", session_id="session-a",
        configuration={"base_url": "http://model.test/v1", "model": "test-model"},
        ssh=NativeSSHConfig(
            target="executor@192.0.2.20:2222",
            identity_private_key="PRIVATE KEY\n",
            host_public_key="ssh-ed25519 AAAATEST",
            sandbox_id="tool-a", host_key_alias="clawbox-tool-tool-a",
        ),
        policy_control=PolicySession(), runtime_executor=RuntimeExecutor(),
        output_dir=tmp_path, timeout_seconds=60,
        resident_poll=resident_poll, resident_wait=resident_wait,
    )

    assert waits == [("/state/openclaw/session-a/completion/agent.exit", 60.0)]
    assert not any(item.startswith("POLL test -s ") for item in commands)


def test_openclaw_failure_preserves_complete_agent_streams(
    monkeypatch, tmp_path: Path,
) -> None:
    class RuntimeExecutor:
        def execute(self, _command, _timeout):
            return CommandResult(0, "", "", 0.01)

    stderr = "fatal-first-line\n" + ("diagnostic\n" * 500) + "fatal-last-line\n"

    def resident_poll(command: str, _timeout: float) -> CommandResult:
        if "cat /state/openclaw/session-a/completion/agent.exit" in command:
            return CommandResult(0, "7\n", "", 0.01)
        if "cat /state/openclaw/session-a/logs/agent.stdout" in command:
            return CommandResult(0, "partial stdout\n", "", 0.01)
        if "cat /state/openclaw/session-a/logs/agent.stderr" in command:
            return CommandResult(0, stderr, "", 0.01)
        return CommandResult(0, "", "", 0.01)

    monkeypatch.setenv("OPENCLAW_API_KEY", "secret")
    with pytest.raises(RuntimeError, match=r"exit 7.*full log") as error:
        run_openclaw(
            prompt="test", session_id="session-a",
            configuration={"base_url": "http://model.test/v1", "model": "test-model"},
            ssh=NativeSSHConfig(
                target="executor@192.0.2.20:2222",
                identity_private_key="PRIVATE KEY\n",
                host_public_key="ssh-ed25519 AAAATEST",
                sandbox_id="tool-a", host_key_alias="clawbox-tool-tool-a",
            ),
            policy_control=PolicySession(), runtime_executor=RuntimeExecutor(),
            output_dir=tmp_path, timeout_seconds=60,
            resident_poll=resident_poll,
        )
    assert "fatal-first-line" in str(error.value)
    assert "fatal-last-line" in str(error.value)
    assert (tmp_path / "openclaw/session-a/agent.stdout.log").read_text() == "partial stdout\n"
    assert (tmp_path / "openclaw/session-a/agent.stderr.log").read_text() == stderr


def test_checkpoint_relay_keeps_clawtune_in_model_path(tmp_path: Path) -> None:
    commands: list[str] = []

    class RuntimeExecutor:
        def execute(self, command, _timeout):
            commands.append(command)
            if " agent " in command:
                return CommandResult(0, '{"ok":true}\n', "", 0.1)
            return CommandResult(0, "", "", 0.01)

    class Gateway:
        url = "http://192.0.2.30:18081/v1"

        @staticmethod
        def records():
            return []

        @staticmethod
        def replay_completeness():
            return {"complete": True}

    compile(RUNTIME_MODEL_RELAY_SCRIPT, "model-relay.py", "exec")
    result = run_openclaw(
        prompt="test", session_id="session-relay",
        configuration={"model": "test-model"},
        ssh=NativeSSHConfig(
            target="executor@192.0.2.20:2222",
            identity_private_key="PRIVATE KEY\n",
            host_public_key="ssh-ed25519 AAAATEST", sandbox_id="tool-a",
            host_key_alias="clawbox-tool-tool-a",
        ),
        policy_control=PolicySession(), runtime_executor=RuntimeExecutor(),
        output_dir=tmp_path, timeout_seconds=60,
        model_gateway=Gateway(), checkpoint_relay=True,
    )
    assert any("CLAWBOX_RELAY_TIMEOUT_SECONDS=120" in command for command in commands)
    setup = "\n".join(commands)
    assert "model-relay.py" in setup
    assert "CLAWBOX_RELAY_UPSTREAM=http://192.0.2.30:18081/v1" in setup
    assert "CLAWTUNE_LLM_UPSTREAM_BASE_URL=http://127.0.0.1:8766/v1" in setup
    assert "http://127.0.0.1:8766/healthz" in "\n".join(commands)
    assert result["checkpoint_model_relay"] is True


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("executor@tool.example:2200", ("executor", "tool.example", 2200)),
        ("executor@[2001:db8::10]:2200", ("executor", "2001:db8::10", 2200)),
        ("tool.example", ("executor", "tool.example", 22)),
    ],
)
def test_native_ssh_target_preserves_cube_port(value, expected) -> None:
    assert split_native_ssh_target(value) == expected


def test_native_ssh_target_does_not_append_a_second_port() -> None:
    target = native_ssh_target("tool.example:2200", port=2222)
    assert target == "executor@tool.example:2200"
    assert split_native_ssh_target(target) == ("executor", "tool.example", 2200)


def test_native_tool_bridge_setup_is_explicit_and_waits_for_port() -> None:
    command = native_tool_bridge_setup_command()
    assert "CLAWBOX_TOOL_HOST_KEY_B64" in command
    assert "nohup env TOOL_BRIDGE_HOST_KEY" in command
    assert ":08AE" in command
    assert "exit 1" in command
    assert "CLAWTUNE_GUEST_COLLECTOR_HELPER" in command
    assert "test -S /run/clawtune/guest-collector.sock" in command
    assert "grep -q 'guest collector ready'" in command
    assert 'zcat /proc/config.gz | cmp -s' in command
    assert "pkill" not in command
    assert "TOOL_EXEC_TIMEOUT_SECONDS=300" in command

    restart = native_tool_bridge_setup_command(
        restart=True, command_timeout_seconds=600,
    )
    assert "pkill -x tool-bridge" in restart
    assert "guest-collector.sock" in restart
    assert "TOOL_EXEC_TIMEOUT_SECONDS=600" in restart


@pytest.mark.parametrize('drift', [None, 'host_key', 'authorized_key', 'mode'])
def test_restore_probe_compares_keys_without_rewriting_them(tmp_path, drift):
    probe = native_tool_bridge_setup_command(probe_only=True)
    subprocess.run(['/bin/sh', '-n', '-c', probe], check=True)
    assert not any(word in probe for word in ('pkill', 'nohup', 'chmod', 'mkdir', 'rm -f'))
    keys = {'host_key': b'ephemeral host\n', 'authorized_key': b'ephemeral client\n'}
    for name, data in keys.items():
        key = tmp_path / name
        key.write_bytes(data if drift != name else b'another session')
        key.chmod(0o644 if drift == 'mode' else 0o600)
    before = {key: (key.stat().st_mtime_ns, key.read_bytes()) for key in tmp_path.iterdir()}
    checks = probe.split('cd /run/clawbox-ssh; ', 1)[1].split('bridge_listening;', 1)[0]
    result = subprocess.run(['/bin/sh', '-euc', checks], cwd=tmp_path, env={
        f'CLAWBOX_TOOL_{name.upper()}_B64': base64.b64encode(data).decode()
        for name, data in keys.items()
    })
    assert (result.returncode == 0) is (drift is None)
    assert before == {key: (key.stat().st_mtime_ns, key.read_bytes()) for key in tmp_path.iterdir()}


def test_native_tool_bridge_setup_only_removes_dev_fd_for_replay() -> None:
    assert "rm -f /dev/fd" not in native_tool_bridge_setup_command()
    assert "rm -f /dev/fd" not in native_tool_bridge_setup_command(restart=True)


def test_native_ssh_target_rejects_malformed_explicit_port() -> None:
    with pytest.raises(ValueError, match="target port"):
        split_native_ssh_target("executor@[2001:db8::10]:")


def test_openclaw_runner_rejects_unsafe_credential_environment(
    monkeypatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("OPENCLAW_API_KEY", "secret")
    with pytest.raises(ValueError, match="valid environment variable"):
        run_openclaw(
            prompt="test", session_id="session-a",
            configuration={"base_url": "http://model.test/v1", "model": "test-model",
                           "api_key_env": "OPENCLAW_API_KEY;env"},
            ssh=NativeSSHConfig("executor@tool:2222", "private", "ssh-ed25519 public"),
            policy_control=PolicySession(), runtime_executor=object(),
            output_dir=tmp_path, timeout_seconds=60,
        )


@pytest.mark.parametrize("value", [True, 9, 120001, 10.5, "ten"])
def test_openclaw_runner_rejects_invalid_exec_yield(value, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OPENCLAW_API_KEY", "secret")
    with pytest.raises(ValueError, match="openclaw_exec_yield_ms"):
        run_openclaw(
            prompt="test", session_id="session-a",
            configuration={"base_url": "http://model.test/v1", "model": "test-model",
                           "openclaw_exec_yield_ms": value},
            ssh=NativeSSHConfig(
                "executor@tool:2222", "private", "ssh-ed25519 public",
                sandbox_id="tool-a",
            ),
            policy_control=PolicySession(), runtime_executor=object(),
            output_dir=tmp_path, timeout_seconds=60,
        )
