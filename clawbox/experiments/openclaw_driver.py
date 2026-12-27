"""Run OpenClaw in a Runtime CubeSandbox with native SSH tools."""
from __future__ import annotations

from .control_timing import span

import base64
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import tarfile
import time
import urllib.parse
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from clawbox.common.execution import CommandResult
from .runtime_model_relay import RELAY_PORT, RUNTIME_MODEL_RELAY_SCRIPT
from .openclaw_module_resolver import OPENCLAW_MODULE_RESOLVER


_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SYSTEM_PATH = '/usr/bin:/usr/local/bin:/bin:/usr/sbin:/usr/local/sbin:/sbin'

# Workspace and process tools cross the native SSH boundary. Retrieval and
# agent-memory tools remain inside the Runtime VM and must not be instrumented
# as Tool-sandbox operations.
TOOL_VM_TOOLS = ("exec", "process", "read", "write", "edit", "apply_patch")
RUNTIME_LOCAL_TOOLS = ("web_search", "web_fetch", "memory_search", "memory_get")
SUBAGENT_TOOLS = ("sessions_spawn", "sessions_yield", "sessions_send", "sessions_list", "sessions_history", "subagents")


def compact_policy_control_records(
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Remove payloads duplicated by prediction and command evidence.

    The exact command digest, prediction receipt, routing identity, admission,
    completion, and timing remain available for native joins and later
    analysis. A digest of the full prediction proves which runtime response
    was used without archiving the repeated model internals twice per call.
    """
    compacted: list[dict[str, Any]] = []
    for record in records:
        archived = dict(record)
        for section in ("request", "completion"):
            value = archived.get(section)
            if not isinstance(value, dict):
                continue
            item = dict(value)
            command = item.pop("command", None)
            if isinstance(command, str):
                item["command_bytes"] = len(command.encode("utf-8"))
            prediction = item.pop("prediction", None)
            if isinstance(prediction, dict):
                encoded = json.dumps(
                    prediction, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8")
                item["prediction_sha256"] = hashlib.sha256(encoded).hexdigest()
                for name in (
                    "raw_command_sha256", "canonical_prediction_key",
                    "prediction_source", "fallback_level", "kb_sha256",
                ):
                    if name in prediction:
                        item[name] = prediction[name]
            archived[section] = item
        compacted.append(archived)
    return compacted


def replay_uses_background_execution(model_gateway: Any | None) -> bool:
    """Keep process tools only when replay evidence uses background results.

    OpenClaw derives allowBackground from its process tool policy. Synchronous
    recordings must not turn into concurrent commands merely because admission
    or actual execution lasts longer than its default ten-second yield window.
    Live models retain the normal process tool and can choose when to poll.
    """
    gateway = getattr(model_gateway, "gateway", None)
    if gateway is not None and gateway.mode == "serving_sim":
        return gateway.serving_sim_allow_background
    if gateway is None or gateway.mode not in {"replay", "serving_sim"} or not gateway.actions:
        return True
    for action in gateway.actions:
        for call in action.output.get("tool_calls") or []:
            function = call.get("function") or {}
            if function.get("name") == "process":
                return True
            if function.get("name") == "exec":
                args = function.get("arguments") or {}
                args = json.loads(args) if isinstance(args, str) else args
                if args.get("background") is True or "yieldMs" in args:
                    return True
        # Each next request contains the most recent tool results. Avoid
        # rescanning its entire accumulated conversation for every model step.
        for message in reversed(action.input):
            if message.get("role") == "assistant":
                break
            if message.get("role") != "tool":
                continue
            content = message.get("content")
            if isinstance(content, list):
                content = "\n".join(str(item.get("text") or "") for item in content if isinstance(item, dict))
            if isinstance(content, str) and re.search(r"Command still running \(session [^,\n]+, pid \d+\)", content):
                return True
    return False
OPENCLAW_SSH_RUNTIME_ROOT = "/workspace"

# Initialize the session credential in the existing agent process through
# OpenClaw's exported API. Its native store owns locking and persistence; do
# not reproduce its SQLite schema or revive the legacy auth-profiles.json.
OPENCLAW_AUTH_PRELOAD = """\
import { realpathSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

if (process.env.CLAWBOX_OPENCLAW_NODE_OPTIONS_SET === 'x') {
  process.env.NODE_OPTIONS = process.env.CLAWBOX_OPENCLAW_NODE_OPTIONS;
} else {
  delete process.env.NODE_OPTIONS;
}
delete process.env.CLAWBOX_OPENCLAW_NODE_OPTIONS;
delete process.env.CLAWBOX_OPENCLAW_NODE_OPTIONS_SET;

const require = createRequire(realpathSync(process.argv[1]));
const { upsertAuthProfileWithLock } = await import(pathToFileURL(
  require.resolve('openclaw/plugin-sdk/provider-auth')).href);
const saved = await upsertAuthProfileWithLock({
  profileId: 'vllm:default',
  credential: {
    type: 'api_key', provider: 'vllm',
    key: 'clawtune-runtime.' + process.env.CLAWTUNE_RUNTIME_ID,
  },
  agentDir: join(process.env.OPENCLAW_STATE_DIR, 'agents', 'main', 'agent'),
});
if (!saved) throw new Error('OpenClaw native session credential initialization failed');
"""


def openclaw_auth_preload(*, fast_module_resolution: bool = True,
                          workdir_validation: str = 'per_call') -> str:
    workdir_preload = (Path(__file__).resolve().parents[2] / 'scripts/openclaw-workdir-preload.mjs').read_text(
        encoding='utf-8') if workdir_validation == 'root_once' else ''
    return workdir_preload + (OPENCLAW_MODULE_RESOLVER if fast_module_resolution else "") + OPENCLAW_AUTH_PRELOAD


def openclaw_shared_ssh_runtime_directory(workspace_root: str) -> str:
    """Return the installed backend's deterministic shared runtime marker.

    OpenClaw's SSH backend treats an existing runtime marker as an already
    externalized workspace.  Creating it in the Tool bootstrap prevents the
    backend from copying the Runtime VM's local workspace over the Tool-owned
    mutable workspace.
    """
    value = 5381
    for character in "shared":
        value = ((value * 33) ^ ord(character)) & 0xFFFFFFFF
    return f"{workspace_root.rstrip('/')}/openclaw-ssh-shared-{value:x}"


def native_tool_workspace_setup_command(tool_workspace: str) -> str:
    """Initialize SSH in the image-owned workspace without copying the repo.

    Keep the agent, absolute replay paths and post-run validation on the same
    mutable tree. The marker prevents OpenClaw from copying Runtime files in.
    """
    source = str(tool_workspace or "").strip()
    if not source.startswith("/"):
        raise ValueError("Tool workspace must be an absolute POSIX path")
    runtime_dir = openclaw_shared_ssh_runtime_directory(source)
    return (
        f"set -eu; test -d {shlex.quote(source)}; "
        f"mkdir -p -- {shlex.quote(runtime_dir)}; "
        # Some recorded commands use the generation host's old Miniconda
        # prefix. Alias it to the image's one authoritative Conda tree.
        "if ! test -e /opt/miniconda3 && test -d /opt/conda; then "
        "ln -s /opt/conda /opt/miniconda3; fi; "
        # Replay can apply an existing commit with its original author.
        # Supplying a fallback user.* would also invent an author for new
        # commits, potentially changing the checkout validated at the end.
        "git_config=/run/clawbox-replay.gitconfig; : >\"$git_config\"; "
        "if command -v git >/dev/null; then "
        "name=$(git config --global --get user.name 2>/dev/null || :); "
        "email=$(git config --global --get user.email 2>/dev/null || :); "
        "if test -n \"$name\"; then git config --file \"$git_config\" user.name \"$name\"; "
        "else git config --file \"$git_config\" committer.name 'ClawBox Replay'; fi; "
        "if test -n \"$email\"; then git config --file \"$git_config\" user.email \"$email\"; "
        "else git config --file \"$git_config\" committer.email replay@clawbox.invalid; fi; fi; "
        "chmod 644 \"$git_config\""
    )


def openclaw_real_ssh_path(session_id: str) -> str:
    """Path of OpenSSH preserved before the Runtime installs its policy shim."""
    return f"/state/openclaw/{session_id}/bin/ssh.real"


@dataclass(frozen=True, slots=True)
class NativeSSHConfig:
    target: str
    identity_private_key: str
    host_public_key: str
    workspace_root: str = OPENCLAW_SSH_RUNTIME_ROOT
    sandbox_id: str = ""
    host_key_alias: str = "openclaw-sandbox"


@dataclass(frozen=True, slots=True)
class NativeSSHRoute:
    """One admission-scoped raw TCP route owned by CubeSandbox."""

    sandbox_id: str
    container_port: int
    epoch: int
    host: str
    port: int

    def __post_init__(self) -> None:
        if self.epoch < 1:
            raise ValueError("native SSH route epoch must be a positive integer")
        if not 1 <= self.container_port <= 65535 or not 1 <= self.port <= 65535:
            raise ValueError("native SSH route has an invalid port")
        if not self.sandbox_id or not self.host:
            raise ValueError("native SSH route identity is empty")

    @property
    def target(self) -> str:
        return native_ssh_target(self.host, port=self.port)


def native_ssh_route(endpoint: Any, *, epoch: int) -> NativeSSHRoute:
    """Convert a semantic CubeSandbox endpoint for one SSH admission."""
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        raise ValueError("native SSH route epoch must be a positive integer")
    endpoint_id = str(endpoint.sandbox_id or "")
    container_port = int(endpoint.container_port)
    if not endpoint_id or not 1 <= container_port <= 65535:
        raise ValueError("CubeSandbox returned an invalid semantic TCP endpoint")
    # A semantic raw endpoint is already the complete host:port route returned
    # by CubeSandbox.  Do not let the generic OpenSSH target helper turn a
    # missing mapped port into the SSH default (22); that would make a broken
    # CubeSandbox response look like a valid route to another service.
    _user, host, port = split_native_ssh_target(
        str(endpoint.address or "").strip(), require_explicit_port=True,
    )
    return NativeSSHRoute(endpoint_id, container_port, epoch, host, port)


def native_ssh_host_key_alias(sandbox_id: str) -> str:
    """Return a stable, per-Tool host-key namespace."""
    value = f"clawbox-tool-{str(sandbox_id).strip()}"
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value):
        raise ValueError("sandbox_id cannot produce a safe SSH host-key alias")
    return value


def split_native_ssh_target(
    target: str, *, default_port: int = 22, require_explicit_port: bool = False,
) -> tuple[str, str, int]:
    """Return ``(user, host, port)`` for an OpenClaw SSH target.

    OpenClaw stores targets in ``user@host:port`` form, while OpenSSH itself
    wants the port as a separate ``-p`` argument.  Cube's ``get_host`` may
    return either a bare host or an already mapped ``host:port`` value, so the
    parser must preserve an explicitly returned port and avoid appending a
    second one.
    """
    value = str(target or "").strip()
    if not value:
        raise ValueError("native SSH target is empty")
    user, separator, address = value.rpartition("@")
    if not separator:
        user, address = "executor", value
    if not user or not address:
        raise ValueError(f"invalid native SSH target: {target!r}")
    explicit_port = False
    if address.startswith("["):
        closing = address.find("]")
        if closing < 0:
            raise ValueError(f"invalid bracketed native SSH host: {target!r}")
        host = address[1:closing]
        suffix = address[closing + 1:]
        if suffix:
            if not suffix.startswith(":") or not suffix[1:].isdigit():
                raise ValueError(f"invalid native SSH target port: {target!r}")
            port = int(suffix[1:])
            explicit_port = True
        else:
            port = default_port
    elif address.count(":") == 1:
        host, rendered_port = address.rsplit(":", 1)
        if not host or not rendered_port.isdigit():
            raise ValueError(f"invalid native SSH target port: {target!r}")
        port = int(rendered_port)
        explicit_port = True
    else:
        host, port = address, default_port
    if require_explicit_port and not explicit_port:
        raise ValueError(
            f"raw CubeSandbox TCP endpoint must include a mapped port: {target!r}"
        )
    if not host or not 1 <= port <= 65535:
        raise ValueError(f"invalid native SSH target: {target!r}")
    return user, host, port


def native_ssh_target(host: str, *, port: int = 22, user: str = "executor") -> str:
    """Build the target representation used by OpenClaw's SSH sandbox."""
    rendered = str(host or "").strip()
    if not rendered:
        raise ValueError("native SSH host is empty")
    if "://" in rendered:
        rendered = rendered.split("://", 1)[1].split("/", 1)[0]
    if rendered.startswith("["):
        _user, parsed_host, parsed_port = split_native_ssh_target(
            f"{user}@{rendered}", default_port=port,
        )
        return f"{_user}@[{parsed_host}]:{parsed_port}"
    if rendered.count(":") == 1:
        _user, parsed_host, parsed_port = split_native_ssh_target(
            f"{user}@{rendered}", default_port=port,
        )
        return f"{_user}@{parsed_host}:{parsed_port}"
    if rendered.count(":") > 1:
        return f"{user}@[{rendered}]:{port}"
    return f"{user}@{rendered}:{port}"


def native_tool_bridge_setup_command(*, restart: bool = False, probe_only: bool = False,
                                     replay_testbed: bool = False,
                                     replay_system_python: bool = False,
                                     require_progress_events: bool = False,
                                     require_tool_progress_signals: bool = False,
                                     command_timeout_seconds: int = 300,
                                     guest_collector_drain_ms: int = 1,
                                     kb_observation_mode: str = 'sync',
                                     apt_cache_proxy_url: str | None = None,
                                     pypi_cache_index_url: str | None = None,
                                     allow_internet_access: bool = True,
                                     knowledge_environment: dict[str, str] | None = None) -> str:
    """Return the explicit post-create Tool SSH bootstrap command.

    Cube restores a template snapshot before applying per-sandbox environment
    variables, so the image entrypoint cannot reliably see ephemeral SSH keys.
    The setup phase therefore materializes those keys through envd and starts
    the native bridge before any Agent operation is admitted.
    """
    restart_command = ""
    if kb_observation_mode not in {'sync', 'async'}:
        raise ValueError('kb_observation_mode must be sync or async')
    kb_check = (
        "/usr/local/bin/tool-bridge --self-test | grep -q '\"kb_async_ack\":true' || "
        "{ echo 'ToolBridge lacks async KB acknowledgements; rebuild the Tool image or set execution.kb_observation_mode=sync for a new run' >&2; exit 1; }; "
    ) if kb_observation_mode == 'async' else ""
    if restart:
        restart_command = (
            "pkill -x tool-bridge 2>/dev/null || true; "
            "i=0; while bridge_listening && [ $i -lt 50 ]; do "
            "i=$((i + 1)); sleep 0.1; done; "
            "if ! test -s /run/clawtune/prewarmed; then "
            "rm -f /run/clawtune/guest-collector.sock "
            "/run/clawtune/guest-collector.token "
            "/var/log/clawtune-guest-collector.unavailable; fi; "
        )
    progress_check = (
        "/usr/local/bin/tool-bridge --self-test | grep -q '\"progress_events\":true' || "
        "{ echo 'Toolbridge lacks execution progress events; rebuild the Tool image with clawbox experiment images' >&2; exit 1; }; "
    ) if require_progress_events else ""
    tool_progress_signal_check = (
        "/usr/local/bin/tool-bridge --self-test | grep -q '\"tool_progress_signals\":true' || "
        "{ echo 'ToolBridge cannot supervise command-native Tool progress; rebuild the selected Tool images with the current ClawBox source' >&2; exit 1; }; "
    ) if require_tool_progress_signals else ""
    drain_check = (
        "/usr/local/bin/tool-bridge --self-test | grep -q '\"collector_drain_zero\":true' || "
        "{ echo 'ToolBridge cannot use a zero collector delay; set execution.guest_collector_drain_ms to 1 or rebuild the Tool image with clawbox experiment images --role sandbox' >&2; exit 1; }; "
    ) if guest_collector_drain_ms == 0 else ""
    # Explicit package-cache settings apply with either network policy. Without
    # an explicit proxy, open VMs use their normal network path.
    apt_proxy_setup = (
        "rm -f /etc/apt/apt.conf.d/01clawbox-package-cache; "
        if allow_internet_access else ""
    )
    if apt_cache_proxy_url:
        directive = f'Acquire::http::Proxy "{apt_cache_proxy_url}";\n'
        apt_proxy_setup = (
            "mkdir -p /etc/apt/apt.conf.d; "
            f"printf %s {shlex.quote(directive)} "
            "> /etc/apt/apt.conf.d/01clawbox-package-cache; "
        )
    # Do not query a stale cache in addition to PyPI: pip considers every
    # configured index and a slow extra index can delay every resolution. The
    # cache is therefore the sole index when explicitly configured.
    pypi_environment = (
        "PIP_INDEX_URL=https://pypi.org/simple "
        if allow_internet_access else ""
    )
    if pypi_cache_index_url:
        pypi_host = urllib.parse.urlsplit(pypi_cache_index_url).hostname
        if not pypi_host:
            raise ValueError("PyPI cache index URL has no host")
        pypi_environment = (
            f"PIP_INDEX_URL={shlex.quote(pypi_cache_index_url)} "
            f"PIP_TRUSTED_HOST={shlex.quote(pypi_host)} "
        )
    # A nested login shell sources /etc/profile and can undo the testbed
    # PATH exported by the replay launcher. Keep explicit interpreter paths
    # and the original command intact. Resolve the guest PATH at login.
    profile = 'export PYTHONHASHSEED=0'
    login_setup = ''
    if replay_system_python and not replay_testbed:
        raise ValueError('system Python requires a recorded /testbed replay')
    if replay_testbed:
        profile += f'\nexport PATH={_SYSTEM_PATH}' if replay_system_python else (
            '\nif [ -x /opt/conda/envs/testbed/bin/python3 ]; then\n'
            '  case "${PATH-}:" in\n'
            '    /opt/conda/envs/testbed/bin:*) ;;\n'
            '    *) export PATH="/opt/conda/envs/testbed/bin${PATH:+:$PATH}" ;;\n'
            '  esac\n'
            'fi'
        )
        # Some SWE images install a root login profile that resets PATH
        # *after* /etc/profile.d runs. Preserve its other lines and avoid
        # creating a new file that would mask .profile on other images.
        login_setup = (
            "if [ -f /root/.bash_profile ] && [ ! -L /root/.bash_profile ] && "
            "grep -Fqx 'export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' "
            "/root/.bash_profile && "
            "! grep -Fqx '. /etc/profile.d/clawbox-experiment.sh' /root/.bash_profile; then "
            "printf '\\n%s\\n' '. /etc/profile.d/clawbox-experiment.sh' >> /root/.bash_profile; fi; "
        )
    checks = (
        "set -eu; "
        + ("test -x /usr/bin/python3 || { echo 'Selected replay needs /usr/bin/python3 in the Tool image' >&2; exit 1; }; "
           if replay_system_python else "")
        + "bridge_listening() { awk '$2 ~ /:08AE$/ && $4 == \"0A\" "
        "{ found=1 } END { exit !found }' /proc/net/tcp /proc/net/tcp6; }; "
        + progress_check
        + tool_progress_signal_check
        + drain_check
        + kb_check
        + "kernel_source=/lib/modules/$(uname -r)/build; test -d \"$kernel_source\"; "
        + "zcat /proc/config.gz | cmp -s - \"$kernel_source/.config\" || "
        "{ echo 'Guest kernel/header configuration mismatch; rebuild with clawbox experiment images' >&2; exit 1; }; "
    )
    if probe_only:
        if restart:
            raise ValueError('read-only bridge probe cannot restart')
        apt_file = '/etc/apt/apt.conf.d/01clawbox-package-cache'
        apt_check = f'test ! -e {apt_file}; ' if allow_internet_access else ''
        if apt_cache_proxy_url:
            apt_check = f'printf %s {shlex.quote(directive)} | cmp -s - {apt_file}; '
        return (
            checks + apt_check
            + f"printf '%s\\n' {shlex.quote(profile)} | cmp -s - /etc/profile.d/clawbox-experiment.sh; "
            + 'cd /run/clawbox-ssh; '
            'for key in host_key authorized_key; do '
            'test -s "$key"; test ! -L "$key"; test "$(stat -c %a "$key")" = 600; done; '
            'printf %s "$CLAWBOX_TOOL_HOST_KEY_B64" | base64 -d | cmp -s - host_key; '
            'printf %s "$CLAWBOX_TOOL_AUTHORIZED_KEY_B64" | base64 -d | cmp -s - authorized_key; '
            'bridge_listening; pgrep -x tool-bridge >/dev/null; '
            'test -S /run/clawtune/guest-collector.sock; '
            "grep -q 'guest collector ready' /var/log/tool-bridge.log; "
            'printf bridge-ready-v1'
        )
    return (
        checks
        + apt_proxy_setup
        + "mkdir -p /etc/profile.d; "
        f"printf '%s\\n' {shlex.quote(profile)} > /etc/profile.d/clawbox-experiment.sh; "
        + login_setup
        + "mkdir -p /run/clawbox-ssh; "
        "printf '%s' \"$CLAWBOX_TOOL_HOST_KEY_B64\" | base64 -d > /run/clawbox-ssh/host_key; "
        "printf '%s' \"$CLAWBOX_TOOL_AUTHORIZED_KEY_B64\" | base64 -d > /run/clawbox-ssh/authorized_key; "
        "chmod 600 /run/clawbox-ssh/host_key /run/clawbox-ssh/authorized_key; "
        + restart_command
        + "if ! bridge_listening; then "
        "nohup env TOOL_BRIDGE_HOST_KEY=/run/clawbox-ssh/host_key "
        "TOOL_BRIDGE_AUTHORIZED_KEY=/run/clawbox-ssh/authorized_key "
        "TOOL_BRIDGE_LISTEN=0.0.0.0:2222 "
        f"TOOL_EXEC_TIMEOUT_SECONDS={int(command_timeout_seconds)} "
        f"CLAWBOX_GUEST_COLLECTOR_DRAIN_MS={int(guest_collector_drain_ms)} "
        + pypi_environment
        + "".join(f"{key}={shlex.quote(value)} " for key, value in (knowledge_environment or {}).items())
        + "PYTHONHASHSEED=0 "
        "CLAWTUNE_GUEST_COLLECTOR_HELPER=/opt/clawtune-guest/tools/guest_collector_server.py "
        "CLAWTUNE_GUEST_COLLECTOR_PYTHON=/opt/clawtune/venv/bin/python "
        "PYTHONPATH=/opt/clawbox:/opt/clawtune-guest/services/sidecar/src "
        "XDG_CACHE_HOME=/opt/clawtune/cache "
        "BCC_KERNEL_SOURCE=\"$kernel_source\" "
        "/usr/local/bin/tool-bridge </dev/null >/var/log/tool-bridge.log 2>&1 & "
        "fi; "
        "ready=0; i=0; while [ $i -lt 400 ]; do "
        "if bridge_listening; then ready=1; break; fi; "
        "i=$((i + 1)); sleep 0.1; done; "
        "if [ $ready -ne 1 ] || ! test -S /run/clawtune/guest-collector.sock "
        "|| ! grep -q 'guest collector ready' /var/log/tool-bridge.log; then "
        "cat /var/log/tool-bridge.log >&2 || true; exit 1; fi"
    )


def run_openclaw(*, prompt: str, session_id: str, configuration: dict,
                 ssh: NativeSSHConfig, policy_control: Any,
                 runtime_executor: Any, output_dir: Path, timeout_seconds: int | None,
                 model_gateway: Any | None = None,
                 prediction_manifest: dict[str, dict[str, Any]] | None = None,
                 resident_poll: Callable[[str, float], CommandResult | None] | None = None,
                 resident_wait: Callable[[str, float], CommandResult | None] | None = None,
                 resident_file_nonempty: Callable[[str, float], bool | None] | None = None,
                 resident_file_check: Callable[[str, float], bool | None] | None = None,
                 completion_wait: Callable[[str, float], bool] | None = None,
                 checkpoint_relay: bool = False,
                 diagnostic_artifacts: bool = False,
                 startup_begin: Callable[[], None] | None = None,
                 startup_wait: Callable[[], None] | None = None,
                 startup_event: Callable[[dict[str, Any]], None] | None = None,
                 cancelled: Callable[[], bool] | None = None) -> dict:
    """Run OpenClaw while every agent tool operation uses its SSH sandbox."""
    executable = str(configuration.get("openclaw_bin") or "openclaw")
    completion_notifications = configuration.get('runtime_completion_notifications', True)
    if not isinstance(completion_notifications, bool):
        raise ValueError('runtime_completion_notifications must be a boolean')
    notify_completion = (completion_notifications and completion_wait is not None
                         and resident_file_check is not None and resident_poll is not None
                         and resident_wait is None)
    clawtune_plugin = "/opt/clawtune/packages/clawtune-plugin"
    base_url = str(configuration.get("base_url") or "")
    model = str(configuration.get("model") or "")
    repository = str(configuration.get("repository") or "unknown")
    key_env = str(configuration.get("api_key_env", "OPENCLAW_API_KEY"))
    if not _ENV_NAME.fullmatch(key_env):
        raise ValueError("api_key_env must be a valid environment variable name")
    api_key = os.environ.get(key_env, "")
    if not prompt.strip():
        raise ValueError("OpenClaw workload case requires a non-empty prompt")
    if not model:
        raise ValueError("OpenClaw requires a model")
    if model_gateway is None and (not base_url or not api_key):
        raise ValueError(f"OpenClaw requires base_url, model, and credential environment {key_env}")
    gateway_key_env = "CLAWBOX_MODEL_GATEWAY_TOKEN"
    upstream_url = model_gateway.url if model_gateway is not None else base_url
    upstream_key_env = gateway_key_env if model_gateway is not None else key_env
    transport_timeout_seconds = (
        None if timeout_seconds is None
        else min(86400, max(120, int(timeout_seconds) + 60))
    )
    # Admission can queue for the entire arm. Command timeout starts after admission.
    admission_timeout_seconds = max(3600, int(timeout_seconds or 0) + 60)
    tool_timeout_seconds = int(configuration.get("command_timeout_seconds") or 300)
    if tool_timeout_seconds < 1:
        raise ValueError("command_timeout_seconds must be positive")
    trace_content_retention = configuration.get(
        "runtime_trace_content_retention", "failures",
    )
    if trace_content_retention not in {"failures", "all"}:
        raise ValueError("runtime_trace_content_retention must be failures or all")
    runtime_log_retention = configuration.get("runtime_log_retention", "failures")
    if runtime_log_retention not in {"failures", "all"}:
        raise ValueError("runtime_log_retention must be failures or all")
    retain_resource_timelines = configuration.get(
        "retain_tool_resource_timelines", False,
    )
    if not isinstance(retain_resource_timelines, bool):
        raise ValueError("retain_tool_resource_timelines must be a boolean")
    full_trace_content = trace_content_retention == "all"
    trace_flush_span_start = configuration.get("runtime_trace_flush_span_start", False)
    if not isinstance(trace_flush_span_start, bool):
        raise ValueError("runtime_trace_flush_span_start must be a boolean")
    fast_module_resolution = configuration.get("runtime_fast_module_resolution", True)
    if not isinstance(fast_module_resolution, bool):
        raise ValueError("runtime_fast_module_resolution must be a boolean")
    node_compile_cache = configuration.get("runtime_node_compile_cache", False)
    if not isinstance(node_compile_cache, bool):
        raise ValueError("runtime_node_compile_cache must be a boolean")
    workdir_validation = configuration.get('runtime_workdir_validation', 'root_once')
    if workdir_validation not in {'root_once', 'per_call'}:
        raise ValueError('runtime_workdir_validation must be root_once or per_call')
    signal_validation = configuration.get('runtime_signal_validation', 'compiled')
    if signal_validation not in {'compiled', 'python'}:
        raise ValueError('runtime_signal_validation must be compiled or python')
    trace_message_limit = 67_108_864 if full_trace_content else 131_072
    trace_string_limit = 67_108_864 if full_trace_content else 16_384
    trace_tool_output_limit = 67_108_864 if full_trace_content else 65_536
    startup_value = configuration.get("runtime_startup_timeout_seconds", 60)
    if (isinstance(startup_value, bool) or not isinstance(startup_value, int)
            or not 1 <= startup_value <= 3600):
        raise ValueError("runtime_startup_timeout_seconds must be an integer from 1 to 3600")
    startup_timeout_seconds = startup_value
    completion_watch_seconds = configuration.get("runtime_completion_watch_seconds", 10)
    if (isinstance(completion_watch_seconds, bool)
            or not isinstance(completion_watch_seconds, (int, float))
            or not 1 <= completion_watch_seconds <= 60):
        raise ValueError("runtime_completion_watch_seconds must be between 1 and 60 seconds")
    exec_yield_value = configuration.get("openclaw_exec_yield_ms")
    exec_yield_ms: int | None = None
    exec_yield_export = ""
    if exec_yield_value is not None:
        if isinstance(exec_yield_value, bool):
            raise ValueError("openclaw_exec_yield_ms must be an integer from 10 to 120000")
        try:
            exec_yield_ms = int(exec_yield_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "openclaw_exec_yield_ms must be an integer from 10 to 120000"
            ) from exc
        if str(exec_yield_ms) != str(exec_yield_value).strip() or not 10 <= exec_yield_ms <= 120000:
            raise ValueError("openclaw_exec_yield_ms must be an integer from 10 to 120000")
        exec_yield_export = f"OPENCLAW_BASH_YIELD_MS={exec_yield_ms} "
    if "api_key" in configuration:
        raise ValueError("OpenClaw API keys must come from an environment variable")
    if not ssh.sandbox_id:
        raise ValueError("native SSH requires the intended Tool sandbox_id")
    host_key_alias = ssh.host_key_alias.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", host_key_alias):
        raise ValueError("native SSH host_key_alias is not safe")

    home = f"/state/openclaw/{session_id}"
    # OPENCLAW_HOME is an effective home, not the state directory. Preserve
    # the state path used by the previous native onboard invocation.
    openclaw_state_dir = f"{home}/.openclaw/.openclaw"
    openclaw_config_file = f"{openclaw_state_dir}/openclaw.json"
    # Record and replay use the same runtime setup and task instruction.
    runtime_workspace = "/workspace"
    openclaw_model = model
    trace_dir = f"/state/clawtune/{session_id}/traces"
    ssh_dir = f"{home}/ssh"
    ssh_control_dir = "/tmp/clawbox-ssh-" + hashlib.sha256(
        session_id.encode()
    ).hexdigest()[:16]
    identity_file = f"{ssh_dir}/id_ed25519"
    known_hosts_file = f"{ssh_dir}/known_hosts"
    launcher_dir = f"{home}/bin"
    timed_sidecar_file = f"{launcher_dir}/timed-clawtune-sidecar.py"
    sidecar_timing_file = f"{home}/logs/sidecar-startup-timing.json"
    auth_preload_file = f"{launcher_dir}/openclaw-auth.mjs"
    ssh_launcher = f"{launcher_dir}/ssh"
    real_ssh = openclaw_real_ssh_path(session_id)
    agent_pid_file = f"{home}/agent.pid"
    agent_stdout_file = f"{home}/logs/agent.stdout"
    agent_stderr_file = f"{home}/logs/agent.stderr"
    agent_exit_file = f"{home}/completion/agent.exit"
    completion_notify_file = f"{launcher_dir}/runtime-complete.py"
    policy_audit_file = f"{home}/logs/policy-ssh.jsonl"
    replay_mode = getattr(getattr(model_gateway, "gateway", None), "mode", None) in {"replay", "serving_sim"}
    system_python = configuration.get('replay_system_python', False)
    if system_python and not (replay_mode and ssh.workspace_root == '/testbed'):
        raise ValueError('system Python requires a recorded /testbed replay')
    subagents = bool(configuration.get('subagents', False))
    if subagents and (replay_mode or not configuration.get('host_live')):
        raise ValueError('subagents require live API execution and host-live prediction')
    if subagents and timeout_seconds is None:
        raise ValueError('subagents require the experiment arm timeout')
    gateway_pid_file = f"{home}/gateway.pid"
    tool_home = str(configuration.get("openclaw_tool_home", "/root"))
    if not tool_home.startswith("/") or "\x00" in tool_home:
        raise ValueError("openclaw_tool_home must be an absolute Tool VM path")
    control_persist_seconds = configuration.get('policy_ssh_control_persist_seconds', 60)
    if (isinstance(control_persist_seconds, bool)
            or not isinstance(control_persist_seconds, int)
            or not 0 <= control_persist_seconds <= 300):
        raise ValueError('policy_ssh_control_persist_seconds must be an integer from 0 to 300')
    relay_script_file = f"{launcher_dir}/model-relay.py"
    relay_pid_file = f"{home}/model-relay.pid"
    prediction_file = f"/state/clawtune/{session_id}/runtime-predictions.json"
    prefix = (
        f"export HOME={shlex.quote(home)} OPENCLAW_HOME={shlex.quote(home + '/.openclaw')} "
        f"OPENCLAW_STATE_DIR={shlex.quote(openclaw_state_dir)} "
        f"OPENCLAW_CONFIG_PATH={shlex.quote(openclaw_config_file)} "
        f"PATH={shlex.quote(launcher_dir)}:$PATH "
        f"CLAWBOX_POLICY_CONTROL_URL={shlex.quote(policy_control.url)} "
        # OpenClaw intentionally removes inherited *_TOKEN variables before
        # spawning its SSH backend. This per-session capability is not an LLM
        # provider credential; use a name that survives the installed
        # backend's environment sanitizer.
        f"CLAWTUNE_RUNTIME_ID={shlex.quote(session_id)} "
        f"CLAWTUNE_GATEWAY_ID={shlex.quote(session_id)} "
        f"CLAWBOX_POLICY_CONTROL_AUTH={shlex.quote(policy_control.token)} "
        f"CLAWBOX_POLICY_CONTROL_TOKEN={shlex.quote(policy_control.token)} "
        f"CLAWBOX_POLICY_SESSION_ID={shlex.quote(session_id)} "
        f"CLAWBOX_POLICY_AUDIT_FILE={shlex.quote(policy_audit_file)} "
        f"CLAWBOX_TOOL_TIMEOUT_SECONDS={tool_timeout_seconds} "
        f"CLAWBOX_POLICY_ADMISSION_TIMEOUT_SECONDS={admission_timeout_seconds} "
        f"CLAWBOX_REPLAY_NO_AUTO_COMPACTION={int(replay_mode)} "
        f"CLAWBOX_REPLAY_NO_REMOTE_SKILLS={int(replay_mode)} "
        f"CLAWBOX_REPLAY_TESTBED={int(replay_mode and ssh.workspace_root == '/testbed')} "
        f"CLAWBOX_REPLAY_SYSTEM_PATH={_SYSTEM_PATH if system_python else ''} "
        f"CLAWBOX_REAL_SSH={shlex.quote(real_ssh)} "
        "CLAWBOX_POLICY_REQUIRE_ENVELOPE=1 "
        f"CLAWBOX_RUNTIME_PREDICTION_FILE={shlex.quote(prediction_file)} "
        f"CLAWBOX_TOOL_SANDBOX_ID={shlex.quote(ssh.sandbox_id)} "
        f"CLAWBOX_SSH_HOST_KEY_ALIAS={shlex.quote(host_key_alias)} "
        f"CLAWBOX_SSH_CONTROL_DIR={shlex.quote(ssh_control_dir)} "
        f"CLAWBOX_SSH_CONTROL_PERSIST_SECONDS={control_persist_seconds} "
        + exec_yield_export
        + f"CLAWTUNE_RUN_ID={shlex.quote(session_id)} CLAWTUNE_SESSION_ID={shlex.quote(session_id)}; "
    )
    # Apply --import only to the native agent launch. The preload restores
    # inherited NODE_OPTIONS before OpenClaw can spawn any child processes.
    # OpenClaw otherwise respawns Node merely to set this same warning flag,
    # loading its CLI module graph twice on every fresh Runtime VM.
    # Fresh session VMs run one agent process; persisting its compiled modules
    # adds writes without benefiting that process. Keep an explicit opt-in for
    # experiments with a prepared cache in the Runtime template.
    agent_prefix = prefix + f'export CLAWBOX_RUNTIME_WORKDIR_VALIDATION={workdir_validation}; ' + (
        'unset NODE_DISABLE_COMPILE_CACHE; ' if node_compile_cache
        else 'export NODE_DISABLE_COMPILE_CACHE=1; '
    ) + (
        'export NODE_OPTIONS="${NODE_OPTIONS-} --disable-warning=ExperimentalWarning"; '
        'export CLAWBOX_OPENCLAW_NODE_OPTIONS_SET="${NODE_OPTIONS+x}" '
        'CLAWBOX_OPENCLAW_NODE_OPTIONS="${NODE_OPTIONS-}"; '
        'export NODE_OPTIONS="${NODE_OPTIONS-} --import='
        + urllib.parse.quote(auth_preload_file, safe="/") + '"; '
    )

    def emit_startup_stage(
        stage: str, started: float, *, status: str = "ok",
        details: dict[str, Any] | None = None,
    ) -> None:
        if startup_event is not None:
            startup_event({
                "event": "openclaw_startup_stage",
                "session_id": session_id,
                "stage": stage,
                "status": status,
                "duration_seconds": max(0.0, time.monotonic() - started),
                **({"guest_timing": details} if details is not None else {}),
            })

    def invoke(args: list[str], *, input_value: str | None = None,
               pid_file: str | None = None,
               startup_stage: str | None = None,
               allow_failure: bool = False) -> CommandResult:
        if input_value is not None and pid_file is not None:
            raise ValueError("pid_file cannot be combined with stdin input")
        argv = " ".join(
            f'"${{{item.removeprefix("$ENV:")}}}"' if item.startswith("$ENV:")
            else shlex.quote(item) for item in [executable, *args]
        )
        if input_value is not None:
            encoded = base64.b64encode(input_value.encode()).decode()
            command = agent_prefix + f"printf %s {shlex.quote(encoded)} | base64 -d | {argv}"
        elif pid_file is not None:
            command = agent_prefix + f"printf '%s\\n' $$ > {shlex.quote(pid_file)}; exec {argv}"
        else:
            command = agent_prefix + argv
        started = time.monotonic()
        try:
            result = runtime_executor.execute(command, timeout_seconds or 300)
        except BaseException:
            if startup_stage is not None:
                emit_startup_stage(startup_stage, started, status="error")
            raise
        if startup_stage is not None:
            emit_startup_stage(
                startup_stage, started,
                status="ok" if result.exit_code == 0 else "error",
            )
        if result.exit_code and not allow_failure:
            raise RuntimeError(f"OpenClaw Runtime VM command failed: {result.stderr[-2000:]}")
        return result

    private_b64 = base64.b64encode(ssh.identity_private_key.encode()).decode()
    # Older Runtime images do not carry the ClawTune state initializer at
    # /usr/local/bin.  Ship the versioned helper with the Runtime setup so
    # experiments remain self-contained while still using ClawTune's native
    # StateStore/initialize_state implementation.
    init_state_file = f"{home}/initialize-clawtune-state.py"
    init_state_source = Path(__file__).resolve().parents[2] / "scripts" / "initialize-clawtune-state.py"
    init_state_b64 = base64.b64encode(init_state_source.read_bytes()).decode()
    timed_sidecar_source = Path(__file__).resolve().parents[2] / "scripts" / "timed-clawtune-sidecar.py"
    timed_sidecar_b64 = base64.b64encode(
        timed_sidecar_source.read_text(encoding="utf-8").replace("\r\n", "\n").encode()
    ).decode()
    _user, host, port = split_native_ssh_target(ssh.target)
    known_host = f"{host_key_alias} {ssh.host_public_key.strip()}\n"
    known_b64 = base64.b64encode(known_host.encode()).decode()
    # Ship the policy shim used by this worker. Runtime images are reusable;
    # their baked /usr/local/bin/ssh may implement an older request schema.
    policy_ssh_source = (
        Path(__file__).resolve().parents[2] / "scripts" / "clawbox-policy-ssh.py"
    )
    # This repository may be checked out with CRLF on the control host. The
    # launcher runs through its shebang in a Linux Runtime VM, so normalize
    # the per-session copy while packaging it.
    launcher_source = policy_ssh_source.read_text(encoding="utf-8").replace(
        "\r\n", "\n"
    ).encode()
    launcher_b64 = base64.b64encode(launcher_source).decode()
    compiler_source = Path(__file__).resolve().parents[2] / 'scripts/compile-policy-ssh.py'
    compiler_b64 = base64.b64encode(compiler_source.read_bytes()).decode()
    compiler_file = launcher_dir + '/compile-policy-ssh.py'
    preload_enabled = configuration.get('policy_ssh_preload', True)
    if not isinstance(preload_enabled, bool):
        raise ValueError('policy_ssh_preload must be a boolean')
    console_mode = configuration.get('clawtune_console_mode', 'quiet')
    if console_mode not in ('quiet', 'verbose'):
        raise ValueError('clawtune_console_mode must be quiet or verbose')
    preload_file = launcher_dir + '/policy-preload.py'
    preload_source = Path(__file__).resolve().parents[2] / 'scripts/clawbox-policy-preload.py'
    preload_b64 = base64.b64encode(preload_source.read_bytes()).decode() if preload_enabled else ''
    client_source = preload_source.with_suffix('.c')
    client_file = launcher_dir + '/' + client_source.name
    client_b64 = base64.b64encode(client_source.read_bytes()).decode() if preload_enabled else ''
    completion_setup = ''
    if notify_completion:
        notify_source = Path(__file__).resolve().parents[2] / 'scripts/clawbox-runtime-complete.py'
        notify_b64 = base64.b64encode(notify_source.read_bytes()).decode()
        completion_setup = (f'printf %s {shlex.quote(notify_b64)} | base64 -d > '
                            f'{shlex.quote(completion_notify_file)}; ')
    relay_b64 = base64.b64encode(RUNTIME_MODEL_RELAY_SCRIPT.encode()).decode()
    relay_setup = ""
    sidecar_upstream_url = upstream_url
    if checkpoint_relay:
        if model_gateway is None:
            raise ValueError("checkpoint model relay requires managed ModelGateway")
        sidecar_upstream_url = f"http://127.0.0.1:{RELAY_PORT}/v1"
        relay_setup = (
            f"printf %s {shlex.quote(relay_b64)} | base64 -d > "
            f"{shlex.quote(relay_script_file)}; "
            f"chmod 700 {shlex.quote(relay_script_file)}; "
            f"nohup env CLAWBOX_RELAY_UPSTREAM={shlex.quote(upstream_url)} "
            f"CLAWBOX_RELAY_TOKEN=\"${{{upstream_key_env}}}\" "
            f"CLAWBOX_RELAY_PORT={RELAY_PORT} "
            f"CLAWBOX_RELAY_TIMEOUT_SECONDS={transport_timeout_seconds} "
            f"/opt/clawtune/venv/bin/python {shlex.quote(relay_script_file)} </dev/null "
            f">{shlex.quote(home + '/logs/model-relay.log')} 2>&1 & "
            f"echo $! >{shlex.quote(relay_pid_file)}; "
        )
    encoded_predictions = base64.b64encode(json.dumps(
        prediction_manifest or {}, sort_keys=True, separators=(",", ":"),
    ).encode()).decode()
    setup_started = time.monotonic()
    try:
        setup = runtime_executor.execute(
            prefix
        + f"mkdir -p {shlex.quote(runtime_workspace)} {shlex.quote(trace_dir + '/tool-resource')} "
        + f"{shlex.quote(ssh_control_dir)} "
        + f"{shlex.quote(launcher_dir)} "
        + f"{shlex.quote(home + '/logs')} {shlex.quote(ssh_dir)}; "
        + f"printf %s {shlex.quote(private_b64)} | base64 -d > {shlex.quote(identity_file)}; "
        + f"printf %s {shlex.quote(known_b64)} | base64 -d > {shlex.quote(known_hosts_file)}; "
        + f"printf %s {shlex.quote(launcher_b64)} | base64 -d > {shlex.quote(ssh_launcher + '.py')}; "
        + f"printf %s {shlex.quote(compiler_b64)} | base64 -d > {shlex.quote(compiler_file)}; "
        + (f"printf %s {shlex.quote(preload_b64)} | base64 -d > {shlex.quote(preload_file)}; "
           f"printf %s {shlex.quote(client_b64)} | base64 -d > {shlex.quote(client_file)}; "
           if preload_enabled else '')
        + f"python3 -S {shlex.quote(compiler_file)} {shlex.quote(ssh_launcher + '.py')} "
          f"{shlex.quote(ssh_launcher)} "
        + (shlex.quote(preload_file) + f" {startup_timeout_seconds}" if preload_enabled else '') + " || exit $?; "
        + completion_setup
        # OpenClaw uses two SSH paths: backend preparation resolves
        # /usr/local/bin/ssh, while Agent exec calls resolve /usr/bin/ssh.
        # Preserve the real client under this session before replacing both
        # entry points. Otherwise only the first call reaches admission and a
        # concurrent/full replay silently bypasses the policy controller.
        + f"install -m 0755 /usr/bin/ssh {shlex.quote(real_ssh)}; "
        + f"install -m 0755 {shlex.quote(ssh_launcher)} /usr/local/bin/ssh; "
        + f"install -m 0755 {shlex.quote(ssh_launcher)} /usr/bin/ssh; "
        + f"printf %s {shlex.quote(init_state_b64)} | base64 -d > {shlex.quote(init_state_file)}; "
        + f"printf %s {shlex.quote(timed_sidecar_b64)} | base64 -d > {shlex.quote(timed_sidecar_file)}; "
        + f"test -d {shlex.quote(clawtune_plugin)}; "
        + relay_setup
        + f"chmod 700 {shlex.quote(ssh_launcher)} {shlex.quote(init_state_file)} {shlex.quote(timed_sidecar_file)}; "
        + f"chmod 700 {shlex.quote(ssh_dir)}; "
        + f"chmod 700 {shlex.quote(ssh_control_dir)}; "
        + f"chmod 600 {shlex.quote(identity_file)} {shlex.quote(known_hosts_file)}; "
        + f"printf %s {shlex.quote(encoded_predictions)} | base64 -d > {shlex.quote(prediction_file)}; "
        + (f"/opt/clawtune/venv/bin/python {shlex.quote(init_state_file)} --state {shlex.quote(trace_dir + '/tool-resource')} --owner {shlex.quote(session_id)} || exit $?; "
           if not configuration.get('host_live') else '')
        + (f"export CLAWTUNE_HOST_KB_ENDPOINT={shlex.quote(policy_control.url)} "
           f"CLAWTUNE_HOST_KB_TOKEN={shlex.quote(policy_control.token)} "
           f"CLAWTUNE_HOST_KB_SESSION_ID={shlex.quote(session_id)} "
           f"CLAWTUNE_HOST_KB_TIMEOUT_SECONDS={configuration['kb_http_timeout_seconds']}; "
           if configuration.get('host_live') else '')
        + "export CLAWTUNE_POLICY=observe-only "
        + f"CLAWBOX_RUNTIME_SIGNAL_VALIDATION={signal_validation} "
        + f"CLAWTUNE_TRACE_DIR={shlex.quote(trace_dir)} "
        + f"CLAWTUNE_TOOL_RESOURCE_ARTIFACT_DIR={shlex.quote(trace_dir + '/tool-resource')} "
        + "CLAWTUNE_TOOL_RESOURCE_EBPF_ENABLED=false "
        + "CLAWTUNE_TOOL_RESOURCE_EBPF_REQUIRED=false "
        + "CLAWTUNE_TOOL_RESOURCE_MEMORY_MEASUREMENT=cgroup_v2_environment_union_v1 "
        + f"CLAWTUNE_REPO_KEY={shlex.quote(repository)} "
        + f"CLAWTUNE_TOOL_RESOURCE_REPO={shlex.quote(repository)} "
        + f"CLAWTUNE_TRACE_INCLUDE_LLM_MESSAGES={'true' if full_trace_content else 'false'} "
        + f"CLAWTUNE_TRACE_INCLUDE_MODEL_OUTPUTS={'true' if full_trace_content else 'false'} "
        + f"CLAWTUNE_TRACE_INCLUDE_RESOURCE_TIMELINE={'true' if retain_resource_timelines else 'false'} "
        + f"CLAWTUNE_TRACE_TOOL_OUTPUT_RETENTION={'all' if full_trace_content else 'failures'} "
        + f"CLAWTUNE_TRACE_MAX_MESSAGES_BYTES={trace_message_limit} "
        + f"CLAWTUNE_LLM_UPSTREAM_BASE_URL={shlex.quote(sidecar_upstream_url)} "
        + f"CLAWTUNE_LLM_UPSTREAM_API_KEY=\"${{{upstream_key_env}}}\" "
        + f"CLAWTUNE_LLM_PROXY_EXPOSE_MODEL={shlex.quote(openclaw_model)} "
        + f"CLAWTUNE_LLM_PROXY_UPSTREAM_MODEL={shlex.quote(model)}; "
        + "nohup env XDG_CACHE_HOME=/opt/clawtune/cache "
        + "PYTHONPATH=/opt/clawbox:/opt/clawtune/services/sidecar/src "
        # Cube command processes do not inherit Dockerfile ENV values from
        # the template entrypoint. Point the sidecar at the immutable seed
        # explicitly so it can use the prepared image-layer cache.
        + "CLAWTUNE_KB_SEED=/opt/clawtune/cold-start/tool-resource "
        + f"/opt/clawtune/venv/bin/python {shlex.quote(timed_sidecar_file)} "
        + f"--host 127.0.0.1 --port 8765 --timing-output {shlex.quote(sidecar_timing_file)} "
        + f">{shlex.quote(home + '/logs/sidecar.log')} 2>&1 & "
        + f"echo $! >{shlex.quote(home + '/sidecar.pid')}",
            max(30, startup_timeout_seconds + 10),
        )
    except BaseException:
        emit_startup_stage("runtime_setup", setup_started, status="error")
        raise
    emit_startup_stage(
        "runtime_setup", setup_started,
        status="ok" if setup.exit_code == 0 else "error",
    )
    if setup.exit_code:
        raise RuntimeError(f"ClawTune sidecar setup failed: {setup.stderr[-2000:]}")
    if startup_begin is not None:
        startup_begin()
    relay_ready = (
        f"curl --max-time 2 -fsS http://127.0.0.1:{RELAY_PORT}/healthz >/dev/null 2>&1 && "
        if checkpoint_relay else ""
    )
    ready_started = time.monotonic()
    try:
        ready = runtime_executor.execute(
            prefix + f"deadline=$(( $(date +%s) + {startup_timeout_seconds} )); "
            + "delay=0.025; while [ $(date +%s) -lt $deadline ]; do " + relay_ready
            + "if curl --max-time 2 -fsS http://127.0.0.1:8765/health/ready "
            + f">/dev/null 2>&1; then cat {shlex.quote(sidecar_timing_file)}; exit 0; fi; "
            + 'sleep "$delay"; case "$delay" in 0.025) delay=0.050;; *) delay=0.100;; esac; done; exit 1',
            startup_timeout_seconds + 10,
        )
        if ready.exit_code:
            raise RuntimeError("ClawTune sidecar did not become ready in the Runtime VM")
    except Exception:
        emit_startup_stage("sidecar_ready", ready_started, status="error")
        failure_home = output_dir / "openclaw" / session_id
        failure_home.mkdir(parents=True, exist_ok=True)
        # Keep the original startup failure even when the guest is too unhealthy
        # to return its log. Capture this before session cleanup destroys the VM.
        try:
            diagnostic = runtime_executor.execute(
                prefix + f"tail -c 65536 {shlex.quote(home + '/logs/sidecar.log')}", 10,
            )
            (failure_home / "sidecar-startup.log").write_text(
                diagnostic.stdout + diagnostic.stderr, encoding="utf-8",
            )
        except Exception as diagnostic_error:
            (failure_home / "sidecar-startup-unavailable.txt").write_text(
                str(diagnostic_error), encoding="utf-8",
            )
        raise
    guest_timing = None
    try:
        guest_timing = json.loads(ready.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        pass
    emit_startup_stage("sidecar_ready", ready_started, details=guest_timing)
    exec_tool_config: dict[str, object] = {
        "host": "sandbox", "security": "full", "ask": "off",
    }
    if transport_timeout_seconds is not None:
        # OpenClaw's timeout covers only the transport wrapper.  The wrapper
        # starts the user-visible Tool deadline after policy admission.
        exec_tool_config["timeoutSec"] = transport_timeout_seconds
    if exec_yield_ms is not None:
        # Set the OpenClaw configuration as well as the process environment.
        # The config is consumed directly by the exec tool factory and avoids
        # a load-dependent fallback to its 10-second default in long-lived or
        # restored Runtime processes.
        exec_tool_config["backgroundMs"] = exec_yield_ms
    provider_patch: dict[str, object] = {
        "baseUrl": "http://127.0.0.1:8765/v1",
        "api": "openai-completions",
        "apiKey": "VLLM_API_KEY",
        # Preserve the validated recording's request envelope: no reasoning
        # field, matching the previous patch after native onboarding.
        "models": [{
            "id": openclaw_model,
            "name": openclaw_model,
            "input": ["text"],
            "cost": {
                "input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0,
            },
            "contextWindow": 128000,
            "maxTokens": 8192,
        }],
    }
    if transport_timeout_seconds is not None:
        # Admission control can intentionally hold an already-issued model
        # request while earlier Tools release their memory reservations.
        provider_patch["timeoutSeconds"] = transport_timeout_seconds
    # Denying process is OpenClaw's native switch for synchronous exec. Preserve
    # background semantics whenever the recording contains evidence for them.
    tool_vm_tools = list(TOOL_VM_TOOLS)
    denied_tools = ["browser", "canvas", "nodes", "cron", "gateway"]
    if not replay_uses_background_execution(model_gateway):
        tool_vm_tools.remove("process")
        denied_tools.append("process")
    tool_environment = {"HOME": tool_home}
    if replay_mode:
        tool_environment["GIT_CONFIG_GLOBAL"] = "/run/clawbox-replay.gitconfig"
    native_config = {
        "auth": {"profiles": {"vllm:default": {"provider": "vllm", "mode": "api_key"}}},
        "session": {"dmScope": "per-channel-peer"},
        "gateway": {
            "mode": "local", "port": 18789, "bind": "loopback",
            "auth": {"mode": "token", "token": secrets.token_hex(24)},
            "tailscale": {"mode": "off", "resetOnExit": False},
        },
        "skills": {"install": {"nodeManager": "npm"}},
        "hooks": {"internal": {"entries": {"session-memory": {"enabled": True}}}},
        "agents": {"defaults": {"workspace": runtime_workspace,
            "model": {"primary": f"vllm/{openclaw_model}"}, "sandbox": {
            "mode": "all", "backend": "ssh", "scope": "shared", "workspaceAccess": "rw",
            # OpenClaw otherwise replaces HOME with the workspace. Its SSH
            # backend also consumes docker.env; preserve the Tool user's
            # configuration (notably Conda pins and Git identity).
            "docker": {"env": tool_environment},
            "ssh": {"target": ssh.target,
                    "workspaceRoot": ssh.workspace_root,
                    "identityFile": identity_file, "knownHostsFile": known_hosts_file,
                    "strictHostKeyChecking": True, "updateHostKeys": False},
        }}},
        "tools": {
            "profile": "coding",
            "allow": [*tool_vm_tools, *RUNTIME_LOCAL_TOOLS, *(SUBAGENT_TOOLS if subagents else ())],
            "deny": denied_tools,
            "exec": exec_tool_config,
            "elevated": {"enabled": False},
            "sandbox": {"tools": {
                "allow": [*tool_vm_tools, *(SUBAGENT_TOOLS if subagents else ())],
                "deny": denied_tools,
            }},
        },
        "models": {"mode": "merge", "providers": {"vllm": provider_patch}},
        "plugins": {
            "load": {"paths": [clawtune_plugin]},
            "entries": {"vllm": {"enabled": True}, "clawtune": {"enabled": True, "config": {
            "endpoint": "http://127.0.0.1:8765", "mode": "observe", "failOpen": False,
            "consoleMode": console_mode,
            "requireHostPrediction": bool(configuration.get('host_live')),
            **({"decisionTimeoutMs": int(float(configuration.get("kb_http_timeout_seconds", 30)) * 1000 + 1000)} if configuration.get("host_live") else {}),
            "executionBackend": "hook-only", "sandboxExecEnvelope": True,
            "sandboxExecPredictionModel": "lattice",
              "repo": repository,
            # OpenClaw resolves the configured sandbox backend after the
            # before_tool_call hook, so hook params without an explicit host
            # are reported as "gateway" even though execution is SSH-backed.
            # Tool-name filtering keeps Runtime-local web/memory tools out.
            "instrumentHosts": ["sandbox", "gateway"],
            "instrumentTools": list(TOOL_VM_TOOLS),
            "enableCgroup": False, "enableAffinity": False, "enableNuma": False,
            "autoStartSidecar": False, "securityBoundaryAccepted": True,
            "trace": {"schema_version": 6,
                      "include_raw_events": full_trace_content,
                      "include_llm_messages": full_trace_content,
                      "include_model_outputs": full_trace_content,
                      "include_tool_outputs": True,
                      "tool_output_retention": (
                          "all" if full_trace_content else "failures"
                      ),
                      "redact_sensitive_data": False, "flush_span_start": trace_flush_span_start,
                      "max_messages_bytes": trace_message_limit,
                      "max_string_bytes": trace_string_limit,
                      "max_tool_output_bytes": trace_tool_output_limit,
                      "trace_dir": trace_dir},
        }}}},
    }
    if subagents:
        native_config['agents']['defaults']['subagents'] = {
            'maxConcurrent': configuration.get('subagent_max_concurrent', 8),
            'maxSpawnDepth': configuration.get('subagent_max_spawn_depth', 1),
            'runTimeoutSeconds': timeout_seconds,
        }
    config_b64 = base64.b64encode(json.dumps(native_config).encode()).decode()
    auth_preload_b64 = base64.b64encode(openclaw_auth_preload(
        fast_module_resolution=fast_module_resolution,
        workdir_validation=workdir_validation,
    ).encode()).decode()
    config_started = time.monotonic()
    try:
        configured = runtime_executor.execute(
            prefix + "set -eu; umask 077; "
            + f"mkdir -p {shlex.quote(openclaw_state_dir)}; "
            + f"printf %s {shlex.quote(config_b64)} | base64 -d > "
            + f"{shlex.quote(openclaw_config_file)}; "
            + f"printf %s {shlex.quote(auth_preload_b64)} | base64 -d > "
            + shlex.quote(auth_preload_file),
            30,
        )
        if configured.exit_code:
            raise RuntimeError(
                "OpenClaw native config setup failed: " + configured.stderr[-2000:]
            )
    except BaseException:
        emit_startup_stage("openclaw_config", config_started, status="error")
        raise
    emit_startup_stage("openclaw_config", config_started)
    if subagents:
        # Embedded --local explicitly omits sessions_spawn in OpenClaw. Start
        # its native gateway inside this same Runtime, under the same config,
        # SSH routing, sidecar and experiment lifecycle.
        gateway_command = ' '.join(shlex.quote(x) for x in [executable, 'gateway', 'run', '--bind', 'loopback', '--port', '18789'])
        launch = runtime_executor.execute(agent_prefix +
            f"nohup {gateway_command} </dev/null >{shlex.quote(home + '/logs/gateway.log')} 2>&1 & "
            f"printf '%s\\n' $! > {shlex.quote(gateway_pid_file)}", 30)
        if launch.exit_code:
            raise RuntimeError('OpenClaw subagent gateway could not start: ' + launch.stderr[-1000:])
        ready_until = time.monotonic() + startup_timeout_seconds
        while True:
            health = invoke(['gateway', 'health', '--json'])
            if health.exit_code == 0:
                break
            if time.monotonic() >= ready_until:
                raise RuntimeError('OpenClaw subagent gateway health failed; inspect gateway.log: ' + health.stderr[-1000:])
            time.sleep(.5)
    def finish_startup(deadline: float | None = None) -> None:
        if startup_wait is not None:
            startup_wait()
        if overlap and cancelled is not None and cancelled():
            raise InterruptedError("OpenClaw Agent cancelled during startup")
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("OpenClaw detached Agent timed out during startup")
        if startup_event is not None:
            startup_event({
                "event": "agent_runnable",
                "session_id": session_id,
                "stage": "agent_runnable",
                "status": "ok",
            })

    # Only a detached local Agent can load modules while the worker joins
    # SSH warmup. Keep synchronous and shared-gateway launches in order.
    overlap = (resident_poll is not None and not subagents and model_gateway is not None
               and startup_begin is not None and startup_wait is not None)
    if not overlap:
        finish_startup()
    instruction = prompt
    agent_args = [
        "agent", *([] if subagents else ["--local"]), "--agent", "main", "--session-id", session_id,
        "--model", f"vllm/{openclaw_model}", "--message", instruction,
        "--timeout", str(timeout_seconds if timeout_seconds is not None else 0), "--json",
    ]
    root_started = time.monotonic()
    if resident_poll is None:
        if timeout_seconds is None:
            raise ValueError("unbounded agent execution requires detached Runtime polling")
        result = invoke(agent_args, pid_file=agent_pid_file, allow_failure=True)
        final_response_observed_unix_s = time.time()
        final_response_observed_monotonic_s = time.monotonic()
    else:
        argv = " ".join(shlex.quote(item) for item in [executable, *agent_args])
        body = (
            f"{argv}; status=$?; printf '%s\\n' \"$status\" > "
            f"{shlex.quote(agent_exit_file)}; "
            + (f'python3 {shlex.quote(completion_notify_file)} agent; ' if notify_completion else '')
            + 'exit "$status"'
        )
        launch_command = (
            agent_prefix
            + f"mkdir -p {shlex.quote(home + '/completion')}; "
            + f"rm -f {shlex.quote(agent_exit_file)} "
            + f"{shlex.quote(agent_stdout_file)} {shlex.quote(agent_stderr_file)}; "
            + f"nohup /bin/sh -c {shlex.quote(body)} </dev/null "
            + f">{shlex.quote(agent_stdout_file)} 2>{shlex.quote(agent_stderr_file)} & "
            + f"printf '%s\\n' $! > {shlex.quote(agent_pid_file)}"
        )
        gate = Future() if overlap else None
        if gate is not None:
            policy_control.set_startup_gate(gate)
            model_gateway.startup_gate = (gate, startup_event)
        launched = None
        try:
            launched = runtime_executor.execute(launch_command, 30)
            if launched.exit_code:
                raise RuntimeError(
                    f"OpenClaw Runtime VM launch failed: {launched.stderr[-2000:]}"
                )
            agent_started = time.monotonic()
            deadline = None if timeout_seconds is None else agent_started + timeout_seconds
            if gate is not None:
                emit_startup_stage("agent_launch", root_started)
                finish_startup(deadline)
        except BaseException as exc:
            if gate is not None:
                # Wake early requests and reject retries until session teardown.
                gate.set_exception(exc)
                if launched is not None and not launched.exit_code:
                    try:
                        resident_poll(f"kill -TERM $(cat {shlex.quote(agent_pid_file)}) 2>/dev/null || true", 10)
                    except Exception as cleanup_error:
                        exc.add_note(f"Agent stop failed during startup cleanup: {cleanup_error}")
            raise
        if gate is not None:
            gate.set_result(None)
            model_gateway.startup_gate = None
            policy_control.set_startup_gate(None)
        if notify_completion:
            from .runtime_completion import wait_runtime_completion
            try:
                wait_runtime_completion('agent', agent_exit_file, wait=completion_wait,
                    probe=resident_file_check, interval_seconds=float(completion_watch_seconds),
                    deadline=deadline, cancelled=cancelled,
                    event=(lambda row: startup_event({'session_id': session_id, **row})) if startup_event else None)
            except (TimeoutError, InterruptedError):
                resident_poll(f"kill -TERM $(cat {shlex.quote(agent_pid_file)}) 2>/dev/null || true", 10)
                raise
        elif resident_wait is not None and timeout_seconds is not None:
            try:
                remaining = deadline - time.monotonic() if overlap else float(timeout_seconds)
                if remaining <= 0:
                    raise TimeoutError()
                status = resident_wait(agent_exit_file, remaining)
            except TimeoutError:
                resident_poll(
                    f"kill -TERM $(cat {shlex.quote(agent_pid_file)}) 2>/dev/null || true",
                    10,
                )
                raise TimeoutError("OpenClaw detached Agent timed out")
            if status is None:
                raise RuntimeError("Runtime became non-resident while waiting for Agent result")
            if status.exit_code != 0:
                raise RuntimeError(
                    "resident Agent completion wait failed: "
                    + (status.stderr or status.stdout)[-1000:]
                )
        else:
            while True:
                if cancelled is not None and cancelled():
                    resident_poll(
                        f"kill -TERM $(cat {shlex.quote(agent_pid_file)}) 2>/dev/null || true",
                        10,
                    )
                    raise InterruptedError("OpenClaw Agent cancelled after arm failure")
                if resident_file_nonempty is not None:
                    watch_seconds = float(completion_watch_seconds)
                    if deadline is not None:
                        watch_seconds = max(0.001, min(watch_seconds, deadline-time.monotonic()))
                    ready = resident_file_nonempty(agent_exit_file, watch_seconds)
                else:
                    status = resident_poll(
                        f"test -s {shlex.quote(agent_exit_file)}", 10,
                    )
                    ready = status is not None and status.exit_code == 0
                if ready:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    resident_poll(
                        f"kill -TERM $(cat {shlex.quote(agent_pid_file)}) 2>/dev/null || true",
                        10,
                    )
                    raise TimeoutError("OpenClaw detached Agent timed out")
                time.sleep(1.0)
        exit_result = resident_poll(f"cat {shlex.quote(agent_exit_file)}", 10)
        stdout_result = resident_poll(f"cat {shlex.quote(agent_stdout_file)}", 30)
        # Host receipt of the completed Agent output, before diagnostic/artifact
        # collection. This includes completion polling and output transport.
        final_response_observed_unix_s = time.time()
        final_response_observed_monotonic_s = time.monotonic()
        stderr_result = resident_poll(f"cat {shlex.quote(agent_stderr_file)}", 30)
        if exit_result is None or stdout_result is None or stderr_result is None:
            raise RuntimeError("Runtime became non-resident while collecting Agent result")
        try:
            exit_code = int(exit_result.stdout.strip())
        except ValueError as exc:
            raise RuntimeError("OpenClaw detached Agent wrote an invalid exit status") from exc
        result = CommandResult(
            exit_code, stdout_result.stdout, stderr_result.stdout,
            max(0.0, time.monotonic() - agent_started),
        )
    if result.exit_code:
        # Preserve complete Runtime diagnostics before the owning VM is
        # destroyed. Tail-only errors routinely hide the first fatal line.
        failure_home = output_dir / "openclaw" / session_id
        failure_home.mkdir(parents=True, exist_ok=True)
        (failure_home / "agent.stdout.log").write_text(result.stdout, encoding="utf-8")
        (failure_home / "agent.stderr.log").write_text(result.stderr, encoding="utf-8")
        failure_logs = {
            "policy-ssh.jsonl": policy_audit_file,
            "sidecar.log": home + "/logs/sidecar.log",
        }
        if checkpoint_relay:
            failure_logs["model-relay.log"] = home + "/logs/model-relay.log"
        if subagents:
            failure_logs["gateway.log"] = home + "/logs/gateway.log"
        for local_name, remote_path in failure_logs.items():
            diagnostic = runtime_executor.execute(
                prefix + f"cat {shlex.quote(remote_path)}", 30,
            )
            if diagnostic.exit_code == 0:
                (failure_home / local_name).write_text(
                    diagnostic.stdout, encoding="utf-8",
                )
        (failure_home / "policy-control.json").write_text(
            json.dumps(policy_control.records(), indent=2), encoding="utf-8",
        )
        excerpt = result.stderr[:2000]
        if len(result.stderr) > 4000:
            excerpt += "\n...[stderr middle omitted; full log preserved]...\n"
        if len(result.stderr) > 2000:
            excerpt += result.stderr[-2000:]
        raise RuntimeError(
            "OpenClaw Runtime VM command failed "
            f"(exit {result.exit_code}; full log {failure_home / 'agent.stderr.log'}): "
            + excerpt
        )
    if subagents:
        initial_response = json.loads(result.stdout)
        if ('EMBEDDED FALLBACK:' in result.stderr
                or initial_response.get('meta', {}).get('fallbackFrom') == 'gateway'):
            raise RuntimeError('OpenClaw fell back to embedded execution; native subagents require a healthy gateway')
        if initial_response.get('status') in {'error', 'timeout'}:
            raise RuntimeError('OpenClaw gateway agent failed: ' + str(initial_response.get('summary', initial_response['status'])))
        remaining = max(.001, float(timeout_seconds) - (time.monotonic() - root_started))
        drain_command = 'python3 -m clawbox.experiments.subagent_drain ' \
            + f'--state-dir {shlex.quote(openclaw_state_dir)} --root-session-id {shlex.quote(session_id)} '
        drain_command += f'--timeout {remaining}'
        if resident_wait is None and resident_poll is None:
            drain = runtime_executor.execute(prefix + drain_command, remaining + 10)
        else:
            # Reuse the worker's cancellable completion watcher. A blocked
            # synchronous SSH command must not hide a sibling-arm failure.
            drain_exit = home + '/completion/subagents.exit'
            drain_out, drain_err = home + '/logs/subagents.stdout', home + '/logs/subagents.stderr'
            body = drain_command + f'; status=$?; printf "%s\\n" "$status" > {shlex.quote(drain_exit)}'
            if notify_completion:
                body += f'; python3 {shlex.quote(completion_notify_file)} subagents; exit "$status"'
            launched = runtime_executor.execute(prefix
                + f'nohup sh -c {shlex.quote(body)} </dev/null >{shlex.quote(drain_out)} 2>{shlex.quote(drain_err)} &', 30)
            if launched.exit_code:
                raise RuntimeError('OpenClaw shared-session watcher could not start: ' + launched.stderr[-2000:])
            if notify_completion:
                from .runtime_completion import wait_runtime_completion
                wait_runtime_completion('subagents', drain_exit, wait=completion_wait,
                    probe=resident_file_check, interval_seconds=float(completion_watch_seconds),
                    deadline=time.monotonic()+remaining+10, cancelled=cancelled,
                    event=(lambda row: startup_event({'session_id': session_id, **row})) if startup_event else None)
            elif resident_wait is not None:
                status = resident_wait(drain_exit, remaining + 10)
                if status is None or status.exit_code:
                    raise RuntimeError('OpenClaw shared-session completion wait failed')
            else:
                drain_deadline = time.monotonic() + remaining + 10
                while True:
                    if cancelled is not None and cancelled():
                        raise InterruptedError('OpenClaw shared sessions cancelled after arm failure')
                    if time.monotonic() >= drain_deadline:
                        raise TimeoutError('OpenClaw shared-session completion wait timed out')
                    if resident_file_nonempty is not None:
                        ready = resident_file_nonempty(drain_exit, min(float(completion_watch_seconds),
                                                                     drain_deadline - time.monotonic()))
                    else:
                        status = resident_poll('test -s ' + shlex.quote(drain_exit), 10)
                        if status is None:
                            raise RuntimeError('Runtime became non-resident while waiting for shared sessions')
                        ready = status.exit_code == 0
                    if ready:
                        break
                    time.sleep(.1)
            drain = CommandResult(
                int(runtime_executor.execute('cat ' + shlex.quote(drain_exit), 10).stdout.strip()),
                runtime_executor.execute('cat ' + shlex.quote(drain_out), 10).stdout,
                runtime_executor.execute('cat ' + shlex.quote(drain_err), 10).stdout,
                time.monotonic() - root_started)
        if drain.exit_code:
            raise RuntimeError('OpenClaw shared sessions did not drain: ' + drain.stderr[-2000:])
        shared_result = json.loads(drain.stdout)
        # Keep the first CLI result identifiable; completion latency below now
        # covers children and parent continuations, not just that first reply.
        result = CommandResult(result.exit_code, json.dumps({
            'initial_root_response': initial_response, 'shared_sessions': shared_result}),
            result.stderr, time.monotonic()-root_started)
        final_response_observed_unix_s = time.time()
        final_response_observed_monotonic_s = time.monotonic()
    if startup_event is not None:
        startup_event({
            "event": "final_response_observed", "session_id": session_id,
            "observed_unix_s": final_response_observed_unix_s,
            "observed_monotonic_s": final_response_observed_monotonic_s,
            "endpoint": ("shared_session_drain_received_by_host" if subagents else "completed_agent_stdout_received_by_host"),
            "includes_completion_polling_and_transport": True,
        })
    finalization_stages = {}
    def collection_execute(stage, command, timeout):
        started = time.monotonic()
        with span(stage) as timing:
            result = runtime_executor.execute(command, timeout)
            timing.update(exit_code=result.exit_code, stdout_chars=len(result.stdout))
            finalization_stages[stage] = time.monotonic()-started
            return result

    host_home = output_dir / "openclaw" / session_id
    host_home.mkdir(parents=True, exist_ok=True)
    (host_home / "final-answer.json").write_text(result.stdout, encoding="utf-8")
    try:
        final_payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        final_payload = {}
    final_meta = final_payload.get("meta") or {}
    replay_invalid = final_meta.get("replayInvalid") is True
    tool_failures = (final_meta.get("toolSummary") or {}).get("failures")
    if isinstance(tool_failures, bool) or not isinstance(tool_failures, int):
        tool_failures = None
    runtime_reported_failure = final_payload.get("status") in {
        "error", "failed", "timeout", "cancelled",
    }
    retain_full_runtime_logs = (
        runtime_log_retention == "all"
        or replay_invalid
        or runtime_reported_failure
        or (tool_failures is not None and tool_failures > 0)
    )
    if retain_full_runtime_logs:
        runtime_logs = {
            "agent.stderr.log": agent_stderr_file,
            "sidecar.log": home + "/logs/sidecar.log",
            "policy-ssh.jsonl": policy_audit_file,
        }
        if subagents:
            runtime_logs['gateway.log'] = home + '/logs/gateway.log'
        if checkpoint_relay:
            runtime_logs["model-relay.log"] = home + "/logs/model-relay.log"
    else:
        # The compact client-timing view is materialized while decoding; the
        # complete successful sidecar log is never written to result storage.
        runtime_logs = {
            "sidecar-client-timing.jsonl": home + "/logs/sidecar.log",
        }
    stop_helpers = (
        (f"if [ -s {shlex.quote(gateway_pid_file)} ]; then "
         f"kill -TERM $(cat {shlex.quote(gateway_pid_file)}) 2>/dev/null || true; fi; " if subagents else '')
        +
        f"if [ -s {shlex.quote(home + '/sidecar.pid')} ]; then "
        + f"kill -TERM $(cat {shlex.quote(home + '/sidecar.pid')}) 2>/dev/null || true; fi; "
        + (f"if [ -s {shlex.quote(relay_pid_file)} ]; then "
           f"kill -TERM $(cat {shlex.quote(relay_pid_file)}) 2>/dev/null || true; fi"
           if checkpoint_relay else "true") + "; "
    )
    # Runtime evidence used to require one SSH command per log/trace file.
    # Collect the same regular files in one compressed stream so synchronized
    # c1280 completion does not multiply SSH startup and transport latency.
    remote_log_words = " ".join(shlex.quote(path) for path in runtime_logs.values())
    # This directory contains working KB copies and generations, not execution
    # traces. Native validation skips it and predictions retain their own
    # provenance. Copying it per session is useful only for explicit diagnosis.
    trace_filter = ("" if diagnostic_artifacts else
                    f"-path {shlex.quote(trace_dir + '/tool-resource')} -prune -o ")
    bundle = collection_execute(
        'finalize.runtime_bundle',
        prefix + stop_helpers
        + f"{{ for path in {remote_log_words}; do "
        + "[ ! -f \"$path\" ] || printf '%s\\0' \"$path\"; done; "
        + f"find {shlex.quote(trace_dir)} " + trace_filter + "-type f "
        + "\\( -name '*.jsonl' -o -name '*.json' \\) -print0; } "
        + "| tar -cPzhf - --hard-dereference --null -T - 2>/dev/null | base64 -w0",
        60,
    )
    if bundle.exit_code:
        raise RuntimeError(
            "Runtime evidence bundle failed "
            f"(exit {bundle.exit_code}): {bundle.stderr[:1000]}"
        )
    copied: list[str] = []
    host_trace_dir = output_dir / "runtime-traces" / session_id
    host_trace_dir.mkdir(parents=True, exist_ok=True)
    remote_logs = {path: local_name for local_name, path in runtime_logs.items()}
    trace_prefix = trace_dir.rstrip("/") + "/"
    decode_started = time.monotonic()
    try:
        if not bundle.stdout:
            archive_payloads = ()
        else:
            payload = base64.b64decode(bundle.stdout, validate=True)
            archive_payloads = (payload,)
        for payload in archive_payloads:
            with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
                for member in archive:
                    remote_path = "/" + member.name.lstrip("/")
                    if not member.isfile():
                        raise RuntimeError(
                            f"Runtime evidence member is not a regular file: {remote_path}"
                        )
                    source = archive.extractfile(member)
                    if source is None:
                        raise RuntimeError(
                            f"Runtime evidence member could not be decoded: {remote_path}"
                        )
                    content = source.read()
                    if remote_path in remote_logs:
                        local_name = remote_logs[remote_path]
                        if local_name == "sidecar-client-timing.jsonl":
                            fields = (
                                "event", "event_id", "tool_call_id", "status",
                                "remote_prediction", "error_type", "seconds",
                                "payload_seconds", "http_seconds", "decode_seconds",
                                "schema_seconds", "model_validation_seconds",
                                "started_wall_time_ns", "path", "request_wall_time_ns",
                                "response_start_seconds", "response_end_seconds",
                            )
                            compact_records = []
                            for line in content.decode("utf-8", errors="replace").splitlines():
                                try:
                                    record = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                if (not isinstance(record, dict)
                                        or record.get("event") not in {
                                            "host_kb_client_prediction", "sidecar_http_timing"}):
                                    continue
                                compact = {
                                    key: record[key] for key in fields if key in record
                                }
                                if record.get("event") == "sidecar_http_timing":
                                    compact["stages"] = [
                                        {key: stage[key] for key in (
                                            "stage", "started_wall_time_ns", "seconds",
                                            "thread_cpu_seconds") if key in stage}
                                        for stage in record.get("stages", [])
                                        if isinstance(stage, dict)
                                    ]
                                compact_records.append(compact)
                            if compact_records:
                                (host_home / local_name).write_text(
                                    "".join(
                                        json.dumps(item, separators=(",", ":")) + "\n"
                                        for item in compact_records
                                    ),
                                    encoding="utf-8",
                                )
                        else:
                            (host_home / local_name).write_bytes(content)
                        continue
                    if not remote_path.startswith(trace_prefix):
                        raise RuntimeError(
                            f"Unexpected runtime evidence member: {remote_path}"
                        )
                    relative = PurePosixPath(remote_path.removeprefix(trace_prefix))
                    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
                        raise RuntimeError(
                            f"Unsafe runtime trace member: {remote_path}"
                        )
                    target = host_trace_dir.joinpath(*relative.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    copied.append(str(target))
    except (ValueError, tarfile.TarError) as exc:
        raise RuntimeError("Runtime evidence bundle is invalid") from exc
    finalization_stages['finalize.runtime_decode'] = time.monotonic()-decode_started
    with span('finalize.policy_materialize'):
        control_records = policy_control.records()
        completed = [item for item in control_records if item["completion"]]
        agent_tool_completed = [
            item for item in completed
            if (item.get("request") or {}).get("execution_scope", "agent-tool") == "agent-tool"
        ]
    native_ssh_latencies = [
        max(0.0, float(item["completion"]["execution_completed_at"])
            - float(item["completion"]["execution_started_at"])) for item in completed
    ]
    latencies = [
        max(0.0, float(item["completion"]["execution_completed_at"])
            - float(item["completion"]["execution_started_at"]))
        for item in agent_tool_completed
    ]
    archived_control_records = compact_policy_control_records(control_records)
    return {"stdout": result.stdout, "stderr": result.stderr,
            "subagents_enabled": subagents,
            "final_response_observed_unix_s": final_response_observed_unix_s,
            "final_response_observed_monotonic_s": final_response_observed_monotonic_s,
            "tool_calls": len(agent_tool_completed),
            "native_ssh_executions": len(completed), "tool_latencies": latencies,
            "native_ssh_latencies": native_ssh_latencies,
            "agent_pid_file": agent_pid_file,
            "checkpoint_model_relay": checkpoint_relay,
            "policy_ssh_preload": preload_enabled,
            "runtime_workdir_validation": workdir_validation,
            "replay_system_python": system_python,
            "runtime_signal_validation": signal_validation,
            "policy_ssh_control_persist_seconds": control_persist_seconds,
            "clawtune_console_mode": console_mode,
            "diagnostic_artifacts": diagnostic_artifacts,
            "runtime_trace_content_retention": trace_content_retention,
            "runtime_log_retention": runtime_log_retention,
            "retained_full_runtime_logs": retain_full_runtime_logs,
            "finalization_stage_seconds": finalization_stages,
            "runtime_traces": copied,
            "policy_control_records": archived_control_records,
            "model_gateway_records": model_gateway.records() if model_gateway else [],
            "model_gateway_completeness": model_gateway.replay_completeness() if model_gateway else None,
            "agent_replay_invalid": replay_invalid,
            "agent_tool_failures": tool_failures}
