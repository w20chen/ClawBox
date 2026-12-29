"""Internal worker models and deterministic trial planning."""
from __future__ import annotations

import hashlib
import json
import math
import random
import urllib.parse
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Any
from copy import deepcopy
from typing_extensions import NotRequired, Required, TypedDict

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticUndefined

from clawbox.integrations.return_cache import ReturnCacheSpec
from clawbox.integrations.cpu_kv import CpuKVSpec

from .spec_types import (
    AdmissionPolicy, AgentDriver, ArrivalSchedule, EvictionPolicy, InferenceBackend,
    ReclamationPolicy, RestorePolicy, RuntimeControl, SessionAssignment, SnapshotTier, WorkloadSource,
)
from .topology import ComputeNode, parse_cpu_list, validate_compute_nodes


class StrictFrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MpamPredictivePolicy(StrictFrozenModel):
    ways: int = Field(default=16, strict=True, ge=1, le=63)
    min_samples: int = Field(default=2, ge=1)
    min_active_vms: int = Field(default=4, ge=2)
    max_restricted_vms: int = Field(default=1, ge=1)
    confirm_seconds: float = Field(default=1, gt=0, allow_inf_nan=False)
    min_overlap_seconds: float = Field(default=5, gt=0, allow_inf_nan=False)
    min_misses_per_cpu_second: float = Field(default=4_000_000, gt=0, allow_inf_nan=False)
    min_miss_ratio_gap: float = Field(default=.1, gt=0, lt=1, allow_inf_nan=False)


class MpamClassPolicy(StrictFrozenModel):
    layout: Literal['predictive_shared']
    duration_source: Literal['tool', 'lattice'] = 'tool'
    predictive: MpamPredictivePolicy


class WorkloadCase(StrictFrozenModel):
    case_id: str = Field(min_length=1)
    qos_class: Literal["neutral", "ls", "be"] = "neutral"
    prompt: str = ""
    source: WorkloadSource
    source_reference: str = Field(min_length=1)
    repository: str | None = None
    base_commit: str | None = None
    replay_trace_reference: str | None = None
    validation: str | dict[str, Any] | None = None
    sandbox: "TemplateSpec | None" = None
    snapshot_reuse_probability: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False,
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator('sandbox', mode='before')
    @classmethod
    def template_only(cls, value):
        if isinstance(value, dict) and 'allow_internet_access' in value:
            raise ValueError('case.sandbox only selects template/shape; set '
                             'environment.sandbox.allow_internet_access in the baseline')
        return value


class WorkloadSpec(StrictFrozenModel):
    source: WorkloadSource
    input: str = Field(min_length=1)
    repetitions: int = Field(default=1, ge=1)
    cases: tuple[WorkloadCase, ...] = ()
    session_assignment: SessionAssignment = SessionAssignment.UNIQUE
    rollouts_per_case: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def cases_match_source(self) -> "WorkloadSpec":
        if self.rollouts_per_case != 1 and self.session_assignment is not SessionAssignment.GROUPED:
            raise ValueError('rollouts_per_case requires grouped session assignment')
        if mismatched := [case.case_id for case in self.cases if case.source is not self.source]:
            raise ValueError("workload.cases source mismatch: " + ", ".join(mismatched))
        if (self.session_assignment is SessionAssignment.ROUND_ROBIN
                and len(self.cases) < 2
                and (self.cases or self.source is WorkloadSource.RECORDED_TRACE)):
            raise ValueError("round_robin session assignment requires at least two cases")
        return self


class AgentSpec(StrictFrozenModel):
    driver: AgentDriver = AgentDriver.OPENCLAW
    subagents: bool = False
    subagent_max_concurrent: int = Field(default=8, ge=1, le=128)
    subagent_max_spawn_depth: int = Field(default=1, ge=1, le=5)


class ServingSimLaunchSpec(StrictFrozenModel):
    venv: str
    trace_catalog: str
    cpu_affinity: tuple[Annotated[int, Field(ge=0, strict=True)], ...] = Field(min_length=1)
    cores: int = Field(gt=0, strict=True)
    topology: str = Field(min_length=1)
    decode_time_scale: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)
    tpot_ms: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)
    forecast_interval_seconds: float = Field(default=.5, gt=0, allow_inf_nan=False, strict=True)
    forecast_window_seconds: float = Field(default=5., gt=0, allow_inf_nan=False, strict=True)
    forecast_validity_seconds: float = Field(default=2., gt=0, allow_inf_nan=False, strict=True)
    cluster_count: int = Field(default=1, ge=1, strict=True)
    scheduling_policy: Literal['native', 'continuum', 'thunderagent'] = 'native'
    collaboration_policy: Literal['off', 'retention-only', 'joint-kv', 'cpu-kv'] = 'off'
    return_cache: ReturnCacheSpec | None = None
    cpu_kv: CpuKVSpec | None = None
    collaboration_forecast_horizon_seconds: float = Field(default=120., gt=0, allow_inf_nan=False, strict=True)
    collaboration_event_grace_seconds: float = Field(default=5., gt=0, allow_inf_nan=False, strict=True)
    collaboration_late_grace_seconds: float = Field(default=2., gt=0, allow_inf_nan=False, strict=True)
    routing: Literal['sticky_balanced_by_case'] = 'sticky_balanced_by_case'
    persistence: Literal['native', 'final'] = 'final'
    nofile: int = Field(default=65536, gt=0, strict=True)
    startup_timeout_seconds: float = Field(default=180., gt=0, allow_inf_nan=False, strict=True)
    shutdown_timeout_seconds: float = Field(default=720., gt=0, allow_inf_nan=False, strict=True)
    tokenizer_dir: str | None = None
    cache_dir: str | None = None
    hf_hub_cache: str | None = None
    @model_validator(mode='after')
    def launch_contract(self):
        if self.cpu_kv is not None and self.collaboration_policy != "cpu-kv":
            raise ValueError("cpu_kv options require cpu-kv policy")
        if self.collaboration_policy == "cpu-kv":
            if self.scheduling_policy != "thunderagent":
                raise ValueError("cpu-kv requires thunderagent")
            if self.cpu_kv is None:
                object.__setattr__(self, "cpu_kv", CpuKVSpec())
        if self.return_cache is not None and self.collaboration_policy != 'joint-kv':
            raise ValueError('return_cache requires collaboration_policy=joint-kv')
        if self.collaboration_policy == 'retention-only' and self.scheduling_policy != 'thunderagent':
            raise ValueError('retention-only requires scheduling_policy=thunderagent')
        if self.collaboration_policy == 'joint-kv' and self.scheduling_policy == 'native':
            raise ValueError('joint-kv requires scheduling_policy=thunderagent or continuum')
        if self.forecast_interval_seconds >= self.forecast_validity_seconds:
            raise ValueError('forecast interval must be below forecast validity')
        if self.decode_time_scale is not None and self.tpot_ms is not None:
            raise ValueError('decode_time_scale and tpot_ms are mutually exclusive')
        for name in ('venv', 'trace_catalog', 'tokenizer_dir', 'cache_dir', 'hf_hub_cache'):
            value = getattr(self, name)
            if value is not None and not PurePosixPath(value).is_absolute():
                raise ValueError(f'serving_sim_launch.{name} must be an absolute Linux path')
        if (len(set(self.cpu_affinity)) != len(self.cpu_affinity)
                or min(self.cpu_affinity) < 0 or len(self.cpu_affinity) != self.cores):
            raise ValueError('serving_sim_launch requires exactly cores distinct nonnegative CPU IDs')
        return self


def _launch_configuration_type():
    """Share launch field types with the dictionary passed to child processes.

    Keep omitted keys omitted: callers use membership to distinguish a supplied
    path/override from a default. JSON Schema still documents model defaults.
    Cross-field launch validation remains in ServingSimLaunchSpec.
    """
    fields = {}
    for name, original in ServingSimLaunchSpec.model_fields.items():
        field = deepcopy(original)
        required = field.is_required()
        if not required:
            field.json_schema_extra = {**(field.json_schema_extra or {}), 'default': field.default}
        field.default, field.default_factory = PydanticUndefined, None
        annotation = Annotated[field.annotation, field]
        fields[name] = Required[annotation] if required else NotRequired[annotation]
    result = TypedDict('ServingSimLaunchConfiguration', fields)
    result.__pydantic_config__ = ConfigDict(extra='forbid')
    return result


ServingSimLaunchConfiguration = _launch_configuration_type()


class InferenceConfiguration(TypedDict, total=False):
    """Public inference keys; execution/qualification state belongs elsewhere."""
    __pydantic_config__ = ConfigDict(extra='forbid')

    base_url: Annotated[str, Field(min_length=1)]
    model: Annotated[str, Field(min_length=1)]
    api_key_env: Annotated[str, Field(pattern=r'^[A-Za-z_][A-Za-z0-9_]*$',
                                     json_schema_extra={'default': 'OPENCLAW_API_KEY'})]
    clawtune_config: Annotated[str, Field(min_length=1)]
    clawtune_root: Annotated[str, Field(min_length=1)]
    time_scale: Annotated[float, Field(ge=0, strict=True, allow_inf_nan=False,
                                      json_schema_extra={'default': 1.0})]
    max_model_steps: Annotated[int, Field(ge=1, strict=True)]
    openclaw_bin: Annotated[str, Field(min_length=1, json_schema_extra={'default': 'openclaw'})]
    openclaw_tool_home: Annotated[str, Field(pattern=r'^/', json_schema_extra={'default': '/root'})]
    runtime_startup_timeout_seconds: Annotated[int, Field(ge=1, le=3600, strict=True,
                                                         json_schema_extra={'default': 60})]
    runtime_completion_watch_seconds: Annotated[int, Field(ge=1, le=60, strict=True,
                                                          json_schema_extra={'default': 10})]
    policy_ssh_preload: Annotated[bool, Field(strict=True,
        json_schema_extra={'default': True},
        description='Preload stdlib SSH policy imports once per Runtime; each call uses a fresh forked process')]
    policy_ssh_control_persist_seconds: Annotated[int, Field(ge=0, le=300, strict=True,
        json_schema_extra={'default': 60},
        description='Reuse an authenticated Runtime-to-Tool SSH connection for this many idle seconds; zero disables reuse')]
    clawtune_console_mode: Annotated[Literal['quiet', 'verbose'], Field(
        json_schema_extra={'default': 'quiet'},
        description='Human-readable per-turn console summaries; structured traces are independent')]
    runtime_completion_notifications: Annotated[bool, Field(strict=True,
                                                           json_schema_extra={'default': True})]
    openclaw_exec_yield_ms: Annotated[int, Field(ge=10, le=120000, strict=True)]
    repo_fingerprint: Annotated[str, Field(min_length=1)]
    serving_sim_catalog_manifest: Annotated[str, Field(min_length=1)]
    serving_sim_topology_digest: Annotated[str, Field(min_length=1)]
    serving_sim_diagnostic_interval_seconds: Annotated[float, Field(gt=0, strict=True,
        allow_inf_nan=False, json_schema_extra={'default': 1.0})]
    serving_sim_diagnostic_detail: Annotated[Literal['compact', 'full'], Field(
        json_schema_extra={'default': 'full'})]
    serving_sim_model_io_process: Annotated[bool, Field(strict=True,
        json_schema_extra={'default': True})]
    serving_sim_keepalive_expiry_seconds: Annotated[float, Field(ge=0, strict=True,
        allow_inf_nan=False, json_schema_extra={'default': 2.0})]
    serving_sim_launch: ServingSimLaunchConfiguration
    qualification_case_limit: Annotated[int, Field(ge=1, strict=True,
                                                  json_schema_extra={'default': 16})]
    qualification_simulator_cluster_count: Annotated[int, Field(ge=1, strict=True,
                                                               json_schema_extra={'default': 1})]


class InferenceSpec(StrictFrozenModel):
    model_config = ConfigDict(json_schema_extra={
        'allOf': [{
            'if': {'properties': {'backend': {'const': 'serving_sim'}}, 'required': ['backend']},
            'then': {'required': ['configuration'], 'properties': {'configuration': {
                'required': ['serving_sim_launch', 'base_url', 'model', 'serving_sim_catalog_manifest'],
            }}},
        }],
    })
    backend: InferenceBackend = InferenceBackend.REPLAY
    configuration: InferenceConfiguration = Field(default_factory=dict)

    @field_validator('configuration', mode='before')
    @classmethod
    def public_keys(cls, value):
        if not isinstance(value, dict):
            return value
        forbidden = {"model_wait_prediction_seconds", "model_wait_prediction_source",
                     "oracle_model_wait_seconds", "oracle_model_wait_source"}
        if forbidden.intersection(value):
            raise ValueError("CPU-side LLM-duration prediction settings are unsupported; use serving_sim response forecasts through GPU coordination")
        if 'qualification_max_parallel_sessions' in value:
            raise ValueError('qualification_max_parallel_sessions is internal and unsupported; '
                             'use workload.submission.max_active_sessions for a run, '
                             'or qualify --concurrency for the qualification gate')
        if 'api_key' in value:
            raise ValueError('model credentials must be injected from an environment variable; use api_key_env')
        owners = {
            'command_timeout_seconds': 'execution.command_timeout_seconds',
            'host_live': 'conditions.prediction_source',
            'subagents': 'agent.subagents',
            'subagent_max_concurrent': 'agent.subagent_max_concurrent',
            'subagent_max_spawn_depth': 'agent.subagent_max_spawn_depth',
            'kb_http_timeout_seconds': 'execution.kb_http_timeout_seconds',
            'repository': 'workload.tasks.cases[].repository',
            'runtime_trace_content_retention': 'execution.runtime_trace_content_retention',
            'runtime_trace_flush_span_start': 'execution.runtime_trace_flush_span_start',
            'runtime_fast_module_resolution': 'execution.runtime_fast_module_resolution',
            'runtime_workdir_validation': 'execution.runtime_workdir_validation',
            'replay_system_python_cases': 'execution.replay_system_python_cases',
            'replay_system_python': 'execution.replay_system_python_cases',
            'runtime_signal_validation': 'execution.runtime_signal_validation',
            'runtime_node_compile_cache': 'execution.runtime_node_compile_cache',
            'policy_http_loop': 'execution.policy_http_loop',
            'runtime_log_retention': 'execution.runtime_log_retention',
            'retain_tool_resource_timelines': 'execution.retain_tool_resource_timelines',
        }
        if misplaced := owners.keys() & value.keys():
            raise ValueError('inference.configuration cannot override other configuration owners: '
                             + '; '.join(f'{key}: use {owners[key]}' for key in sorted(misplaced)))
        return value

    @model_validator(mode="after")
    def configuration_contract(self):
        if self.configuration.get('clawtune_config'):
            duplicates = {'base_url', 'model', 'api_key_env'}.intersection(self.configuration)
            if duplicates:
                raise ValueError('clawtune_config owns base_url/model/credentials; remove duplicate '
                                 'inference.configuration keys: ' + ', '.join(sorted(duplicates)))
        elif 'clawtune_root' in self.configuration:
            raise ValueError('clawtune_root requires clawtune_config')
        if self.backend is InferenceBackend.API and 'max_model_steps' in self.configuration:
            raise ValueError('max_model_steps requires replay or serving_sim')
        if self.backend is InferenceBackend.SERVING_SIM and self.configuration.get('time_scale', 1.) != 1.:
            raise ValueError('serving_sim cannot scale recorded delays; remove time_scale or set it to 1')
        if self.backend is InferenceBackend.SERVING_SIM and 'serving_sim_launch' not in self.configuration:
            raise ValueError('serving_sim requires inference.configuration.serving_sim_launch; '
                             'configure the managed simulator paths, CPU affinity and topology')
        if self.backend is not InferenceBackend.SERVING_SIM and any(
            key.startswith('serving_sim_') or key == 'qualification_simulator_cluster_count'
            for key in self.configuration
        ):
            raise ValueError('serving_sim settings require inference.backend=serving_sim')
        if 'serving_sim_launch' in self.configuration:
            if self.configuration.get('clawtune_config'):
                raise ValueError('managed serving_sim requires explicit base_url/model/api_key_env; remove clawtune_config')
            url = urllib.parse.urlsplit(str(self.configuration.get('base_url', '')))
            if (url.scheme != 'http' or url.hostname not in {'127.0.0.1', 'localhost'}
                    or url.username or url.password or url.query or url.fragment
                    or url.path not in ('', '/', '/v1', '/v1/')):
                raise ValueError('managed serving_sim requires a local http://127.0.0.1:PORT base_url')
            launch = ServingSimLaunchSpec.model_validate(
                self.configuration['serving_sim_launch']
            )
            if url.port is None:
                raise ValueError('managed serving_sim requires an explicit base_url port')
            if url.port + launch.cluster_count - 1 > 65535:
                raise ValueError(
                    'serving_sim cluster ports exceed 65535; choose a lower base_url port'
                )
            if missing := {'model', 'serving_sim_catalog_manifest'} - self.configuration.keys():
                raise ValueError('serving_sim requires inference.configuration: ' + ', '.join(sorted(missing)))
        return self


class TemplateSpec(StrictFrozenModel):
    """Template identity and shape. Network policy is owned by the baseline."""
    template_id: str | None = Field(default=None, min_length=1)
    template_alias: str | None = Field(default=None, min_length=1)
    source_image_reference: str | None = Field(default=None, min_length=1)
    image_digest: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    architecture: str = Field(default="arm64", pattern=r"^arm64$")
    vcpu: int = Field(default=2, ge=1)
    memory_mib: int = Field(default=3072, ge=128)
    workspace: str = Field(default="/workspace", pattern=r"^/")
    preflight_command: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def exactly_one_template_reference(self) -> "TemplateSpec":
        if (self.template_id is None) == (self.template_alias is None):
            raise ValueError("sandbox requires exactly one of template_id or template_alias")
        return self

    @property
    def template(self) -> str:
        return self.template_id or self.template_alias or ""


class SandboxSpec(TemplateSpec):
    allow_internet_access: bool = True


class RuntimeSandboxSpec(SandboxSpec):
    """Runtime VMs default to 1 GiB; Tool VMs default to 3 GiB."""
    memory_mib: int = Field(default=1024, ge=128)

    @model_validator(mode="before")
    @classmethod
    def accept_explicit_sandbox_spec(cls, value):
        # Internal callers may pass an already resolved, explicitly sized VM.
        return value.model_dump() if isinstance(value, SandboxSpec) else value


class PeerTransferEndpoint(StrictFrozenModel):
    netns: str = Field(min_length=1, pattern=r"^[a-zA-Z0-9_.-]+$")
    address: str = Field(min_length=1)
    port: int = Field(default=19450, ge=1, le=65535)


class PeerRestoreCosts(StrictFrozenModel):
    """Frozen calibration inputs, distinct from configured bandwidth limits."""
    provenance: str = Field(pattern=r"\S")
    measured: Literal[True]
    host_receipt_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    effective_transfer_mib_per_second: float = Field(gt=0, allow_inf_nan=False)
    transfer_mib_per_second_by_direction: dict[str, Annotated[
        float, Field(gt=0, allow_inf_nan=False)]] | None = None
    import_seconds: float = Field(ge=0, allow_inf_nan=False)
    native_restore_seconds: float = Field(ge=0, allow_inf_nan=False)
    resource_wait_seconds: float = Field(ge=0, allow_inf_nan=False)


class SnapshotSchedulingStorageSpec(StrictFrozenModel):
    """Two local SSD domains linked by the measured peer network."""

    topology: Literal["peer-local-ssd"]
    transport: Literal["peer-network"]
    local_roots: dict[str, str]
    warm_root: str
    local_capacity_mib_by_node: dict[str, int]
    transfer_endpoints: dict[str, PeerTransferEndpoint]
    restore_costs: PeerRestoreCosts | None = None
    native_control_socket: str
    transfer_timeout_seconds: float = Field(default=300, gt=0, allow_inf_nan=False)
    warm_capacity_mib: int = Field(default=32768, ge=1)
    host_receipt: str = Field(min_length=1)

    @model_validator(mode="after")
    def two_isolated_nodes(self) -> "SnapshotSchedulingStorageSpec":
        nodes = set(self.local_roots)
        if len(nodes) != 2:
            raise ValueError("snapshot storage requires exactly two local node roots")
        if self.restore_costs and self.restore_costs.transfer_mib_per_second_by_direction is not None:
            directions = {f'{a}->{b}' for a in nodes for b in nodes if a != b}
            if set(self.restore_costs.transfer_mib_per_second_by_direction) != directions:
                raise ValueError("transfer_mib_per_second_by_direction must cover both peer directions")
        for field in ('native_control_socket', 'host_receipt'):
            path = PurePosixPath(getattr(self, field))
            if not path.is_absolute() or '..' in path.parts:
                raise ValueError(f"peer-local-ssd requires an absolute {field} without '..'")
        if set(self.local_capacity_mib_by_node) != nodes or any(
            value < 512 for value in self.local_capacity_mib_by_node.values()
        ):
            raise ValueError("peer-local-ssd requires a capacity of at least 512 MiB for each node")
        if set(self.transfer_endpoints) != nodes:
            raise ValueError("peer-local-ssd requires a transfer endpoint for each node")
        paths = [*self.local_roots.values(), self.warm_root]
        for value in paths:
            path = PurePosixPath(value)
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError(f"snapshot storage path must be absolute without '..': {value}")
        if len({str(PurePosixPath(value)) for value in paths}) != len(paths):
            raise ValueError("snapshot storage roots and mounts must be distinct")
        return self


def resolve_case_sandbox(
    case: WorkloadCase, configured: SandboxSpec,
) -> SandboxSpec:
    """Keep per-case VM identity while honoring experiment network policy."""
    if case.sandbox is None:
        return configured
    return SandboxSpec.model_validate({
        **case.sandbox.model_dump(), 'allow_internet_access': configured.allow_internet_access,
    })


# Resolve the per-case Tool VM override after SandboxSpec exists.  WorkloadCase
# intentionally appears first in the public YAML model so existing documents
# retain their field order.
WorkloadCase.model_rebuild()


class SessionCpuSlot(StrictFrozenModel):
    node_id: str = Field(min_length=1)
    cpus: str = Field(min_length=1)


class ClawTuneSignalsSpec(StrictFrozenModel):
    admission_eta: bool = True
    endpoint: str | None = None
    token_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    tool_events: bool = True
    queue_size: int = Field(default=1024, ge=1)
    timeout_seconds: float = Field(default=1., gt=0, allow_inf_nan=False)
    gpu_scheduler_bridge: bool = False
    gpu_response_forecasts: bool = True
    runtime_session_signals: bool = False
    gpu_scheduler_information: Literal['completion', 'duration', 'all'] = 'all'
    finishing_lead_seconds: float = Field(default=5., gt=0, allow_inf_nan=False)
    progress_min_interval_seconds: float = Field(default=1., gt=0, allow_inf_nan=False)
    progress_min_delta_seconds: float = Field(default=.5, gt=0, allow_inf_nan=False)
    pytest_eta_smoothing: bool = False
    conditional_exec_eta: bool = True
    p90_exec_eta: bool = True
    silent_exec_eta: bool = True
    extend_exec_eta: bool = True
    extend_pytest_eta: bool = True

    def exec_eta_policy(self, launch):
        from .exec_eta import ExecEtaPolicy

        cpu = launch.get('cpu_kv')
        if (not self.gpu_scheduler_bridge or self.gpu_scheduler_information != 'all'
                or launch.get('collaboration_policy') != 'cpu-kv' or cpu is None):
            return ExecEtaPolicy()
        return ExecEtaPolicy(
            conditional=self.conditional_exec_eta and cpu.lend_native_reservations,
            p90=self.p90_exec_eta and cpu.rank_native_pauses,
            horizon=cpu.pause_horizon_s,
            silent=self.silent_exec_eta and cpu.rank_native_pauses,
        )

    @model_validator(mode='before')
    @classmethod
    def default_pytest_smoothing(cls, values):
        if isinstance(values, dict) and 'pytest_eta_smoothing' not in values:
            return {**values, 'pytest_eta_smoothing': values.get('gpu_scheduler_bridge', False)}
        return values

    @field_validator('endpoint')
    @classmethod
    def valid_endpoint(cls, value):
        if value is not None:
            url = urllib.parse.urlsplit(value)
            if (url.scheme not in {'http', 'https'} or not url.hostname
                    or url.username is not None or url.password is not None or url.fragment or url.port == 0):
                raise ValueError('ClawTune signal endpoint must be an HTTP(S) URL without credentials or fragment')
        return value

    @model_validator(mode='after')
    def one_signal_destination(self):
        if self.gpu_scheduler_information != 'all' and not self.gpu_scheduler_bridge:
            raise ValueError('restricted GPU information requires gpu_scheduler_bridge')
        if self.gpu_scheduler_bridge and self.endpoint is not None:
            raise ValueError(
                'clawtune_signals.gpu_scheduler_bridge and endpoint are mutually exclusive'
            )
        if self.pytest_eta_smoothing and not self.gpu_scheduler_bridge:
            raise ValueError('pytest_eta_smoothing requires gpu_scheduler_bridge')
        if self.runtime_session_signals and not self.gpu_scheduler_bridge:
            raise ValueError(
                'clawtune_signals.runtime_session_signals requires gpu_scheduler_bridge'
            )
        return self

    def environment(self):
        import os
        token = os.environ.get(self.token_env, '') if self.token_env else ''
        if self.token_env and not token:
            raise ValueError(f'set {self.token_env} before running the experiment: ClawTune signal receiver token is missing')
        return {
            # This is the Runtime's polling switch, not the host's execution
            # accounting switch. Polling without a Session signal destination
            # only refreshes an unconsumed local cache and loads the same HTTP
            # intake used by authoritative Tool boundaries.
            'CLAWBOX_ADMISSION_ETA': str(self.admission_eta and bool(
                self.endpoint or self.runtime_session_signals,
            )).lower(),
            'CLAWTUNE_SIGNAL_ENDPOINT': self.endpoint or '',
            'CLAWTUNE_SIGNAL_TOKEN': token,
            'CLAWTUNE_SIGNAL_TOOL_EVENTS': str(self.tool_events).lower(),
            'CLAWTUNE_SIGNAL_QUEUE_SIZE': str(self.queue_size),
            'CLAWTUNE_SIGNAL_TIMEOUT_S': str(self.timeout_seconds),
        }


class ToolRuntimeOverlaySpec(StrictFrozenModel):
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    max_mib: int = Field(default=64, ge=1, le=256)
    install_timeout_seconds: float = Field(default=30., gt=0, le=300,
                                           allow_inf_nan=False)

    @field_validator("path")
    @classmethod
    def absolute_host_path(cls, value: str) -> str:
        if not PurePosixPath(value).is_absolute():
            raise ValueError("tool_runtime_overlay.path must be an absolute host path")
        return value


class ExecutionSpec(StrictFrozenModel):
    clawtune_signals: ClawTuneSignalsSpec = Field(default_factory=ClawTuneSignalsSpec)
    tool_runtime_overlay: ToolRuntimeOverlaySpec | None = None
    kb_scope_policy: Literal['pair'] = 'pair'
    retain_clause_telemetry_artifacts: bool = False
    kb_http_timeout_seconds: float = Field(default=30., gt=0, allow_inf_nan=False)
    kb_observation_retries: int = Field(default=2, ge=0, le=5)
    kb_observation_mode: Literal['sync', 'async'] = 'sync'
    kb_processes: int = Field(default=4, ge=1, le=64)
    kb_update_threads: int = Field(default=2, ge=0, le=8, strict=True,
        description='Observation threads per KB owner; 0 runs updates on the request thread')
    kb_queue_capacity: int = Field(default=1024, ge=1)
    guest_collector_drain_ms: int = Field(default=1, ge=0, strict=True)
    control_timing_details: bool = False
    # Normal experiments retain structured trace identities and failed
    # payloads, but omit successful conversation/tool content. ``all`` is an
    # explicit full-audit mode.
    runtime_trace_content_retention: Literal["failures", "all"] = "failures"
    # Native trace writes still drain at agent end. Per-span fsync is an
    # optional host-crash durability barrier, not part of event delivery.
    runtime_trace_flush_span_start: bool = Field(default=False, strict=True)
    runtime_fast_module_resolution: bool = Field(default=True, strict=True)
    runtime_workdir_validation: Literal['per_call', 'root_once'] = 'root_once'
    replay_system_python_cases: tuple[str, ...] = ()
    runtime_signal_validation: Literal['python', 'compiled'] = 'compiled'
    runtime_node_compile_cache: bool = Field(default=False, strict=True)
    # Successful sessions normally retain only compact sidecar client timing.
    # Full Runtime stderr/relay/policy logs remain mandatory on failures.
    runtime_log_retention: Literal["failures", "all"] = "failures"
    # PMU data is embedded in cgroup-resource artifacts. The standalone copy
    # is compatibility/diagnostic evidence and is disabled by default.
    retain_standalone_pmu_artifacts: bool = False
    # Keep per-poll resource samples in memory long enough to calculate
    # labels, peaks, and quality, but omit them from normal result artifacts.
    retain_tool_resource_timelines: bool = False
    # Normal results retain analysis-facing prediction values and provenance,
    # not the repeated full backend models used during admission.
    prediction_record_detail: Literal["compact", "all"] = "compact"
    # The live gateway always retains request/response content in memory while
    # it is needed for replay identity and retries. Normal result artifacts
    # retain full content only for failed requests; ``all`` is an explicit
    # full-audit mode for successful conversations too.
    model_request_content_retention: Literal["failures", "all"] = "failures"
    placement_policy: Literal[
        "os_default", "round_robin", "load_aware", "explicit",
    ] = "round_robin"
    placement_cpu_overcommit: float = Field(default=1024.0, ge=1, allow_inf_nan=False)
    resume_policy: Literal["home", "load-aware", "cost-aware"] = "home"
    migration_threshold_seconds: float = Field(default=0.25, ge=0, allow_inf_nan=False)
    # C0 is the pre-extension behavior: full selected-NUMA CPU masks and Linux
    # scheduling. C2 is the elapsed-time baseline; B uses pre-call predictions.
    @property
    def llc_poll_interval_seconds(self) -> float:
        return self.tool_call_cpu_poll_interval_seconds

    tool_call_cpu_policy: Literal["c0", "c2", "b", "mpam"] = "c0"
    mpam_class_policy: MpamClassPolicy | None = None
    mpam_occupancy_interval_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    cpu_qos_policy: Literal["off", "idle", "idle_core"] = "off"
    cpu_qos_group_idle: bool = False
    tool_call_cpu_pressure_ratio: float = Field(default=0.10, gt=0, le=1, allow_inf_nan=False)
    tool_call_cpu_pressure_samples: int = Field(default=2, ge=1)
    tool_call_cpu_pressure_duration_seconds: float = Field(default=2.0, gt=0, allow_inf_nan=False)
    tool_call_cpu_group_max_active: int = Field(default=2, ge=1)
    tool_call_cpu_min_duration_seconds: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    tool_call_cpu_duration_source: Literal["tool", "lattice"] = "tool"
    tool_call_cpu_max_utilization: float | None = Field(default=None, gt=0, le=1, allow_inf_nan=False)
    tool_call_cpu_poll_interval_seconds: float = Field(default=0.25, gt=0, allow_inf_nan=False)
    tool_call_cpu_include_smt: bool = True
    tool_call_cpu_group_order: Literal["preferred", "utilization"] = "preferred"
    tool_call_cpu_observe_wait: bool = False
    session_compute_nodes: tuple[str, ...] = ()
    session_cpu_slots: tuple[SessionCpuSlot, ...] = ()
    concurrency_levels: tuple[int, ...] = (1,)
    # Replay a corpus once while bounding simultaneous live Runtime/Tool pairs.
    max_active_sessions: int | None = Field(default=None, ge=1)
    # Limit only concurrent VM-pair creation. Once a pair is ready, its
    # session releases this slot and remains active at offered concurrency.
    sandbox_create_concurrency: int = Field(default=8, ge=1)
    # Optional host-local apt-cacher-ng endpoint installed into Tool VMs only.
    # It changes package transport, not the recorded trace command or package
    # source identity.
    apt_cache_proxy_url: str | None = Field(default=None, min_length=1)
    # Optional host-local devpi caching index inherited by Tool commands.
    pypi_cache_index_url: str | None = Field(default=None, min_length=1)
    cube_request_timeout_seconds: float = Field(default=130, gt=0, allow_inf_nan=False)
    # Progress acknowledgements may queue under high fan-out. Retry only the
    # idempotent notification within this total deadline, never the Tool command.
    policy_progress_timeout_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    policy_forecast_workers: int = Field(default=16, ge=1, strict=True)
    policy_http_loop: Literal['auto', 'asyncio', 'uvloop'] = 'auto'
    # CubeMaster 130597 is a definite scheduler rejection, so create can wait
    # and retry without risking a duplicate VM. Zero disables this retry.
    cube_create_capacity_retry_seconds: float = Field(
        default=60, ge=0, allow_inf_nan=False,
    )
    worker_thread_switch_interval_seconds: float = Field(
        default=0.001, gt=0, le=0.1, allow_inf_nan=False)
    worker_cyclic_gc_enabled: bool = False
    randomized_order: bool = True
    random_seed: int = 0
    # Every supported run is supervised at the process boundary.  An
    # unbounded arm cannot provide a reliable terminal state or cleanup SLA.
    arm_timeout_seconds: int = Field(default=3600, ge=1)
    # Fixed offered-arrival measurement horizon, independent of setup/cleanup.
    measurement_window_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    # The worker enforces arm_timeout_seconds. The supervisor allows this
    # additional time only for VM cleanup and writing the partial result.
    arm_finalization_timeout_seconds: int = Field(default=300, ge=1)
    command_timeout_seconds: int = Field(default=300, ge=1)
    # Replay traces carry the original per-Tool deadline. Large-concurrency
    # runs can be intentionally CPU-oversubscribed, so allow only that deadline
    # to expand without slowing commands that finish normally.
    replay_tool_timeout_multiplier: float = Field(
        default=1.0, ge=1.0, le=100.0, allow_inf_nan=False,
    )
    memory_sample_interval_seconds: float = Field(default=0.2, gt=0)
    tool_host_scheduler_observation: bool = False
    # Independent of the internal sampler above. This controls only the
    # resource trend snapshots written to events.jsonl.
    memory_log_interval_seconds: float = Field(default=10.0, gt=0)
    stabilization_seconds: float = Field(default=1.0, ge=0)
    arrival_schedule: ArrivalSchedule = ArrivalSchedule.POISSON
    normal_arrival_std_seconds: float = Field(default=60., gt=0, allow_inf_nan=False)
    # Explicit arm-relative offered arrivals retain a fixed LS cohort's timing
    # when comparing mixed sessions with its no-BE baseline.
    session_arrival_offsets_seconds: tuple[float, ...] | None = None
    stagger_interval_seconds: float = Field(default=0.0, ge=0)
    # Expected last-arrival time is this multiple of the median selected
    # trace's recorded wall span. 2.0 keeps VM demand below the measured
    # high-density creation rate while retaining substantial execution overlap.
    poisson_arrival_window_fraction: float = Field(
        default=2.0, gt=0, allow_inf_nan=False,
    )
    # Optional fixed expected span from the first to the last offered session.
    # This keeps the offered window identical when case frequencies (and thus
    # the selected median trace duration) differ across concurrency levels.
    poisson_arrival_window_seconds: float | None = Field(
        default=None, gt=0, allow_inf_nan=False,
    )

    @field_validator("concurrency_levels")
    @classmethod
    def valid_levels(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if not value or any(level < 1 for level in value):
            raise ValueError("execution.concurrency_levels must contain positive integers")
        if len(value) != len(set(value)):
            raise ValueError("execution.concurrency_levels must not contain duplicates")
        return value

    @field_validator("apt_cache_proxy_url")
    @classmethod
    def valid_apt_cache_proxy_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urllib.parse.urlsplit(value)
        if (
            parsed.scheme != "http"
            or not parsed.hostname
            or parsed.port is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "apt_cache_proxy_url must be an unauthenticated http://host:port URL"
            )
        return value.rstrip("/")

    @field_validator("pypi_cache_index_url")
    @classmethod
    def valid_pypi_cache_index_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urllib.parse.urlsplit(value)
        if (
            parsed.scheme != "http"
            or not parsed.hostname
            or parsed.port is None
            or parsed.username is not None
            or parsed.password is not None
            or not parsed.path.endswith("/+simple/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "pypi_cache_index_url must be an unauthenticated "
                "http://host:port/.../+simple/ URL"
            )
        return value.rstrip("/") + "/"

    @model_validator(mode="after")
    def valid_arrival_schedule(self) -> "ExecutionSpec":
        offsets = self.session_arrival_offsets_seconds
        if offsets is not None:
            if len(self.concurrency_levels) != 1 or len(offsets) != self.concurrency_levels[0]:
                raise ValueError(
                    'session_arrival_offsets_seconds requires exactly one concurrency level '
                    'and one offset per offered session'
                )
            if any(not math.isfinite(value) or value < 0 for value in offsets):
                raise ValueError('session_arrival_offsets_seconds must be finite and nonnegative')
            if any(right < left for left, right in zip(offsets, offsets[1:])):
                raise ValueError('session_arrival_offsets_seconds must be nondecreasing')
        if (
            self.arrival_schedule is ArrivalSchedule.FIXED_STAGGER
            and self.stagger_interval_seconds <= 0
        ):
            raise ValueError("fixed_stagger requires a positive stagger_interval_seconds")
        if (
            self.arrival_schedule is ArrivalSchedule.BURST
            and self.stagger_interval_seconds != 0
        ):
            raise ValueError("burst requires stagger_interval_seconds=0")
        if (
            self.arrival_schedule in {ArrivalSchedule.POISSON, ArrivalSchedule.NORMAL}
            and self.stagger_interval_seconds != 0
        ):
            raise ValueError("poisson/normal requires stagger_interval_seconds=0")
        return self


class PressureControlSpec(StrictFrozenModel):
    psi_ratio: float = Field(default=.10, gt=0, le=1, allow_inf_nan=False)
    exit_hysteresis_seconds: float = Field(default=1., gt=0, allow_inf_nan=False)
    cooldown_seconds: float = Field(default=10., gt=0, allow_inf_nan=False)
    action_window_seconds: float = Field(default=2., gt=0, allow_inf_nan=False)
    protection_budget_mib: int = Field(default=256, ge=0)


class ManagedSnapshotSpec(StrictFrozenModel):
    """Idle snapshot policy; restored pages belong to VM running-memory budgets."""
    library: str = '/usr/local/lib/clawbox/libclawbox-snapshot.so'
    private_storage: Literal['predictive', 'raw', 'tool_warm'] = 'predictive'
    encoded_placement: Literal['next-use', 'ssd'] = 'next-use'
    tool_warm_seconds: float = Field(default=30., gt=0, allow_inf_nan=False)
    raw_restore_io: Literal['direct', 'buffered'] = 'direct'
    access_sample_every: int = Field(default=8, ge=1)
    access_sample_pages: int = Field(default=4096, ge=1)
    access_max_windows: int = Field(default=1, ge=1, le=64)
    access_window_seconds: float = Field(default=.1, gt=0, le=10, allow_inf_nan=False)
    metrics_interval_seconds: float = Field(default=5., gt=0, allow_inf_nan=False)
    placement_interval_seconds: float = Field(default=1., gt=0, allow_inf_nan=False)
    hot_prefetch_mib: int = Field(default=64, ge=0)
    async_uffd_prefetch: bool = Field(default=False, exclude_if=lambda value: not value)
    tiered_encoding: bool = Field(default=False, exclude_if=lambda value: not value)
    runtime_hot_prefetch_mib: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    runtime_warm_admission: bool = Field(default=False, exclude_if=lambda value: not value)
    runtime_warm_promotion: bool = Field(default=False, exclude_if=lambda value: not value)
    restore_fault_history: bool = False
    local_compressed_mib: int = Field(default=256, ge=0)
    local_root: str = '/dev/shm'
    shared_high: float = Field(default=0.9, gt=0, lt=1)
    shared_low: float = Field(default=0.75, gt=0, lt=1)
    reclaim_mib_per_second: float = Field(default=1024, gt=0, allow_inf_nan=False)
    ssd_restore_mib_per_second: float = Field(default=512, gt=0, allow_inf_nan=False)

    def prefetch_mib(self, role: str) -> int:
        if role == 'runtime' and self.runtime_hot_prefetch_mib is not None:
            return self.runtime_hot_prefetch_mib
        return self.hot_prefetch_mib

    @model_validator(mode='after')
    def ordered_watermarks(self):
        if self.encoded_placement == 'ssd' and self.private_storage != 'predictive':
            raise ValueError('encoded_placement=ssd requires predictive private storage')
        if self.raw_restore_io == 'buffered' and self.private_storage != 'raw':
            raise ValueError('buffered restore requires managed_snapshot.private_storage=raw')
        if self.shared_low >= self.shared_high:
            raise ValueError('snapshot shared_low must be below shared_high')
        return self


class CreateReservationSpec(StrictFrozenModel):
    steady_mean_scale: float = Field(default=1.25, ge=1, allow_inf_nan=False)
    peak_percentile: float = Field(default=.90, gt=0, le=1, allow_inf_nan=False)
    floor_mib: int = Field(default=256, ge=1, strict=True)
    min_samples: int = Field(default=4, ge=1, strict=True)


class ResourcesSpec(StrictFrozenModel):
    managed_snapshot: ManagedSnapshotSpec = Field(default_factory=ManagedSnapshotSpec)
    pressure_control: PressureControlSpec = Field(default_factory=PressureControlSpec)
    lifecycle_admission: Literal["configured-capacity", "os-managed"] = "configured-capacity"
    resident_capacity_accounting: bool = False
    lifecycle_reservation_scale: float = Field(default=1.0, gt=0, le=1, allow_inf_nan=False)
    create_reservation: CreateReservationSpec | None = Field(default=None, exclude_if=lambda value: value is None)
    proactive_cache_reclaim: bool = True
    compute_nodes: tuple[ComputeNode, ...] = ()
    snapshot_scheduling_storage: SnapshotSchedulingStorageSpec | None = None
    target_node: str = Field(min_length=1)
    pool_memory_budget_mib: int = Field(ge=1)
    cubelet_storage_root: str = "/data/cubelet/storage"
    cube_cow_headroom_per_vm_mib: int = Field(default=144, ge=1)
    physical_live_limit_mib: int | None = Field(default=None, ge=1)
    local_memory_low_watermark_mib: int | None = Field(default=None, ge=1)
    local_memory_high_watermark_mib: int | None = Field(default=None, ge=1)
    shared_memory_borrow_limit_mib: int | None = Field(default=None, ge=0)
    shared_memory_resident_headroom_mib: int | None = Field(default=None, ge=1)
    emergency_free_memory_mib: int = Field(ge=1)
    startup_headroom_mib: int = Field(default=256, ge=0)
    admission_margin_mib: int = Field(default=256, ge=0)
    restore_growth_margin_mib: int | None = Field(default=None, ge=1)
    checkpoint_restore_headroom_mib: int = Field(default=1024, ge=0)
    static_tool_memory_mib: int | None = Field(default=None, ge=1)
    non_command_tool_memory_mib: int | None = Field(default=None, ge=1)
    small_tool_admission_bypass_mib: int = Field(default=4, ge=0)
    prediction_artifact: str | None = None
    prediction_mode: Literal["runtime", "frozen", "cold-start", "host-live"] = "frozen"
    observe_predictions: bool = False
    prediction_reservation_scale: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    runtime_poll_interval_seconds: float = Field(default=0.5, gt=0, allow_inf_nan=False)
    local_memory_capacity_mib: int | None = Field(default=None, ge=1)
    warm_memory_capacity_mib: int = Field(default=0, ge=0)
    snapshot_mechanism: Literal["incremental-cow"] = "incremental-cow"
    snapshot_compression: Literal["block-zstd"] = "block-zstd"
    snapshot_storage: Literal["tiered"] = "tiered"
    snapshot_destination: Literal["auto"] = "auto"
    lazy_restore: Literal[True] = True
    warm_snapshot_root: str | None = None
    cold_snapshot_root: str | None = None
    local_numa_node: int | None = Field(default=None, ge=0)
    local_memory_cgroup: str | None = "/sys/fs/cgroup/cube_sandbox/sandbox"
    warm_numa_node: int | None = Field(default=None, ge=0)
    memory_scheduling: Literal["static", "local_only", "snapshot_only", "joint"] = "static"
    pool_transfer_concurrency: int = Field(default=1, ge=1)
    snapshot_transfer_concurrency: int | None = Field(default=None, ge=1)
    pool_transfer_timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    borrow_cooldown_seconds: float = Field(default=5, ge=0, allow_inf_nan=False)
    return_cooldown_seconds: float = Field(default=5, ge=0, allow_inf_nan=False)
    template_base_sharing: Literal["disabled", "required"] = "disabled"
    template_base_sharing_artifact: str | None = Field(default=None, min_length=1)
    base_template_cache: Literal["disabled"] = "disabled"

    def compute_node_budget_mib(self, node: ComputeNode) -> int:
        """Static ledgers use capacity; measured admission uses HIGH."""
        return node.memory_capacity_mib if self.resident_capacity_accounting else node.high_watermark_mib

    def lifecycle_reservation_mib(self, configured_mib: int, *other_vm_mib: int,
                                  restoring=None) -> int:
        """Creation reserves configured capacity. Lazy restore may use this VM's last charge."""
        if restoring is not None and self.restore_growth_margin_mib is not None:
            charge = restoring.checkpoint_charge_bytes
            if charge is not None and charge > 0:
                configured_mib = min(configured_mib,
                    math.ceil(charge / 2**20) + self.restore_growth_margin_mib)
        return (sum(math.ceil(value * self.lifecycle_reservation_scale)
                    for value in (configured_mib, *other_vm_mib))
                if self.lifecycle_admission == "configured-capacity" else 0)

    @property
    def default_snapshot_tier(self) -> SnapshotTier | None:
        """Common destination for worker and qualification lifecycle calls.

        Explicit calibrated action destinations take precedence at the call site.
        """
        # This is the native checkpoint staging location. Managed immutable
        # objects independently select raw/compressed DRAM or direct-I/O SSD.
        return SnapshotTier.COLD

    @model_validator(mode="after")
    def valid_shared_memory_watermarks(self) -> "ResourcesSpec":
        if (self.snapshot_transfer_concurrency is not None
                and self.snapshot_transfer_concurrency > self.pool_transfer_concurrency):
            raise ValueError(
                "snapshot_transfer_concurrency cannot exceed pool_transfer_concurrency"
            )
        if self.resident_capacity_accounting and self.shared_memory_borrow_limit_mib:
            raise ValueError("resident capacity accounting does not support shared-memory borrowing")
        if (self.shared_memory_resident_headroom_mib is not None
                and not self.shared_memory_borrow_limit_mib):
            raise ValueError(
                "shared_memory_resident_headroom_mib requires shared-memory borrowing"
            )
        if (self.shared_memory_resident_headroom_mib is not None
                and self.shared_memory_resident_headroom_mib >= self.warm_memory_capacity_mib):
            raise ValueError(
                "shared_memory_resident_headroom_mib must be smaller than WARM capacity"
            )
        if (self.shared_memory_resident_headroom_mib is not None
                and self.snapshot_storage == "warm-only"):
            raise ValueError(
                "resident shared-memory accounting requires tiered or disk snapshots, "
                "not warm-only"
            )
        if self.restore_growth_margin_mib is not None and (
                not self.local_memory_cgroup or not self.lazy_restore
                or self.resident_capacity_accounting or self.lifecycle_admission != 'configured-capacity'):
            raise ValueError('restore_growth_margin_mib requires managed lazy restore with local_memory_cgroup')
        if self.lifecycle_reservation_scale != 1 and not self.resident_capacity_accounting:
            raise ValueError("discounted lifecycle reservations require resident capacity accounting")
        if self.resident_capacity_accounting and self.lifecycle_admission != "configured-capacity":
            raise ValueError("resident capacity accounting requires configured-capacity admission")
        if self.snapshot_mechanism == 'incremental-cow' and not self.lazy_restore:
            raise ValueError('incremental-cow requires lazy_restore=true')
        if self.lifecycle_admission == "os-managed":
            if self.proactive_cache_reclaim:
                raise ValueError("os-managed requires proactive_cache_reclaim=false; the kernel owns cache reclaim")
            if self.shared_memory_borrow_limit_mib or self.memory_scheduling in {"joint", "snapshot_only"}:
                raise ValueError("os-managed requires resident local memory without shared borrowing or snapshot scheduling")
        if self.compute_nodes:
            validate_compute_nodes(self.compute_nodes, self.warm_numa_node)
            if self.local_numa_node is not None:
                raise ValueError("compute_nodes replaces local_numa_node; do not specify both")
            if not self.local_memory_cgroup:
                raise ValueError("compute_nodes requires a VM cgroup")
            for field, node_field in (
                ("local_memory_capacity_mib", "memory_capacity_mib"),
                ("local_memory_low_watermark_mib", "low_watermark_mib"),
                ("local_memory_high_watermark_mib", "high_watermark_mib"),
            ):
                total = sum(getattr(node, node_field) for node in self.compute_nodes)
                if getattr(self, field) not in (None, total):
                    raise ValueError(f"{field} must equal the sum over compute_nodes")
                object.__setattr__(self, field, total)
        values = (
            self.local_memory_low_watermark_mib,
            self.local_memory_high_watermark_mib,
            self.local_memory_capacity_mib,
            self.shared_memory_borrow_limit_mib,
        )
        if self.shared_memory_borrow_limit_mib is not None:
            if any(value is None for value in values):
                raise ValueError(
                    "LOW/HIGH shared borrowing requires low, high, LOCAL hard, and borrow limit"
                )
            low, high, hard, borrow = (int(value) for value in values)
            if not low < high < hard:
                raise ValueError("memory watermarks must satisfy LOW < HIGH < LOCAL hard")
            if self.warm_numa_node is None or (self.local_numa_node is None and not self.compute_nodes):
                raise ValueError("shared borrowing requires LOCAL and shared NUMA nodes")
            if self.warm_numa_node == self.local_numa_node:
                raise ValueError("LOCAL and shared NUMA nodes must differ")
            if borrow > self.warm_memory_capacity_mib:
                raise ValueError(
                    "live borrow limit cannot exceed the shared NUMA pool"
                )
            if self.pool_memory_budget_mib != high:
                raise ValueError("pool_memory_budget_mib must equal the HIGH watermark")
        elif self.compute_nodes:
            if self.pool_memory_budget_mib != sum(self.compute_node_budget_mib(node) for node in self.compute_nodes):
                budget_kind = "capacities" if self.resident_capacity_accounting else "HIGH watermarks"
                raise ValueError(f"pool_memory_budget_mib must equal the sum of compute {budget_kind}")
        elif any(value is not None for value in values[:2]):
            if any(value is None for value in values[:3]) or not values[0] < values[1] < values[2]:
                raise ValueError("local watermarks require LOW < HIGH < capacity")
        if self.local_memory_capacity_mib is not None and self.pool_memory_budget_mib > self.local_memory_capacity_mib:
            raise ValueError("pool memory budget cannot exceed physical LOCAL capacity")
        return self


class SnapshotTimingSpec(StrictFrozenModel):
    """Explicit bootstrap budgets; observations replace them within each arm."""

    initial_checkpoint_seconds: float = Field(gt=0, allow_inf_nan=False)
    initial_restore_seconds: float = Field(gt=0, allow_inf_nan=False)
    initial_queue_seconds: float = Field(default=0., ge=0, allow_inf_nan=False)
    prewarm_forecast: Literal['median', 'p25', 'pressure'] = 'pressure'
    admission_mode: Literal['idle_only', 'queued'] = 'queued'
    safety_margin_seconds: float = Field(default=.5, ge=0, allow_inf_nan=False)
    minimum_released_seconds: float = Field(default=1., ge=0, allow_inf_nan=False)
    runtime_respect_prewarm: bool = False
    interleave_restores: bool = False
    demand_restore_headroom: bool = True
    sample_window: int = Field(default=32, ge=1, le=1024)
    quantile: float = Field(default=.9, gt=0, le=1, allow_inf_nan=False)
    max_concurrent_prewarms: int = Field(default=2, ge=1, le=64)
    prewarm_memory_budget_mib: int = Field(gt=0)
    poll_interval_seconds: float = Field(default=.1, ge=.01, le=5, allow_inf_nan=False)


class PolicySpec(StrictFrozenModel):
    name: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    deployment: Literal["managed", "os-default"] = "managed"
    admission: AdmissionPolicy
    defer_tool_reclaim: bool = False
    reuse_paused_capacity: bool = False
    runtime_control: RuntimeControl = RuntimeControl.OFF
    reclamation: ReclamationPolicy
    eviction: EvictionPolicy
    restore: RestorePolicy
    snapshot_next_use_residency: bool = False
    memory_protection: bool = False
    runtime_snapshot: bool = True
    gpu_reclaim_min_remaining_seconds: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    gpu_signal_max_age_seconds: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    gpu_prewarm: Literal['off', 'eta'] = 'off'
    gpu_prewarm_lead_seconds: float = Field(default=2., gt=0, allow_inf_nan=False)
    snapshot_cost_aware_reclaim: bool = False
    runtime_checkpoint: Literal['always', 'response_pending', 'amortized'] = 'always'
    runtime_recheck_after_tool: bool = Field(default=False, exclude_if=lambda value: not value)
    runtime_keep_local: bool = Field(default=False, exclude_if=lambda value: not value)
    snapshot_victim_order: Literal['lru', 'next_use'] = 'lru'
    snapshot_timing: SnapshotTimingSpec | None = None
    gpu_signals: bool = False
    gpu_response_forecasts: bool = True

    @property
    def consumes_gpu_signals(self) -> bool:
        return self.gpu_response_forecasts and (
            self.gpu_signals or self.gpu_prewarm == 'eta'
            or self.runtime_checkpoint == 'amortized'
            or self.snapshot_victim_order == 'next_use'
            or self.eviction is EvictionPolicy.GPU_AWARE_PRESSURE
            or self.snapshot_next_use_residency
        )
    resource_overrides: dict[str, Any] = Field(default_factory=dict)
    execution_overrides: dict[str, Any] = Field(default_factory=dict)
    mechanisms: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_tuple(self) -> "PolicySpec":
        if (self.snapshot_timing and self.snapshot_timing.runtime_respect_prewarm
                and (self.runtime_checkpoint != 'amortized' or self.gpu_prewarm != 'eta')):
            raise ValueError('runtime_respect_prewarm requires amortized Runtime and ETA prewarm')
        if not self.gpu_response_forecasts and (
                self.gpu_signals or self.gpu_prewarm == 'eta'
                or self.runtime_checkpoint == 'amortized'
                or self.snapshot_victim_order == 'next_use'
                or self.eviction is EvictionPolicy.GPU_AWARE_PRESSURE
                or self.snapshot_next_use_residency):
            raise ValueError(
                'GPU response forecasts are disabled but a GPU forecast consumer is enabled'
            )
        if self.snapshot_victim_order == 'next_use' and self.eviction is not EvictionPolicy.WAIT_AWARE_PRESSURE:
            raise ValueError('idle_reclaim.order=next_use requires idle_reclaim.policy=wait')
        if self.runtime_checkpoint != 'always' and (
                self.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE or not self.runtime_snapshot):
            raise ValueError('idle_reclaim.runtime_checkpoint requires snapshot pause and agent_and_tool scope')
        if self.runtime_checkpoint == 'amortized' and self.snapshot_timing is None:
            raise ValueError('amortized runtime checkpoint requires restore.timing')
        if self.snapshot_cost_aware_reclaim and (
                self.snapshot_timing is None or self.eviction is not EvictionPolicy.GPU_AWARE_PRESSURE):
            raise ValueError('idle_reclaim.cost_aware requires GPU reclaim and restore.timing')
        if self.snapshot_timing is not None and (
                self.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE
                or not (self.snapshot_cost_aware_reclaim or self.gpu_prewarm == 'eta'
                        or self.runtime_checkpoint == 'amortized'
                        or self.snapshot_timing.demand_restore_headroom)):
            raise ValueError('restore.timing requires snapshot pause and cost-aware reclaim, amortized runtime checkpoint, demand restore headroom or ETA prewarm')
        if self.deployment == "os-default" and (
            self.admission is not AdmissionPolicy.OFF
            or self.runtime_control is not RuntimeControl.OFF
            or self.reclamation is not ReclamationPolicy.RESIDENT
            or self.snapshot_next_use_residency
        ):
            raise ValueError("os-default deployment requires resident VMs with admission and runtime control off")
        if self.memory_protection != self.runtime_control.adaptive:
            raise ValueError("memory_protection must match the explicit runtime control")
        if self.reclamation is ReclamationPolicy.RESIDENT:
            if self.eviction is not EvictionPolicy.NONE or self.restore is not RestorePolicy.NONE:
                raise ValueError("resident requires eviction=none and restore=none")
        elif self.eviction is EvictionPolicy.NONE or self.restore is RestorePolicy.NONE:
            raise ValueError("snapshot_pause requires an eviction and restore policy")
        if self.snapshot_next_use_residency and (
            self.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE
        ):
            raise ValueError(
                "snapshot_next_use_residency requires snapshot pause"
            )
        if self.gpu_prewarm == 'eta' and self.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE:
            raise ValueError('GPU prewarm requires snapshot pause')
        return self


class ValidationSpec(StrictFrozenModel):
    command: str | None = None


class OutputSpec(StrictFrozenModel):
    directory: str = Field(default="/results", min_length=1)


class ExperimentSpec(StrictFrozenModel):
    schema_version: int
    design: dict[str, Any] | None = None
    experiment_id: str = Field(default="experiment", min_length=1)
    workload: WorkloadSpec
    agent: AgentSpec = Field(default_factory=AgentSpec)
    inference: InferenceSpec = Field(default_factory=InferenceSpec)
    runtime: RuntimeSandboxSpec
    sandbox: SandboxSpec
    execution: ExecutionSpec = Field(default_factory=ExecutionSpec)
    resources: ResourcesSpec
    policies: tuple[PolicySpec, ...]
    validation: ValidationSpec = Field(default_factory=ValidationSpec)
    output: OutputSpec = Field(default_factory=OutputSpec)

    @model_validator(mode="before")
    @classmethod
    def compile_worker_design(cls, raw):
        if isinstance(raw, dict) and raw.get('schema_version') == 4 and 'environment' in raw:
            from .design import compile_design
            return compile_design(raw)
        return raw

    @model_validator(mode="after")
    def validate_v2(self) -> "ExperimentSpec":
        if any(p.consumes_gpu_signals for p in self.policies):
            if self.inference.backend is not InferenceBackend.SERVING_SIM:
                raise ValueError("GPU signal consumers require inference.backend=serving_sim")
        if self.execution.clawtune_signals.gpu_scheduler_bridge:
            if self.inference.backend is not InferenceBackend.SERVING_SIM:
                raise ValueError(
                    'clawtune_signals.gpu_scheduler_bridge requires inference.backend=serving_sim'
                )
            if self.resources.prediction_mode != 'host-live':
                raise ValueError(
                    'clawtune_signals.gpu_scheduler_bridge requires conditions.prediction_source=host-live'
                )
            launch = ServingSimLaunchSpec.model_validate(
                self.inference.configuration.get('serving_sim_launch', {})
            )
            if launch.collaboration_policy not in {'joint-kv', 'cpu-kv'}:
                raise ValueError(
                    'clawtune_signals.gpu_scheduler_bridge requires an enabled collaboration_policy'
                )
        if self.schema_version == 4:
            if not self.design:
                raise ValueError('schema 4 requires a six-dimension design, not a legacy suite')
            if not self.policies or len({p.name for p in self.policies}) != len(self.policies):
                raise ValueError('comparison requires nonempty, uniquely named arms')
            for policy in self.policies:
                effective_spec(self, policy)
            return self
        storage = self.resources.snapshot_scheduling_storage
        peer_storage = storage is not None
        if storage is not None:
            if set(storage.local_roots) != {node.node_id for node in self.resources.compute_nodes}:
                raise ValueError("snapshot storage node IDs must match compute_nodes")
            if storage.warm_capacity_mib != self.resources.warm_memory_capacity_mib:
                raise ValueError("snapshot storage WARM capacity must equal resources.warm_memory_capacity_mib")
            if storage.warm_root != self.resources.warm_snapshot_root:
                raise ValueError("peer warm_root must match resources.warm_snapshot_root")
            if self.resources.cold_snapshot_root:
                raise ValueError("peer-local-ssd uses each node's cold directory; set cold_snapshot_root: null")
            mode = self.resources.managed_snapshot.private_storage
            if mode == "tool_warm" and any(
                    p.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE
                    or p.gpu_prewarm != "eta" or p.snapshot_timing is None
                    or not p.snapshot_next_use_residency for p in self.policies):
                raise ValueError("peer tool_warm requires timed ETA prewarm and next-use forecasts")
            if not self.resources.local_memory_cgroup or self.execution.placement_policy == "os_default":
                raise ValueError("peer-local-ssd requires managed placement and local_memory_cgroup")
        if self.execution.resume_policy != "home":
            # Adaptive checkpoints may retain Runtime. Only the fully
            # swapped pairs enter destination selection in bind_peer_resume.
            if not peer_storage:
                raise ValueError("non-home resume requires peer-local-ssd in the ordinary trace worker")
            if self.execution.placement_policy == "os_default" or self.execution.session_cpu_slots:
                raise ValueError("non-home resume requires managed compute nodes without fixed session CPU slots")
            if any(p.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE or not p.runtime_snapshot for p in self.policies):
                raise ValueError("non-home resume requires snapshot_pause reclamation of Runtime and Tool")
            if self.execution.resume_policy == "cost-aware" and storage.restore_costs is None:
                raise ValueError("cost-aware resume requires snapshot storage restore_costs with calibration provenance")
        if self.resources.resident_capacity_accounting and any(
            p.reclamation is not ReclamationPolicy.RESIDENT for p in self.policies
        ):
            raise ValueError("resident capacity accounting requires resident policies")
        if self.resources.resident_capacity_accounting:
            if any(p.admission is not AdmissionPolicy.OFF for p in self.policies):
                raise ValueError("resident capacity accounting requires tool admission=off")
            if self.resources.proactive_cache_reclaim:
                raise ValueError("resident capacity accounting does not support proactive memory reclaim")
        if (any(p.runtime_control.adaptive for p in self.policies)
                and not self.resources.local_memory_cgroup):
            raise ValueError('pressure control requires resources.local_memory_cgroup and verified preallocation VM routing')
        is_mpam = self.execution.tool_call_cpu_policy == 'mpam'
        if is_mpam != (self.execution.mpam_class_policy is not None):
            raise ValueError('mpam requires a predictive mpam_class_policy and vice versa')
        if is_mpam and self.resources.prediction_mode != 'host-live':
            raise ValueError('MPAM predictive_shared requires conditions.prediction_source: host-live')
        if self.execution.mpam_occupancy_interval_seconds and not is_mpam:
            raise ValueError('mpam_occupancy_interval_seconds requires MPAM allocation')
        if self.execution.tool_call_cpu_policy != 'c0':
            if not self.resources.compute_nodes or not self.resources.local_memory_cgroup:
                raise ValueError(
                    'LLC Tool-call CPU placement requires compute_nodes and '
                    'resources.local_memory_cgroup'
                )
            if self.execution.placement_policy == 'os_default':
                raise ValueError('LLC Tool-call CPU placement requires managed NUMA placement')
        if self.resources.lifecycle_admission == "os-managed" and any(
            policy.reclamation is not ReclamationPolicy.RESIDENT for policy in self.policies
        ):
            raise ValueError("os-managed lifecycle admission requires resident policies")
        scheduling = self.resources.memory_scheduling
        cases = self.workload.cases or load_workload_cases(self.workload)
        if len({case.case_id for case in cases}) != len(cases):
            raise ValueError("workload.cases case_id values must be unique")
        if selected := self.execution.replay_system_python_cases:
            if self.inference.backend not in (InferenceBackend.REPLAY, InferenceBackend.SERVING_SIM):
                raise ValueError('execution.replay_system_python_cases requires recorded replay')
            supported = {case.case_id for case in cases
                         if (case.sandbox or self.sandbox).workspace == '/testbed'}
            if invalid := set(selected) - supported:
                raise ValueError('execution.replay_system_python_cases requires known /testbed cases: '
                                 + ', '.join(sorted(invalid)))
        if self.workload.session_assignment is SessionAssignment.UNIQUE:
            required = max(self.execution.concurrency_levels)
            if len(cases) < required:
                raise ValueError(
                    "unique session assignment requires at least "
                    f"{required} workload cases"
                )
        if self.workload.session_assignment is SessionAssignment.GROUPED:
            rollouts = self.workload.rollouts_per_case
            required = len(cases) * rollouts
            if self.execution.concurrency_levels != (required,):
                raise ValueError(f'grouped assignment requires one concurrency level equal to cases × rollouts_per_case ({required})')
            offsets = self.execution.session_arrival_offsets_seconds
            if offsets is not None and any(len(set(offsets[i:i+rollouts])) != 1
                                           for i in range(0, required, rollouts)):
                raise ValueError('grouped rollouts of each case must have the same offered arrival offset')
        if any(policy.snapshot_next_use_residency for policy in self.policies):
            if self.inference.backend is not InferenceBackend.SERVING_SIM:
                raise ValueError(
                    "snapshot_next_use_residency requires inference.backend=serving_sim"
                )
            if self.resources.snapshot_storage != "tiered":
                raise ValueError(
                    "snapshot_next_use_residency requires tiered snapshot storage"
                )
            if (
                not self.resources.warm_memory_capacity_mib
                or not self.resources.warm_snapshot_root
                or (not self.resources.cold_snapshot_root and not peer_storage)
            ):
                raise ValueError(
                    "snapshot_next_use_residency requires WARM capacity and both WARM/COLD roots"
                )
        if scheduling == "snapshot_only" and any(
            p.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE for p in self.policies
            if p.deployment != "os-default"
        ):
            raise ValueError("snapshot_only/joint memory scheduling requires snapshot_pause policies")
        if scheduling == "local_only" and any(
            p.reclamation is not ReclamationPolicy.RESIDENT for p in self.policies
        ):
            raise ValueError("local_only memory scheduling requires resident policies")
        if scheduling == "joint" and not self.resources.shared_memory_borrow_limit_mib:
            raise ValueError("joint memory scheduling requires a positive shared_memory_borrow_limit_mib")
        if (scheduling in {"snapshot_only", "joint"} and self.resources.warm_memory_capacity_mib
                and any(p.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE for p in self.policies)):
            if not (self.resources.warm_snapshot_root or "").strip():
                raise ValueError("snapshot_only/joint WARM snapshots require resources.warm_snapshot_root")
            if (self.resources.snapshot_storage == "tiered"
                    and not (self.resources.cold_snapshot_root or "").strip() and not peer_storage):
                raise ValueError("tiered snapshot_only/joint requires resources.cold_snapshot_root for capacity fallback")
        assignment = self.execution.session_compute_nodes
        nodes = self.resources.compute_nodes
        slots = self.execution.session_cpu_slots
        if slots:
            if (not nodes or not self.resources.local_memory_cgroup
                    or self.execution.placement_policy != 'round_robin'
                    or self.execution.tool_call_cpu_policy != 'c0'
                    or any(p.reclamation is not ReclamationPolicy.RESIDENT
                           or p.deployment == 'os-default' for p in self.policies)):
                raise ValueError('session_cpu_slots requires managed resident C0 round_robin placement, compute_nodes and local_memory_cgroup')
            pools = {node.node_id: parse_cpu_list(node.cpus) for node in nodes}
            occupied: set[int] = set()
            for slot in slots:
                selected = parse_cpu_list(slot.cpus)
                if slot.node_id not in pools or not selected <= pools[slot.node_id]:
                    raise ValueError('session_cpu_slots CPUs must belong to their configured compute node')
                if selected & occupied:
                    raise ValueError('session_cpu_slots CPU sets must not overlap')
                occupied.update(selected)
        if self.execution.placement_policy == "explicit":
            if not nodes or len(assignment) < max(self.execution.concurrency_levels):
                raise ValueError("explicit placement requires compute_nodes and one node ID per offered session")
            if set(assignment) - {node.node_id for node in nodes}:
                raise ValueError("session_compute_nodes contains unknown compute node IDs")
        elif assignment:
            raise ValueError("session_compute_nodes requires placement_policy=explicit")
        if self.execution.placement_policy == "load_aware" and not nodes:
            raise ValueError("load_aware placement requires resources.compute_nodes")
        if self.execution.placement_policy == "os_default" and self.resources.shared_memory_borrow_limit_mib is not None:
            raise ValueError("os_default requires a local-only host profile: unbound allocation cannot enforce a separate shared-NUMA live-borrow limit")
        if self.schema_version != 3:
            raise ValueError("only schema_version: 3 is supported")
        if not self.policies:
            raise ValueError("policies must not be empty")
        if nodes and self.execution.placement_policy != "os_default" and any(p.deployment != "os-default" for p in self.policies):
            tool_shapes = tuple(
                resolve_case_sandbox(case, self.sandbox) for case in cases
            ) or (self.sandbox,)
            pair_mib = self.resources.lifecycle_reservation_mib(self.runtime.memory_mib, max(
                sandbox.memory_mib for sandbox in tool_shapes
            ))
            operation_headroom_mib = (
                self.resources.checkpoint_restore_headroom_mib
                if any(
                    policy.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE
                    for policy in self.policies
                )
                else 0
            )
            required_mib = pair_mib + operation_headroom_mib
            by_id = {node.node_id: node for node in nodes}
            maximum_concurrency = max(self.execution.concurrency_levels)
            if self.execution.placement_policy == "explicit":
                eligible = tuple(
                    by_id[node_id]
                    for node_id in dict.fromkeys(assignment[:maximum_concurrency])
                )
            elif self.execution.placement_policy == "round_robin":
                eligible = nodes[:min(len(nodes), maximum_concurrency)]
            else:  # load_aware may select any configured compute node.
                eligible = nodes
            fits = tuple(
                node for node in eligible
                if required_mib <= self.resources.compute_node_budget_mib(node)
            )
            if (
                self.execution.placement_policy == "load_aware" and not fits
            ) or (
                self.execution.placement_policy != "load_aware"
                and len(fits) != len(eligible)
            ):
                raise ValueError(
                    "a VM pair plus policy operation headroom does not fit the "
                    + ("capacity" if self.resources.resident_capacity_accounting else "HIGH watermark")
                    + " of every eligible compute node"
                )
        if self.agent.driver is AgentDriver.OPENCLAW:
            if self.inference.backend not in {InferenceBackend.API, InferenceBackend.REPLAY, InferenceBackend.SERVING_SIM}:
                raise ValueError("agent.driver=openclaw requires inference.backend=api, replay or serving_sim")
            if "api_key" in self.inference.configuration:
                raise ValueError("model credentials must be injected from an environment variable")
        names = [policy.name for policy in self.policies]
        if len(names) != len(set(names)):
            raise ValueError("policy names must be unique")
        admissions = {policy.admission for policy in self.policies}
        if (self.resources.snapshot_mechanism == "incremental-cow"
                and self.resources.snapshot_storage != "warm-only"
                and any(policy.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE
                        for policy in self.policies)
                and not (self.resources.cold_snapshot_root or "").strip() and not peer_storage):
            raise ValueError("incremental-cow reclamation requires resources.cold_snapshot_root")
        if self.resources.snapshot_storage == "warm-only":
            if not self.resources.warm_snapshot_root or self.resources.warm_memory_capacity_mib <= 0:
                raise ValueError("warm-only requires warm_snapshot_root and positive warm_memory_capacity_mib")
        if not self.resources.local_memory_cgroup:
            raise ValueError("experiments require resources.local_memory_cgroup for physical accounting")
        if AdmissionPolicy.FIXED in admissions:
            fixed = self.resources.static_tool_memory_mib
            if fixed is None:
                raise ValueError("fixed admission requires resources.static_tool_memory_mib")
            if fixed <= self.resources.small_tool_admission_bypass_mib:
                raise ValueError("fixed admission requires static_tool_memory_mib above "
                                 "small_tool_admission_bypass_mib; lower the bypass or set it to 0")
        if (AdmissionPolicy.PREDICTED in admissions or self.execution.tool_call_cpu_policy == 'b'
                or self.execution.mpam_class_policy is not None) and not self.resources.prediction_artifact:
            raise ValueError("predicted admission or B/MPAM duration placement requires a validated prediction_artifact")
        if self.resources.prediction_mode == 'host-live':
            if not self.resources.prediction_artifact:
                raise ValueError('host-live requires an explicit validated seed prediction_artifact')
            if self.agent.driver is not AgentDriver.OPENCLAW:
                raise ValueError('host-live requires the OpenClaw Runtime/Tool workflow')
        if self.agent.subagents:
            if self.agent.driver is not AgentDriver.OPENCLAW or self.inference.backend is not InferenceBackend.API:
                raise ValueError('agent.subagents requires OpenClaw with inference.backend=api; single-trajectory replay/simulator inputs do not describe child trajectories')
            if self.resources.prediction_mode != 'host-live':
                raise ValueError('agent.subagents requires host-live prediction for shared Runtime/Tool identity and execution binding')
            if any(p.runtime_snapshot for p in self.policies):
                raise ValueError('agent.subagents requires mechanisms.idle_reclaim.scope=tool: shared Runtime remains resident while child sessions can run')
        if self.resources.observe_predictions and not self.resources.prediction_artifact:
            raise ValueError("observe_predictions requires prediction_artifact from experiment train")
        return self


class ExperimentArm(StrictFrozenModel):
    arm_id: str
    spec_digest: str
    case: WorkloadCase
    session_cases: tuple[WorkloadCase, ...] = ()
    session_assignment: SessionAssignment = SessionAssignment.SINGLE_CASE
    rollouts_per_case: int = Field(default=1, ge=1)
    repetition: int
    concurrency: int
    policy: PolicySpec
    agent: AgentSpec
    inference: InferenceSpec
    runtime: RuntimeSandboxSpec
    sandbox: SandboxSpec
    execution: ExecutionSpec
    resources: ResourcesSpec
    validation: ValidationSpec


def effective_spec(spec: ExperimentSpec, policy: PolicySpec) -> ExperimentSpec:
    """Validate one fully resolved arm through the same worker schema."""
    raw = spec.model_dump(mode='json')
    raw.update(schema_version=3, design=None)
    raw['resources'].update(policy.resource_overrides)
    raw['execution'].update(policy.execution_overrides)
    raw['policies'] = [policy.model_dump(mode='json')]
    raw['policies'][0].update(resource_overrides={}, execution_overrides={})
    return ExperimentSpec.model_validate(raw)


def canonical_json(value: BaseModel | dict[str, Any]) -> str:
    raw = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
    return json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def spec_digest(spec: ExperimentSpec) -> str:
    if spec.schema_version == 4:
        from .design import export_design
        return hashlib.sha256(canonical_json(export_design(spec)).encode()).hexdigest()
    return hashlib.sha256(canonical_json(spec).encode()).hexdigest()


def expand_matrix(spec: ExperimentSpec) -> tuple[ExperimentArm, ...]:
    digest = spec_digest(spec)
    arms: list[ExperimentArm] = []
    workload_cases = load_workload_cases(spec.workload)
    case_groups = (
        ((workload_cases[0], workload_cases),)
        if spec.workload.session_assignment in {
            SessionAssignment.ROUND_ROBIN, SessionAssignment.UNIQUE, SessionAssignment.GROUPED,
        }
        else tuple((case, (case,)) for case in workload_cases)
    )
    for case, session_cases in case_groups:
        for repetition in range(spec.workload.repetitions):
            for concurrency in spec.execution.concurrency_levels:
                for policy in spec.policies:
                    resources = spec.resources
                    execution = spec.execution
                    if spec.schema_version == 4:
                        resolved = effective_spec(spec, policy)
                        resources, execution = resolved.resources, resolved.execution
                    identity = {"spec_digest": digest,
                                "case_ids": [item.case_id for item in session_cases],
                                "session_assignment": spec.workload.session_assignment,
                                "repetition": repetition, "concurrency": concurrency,
                                "policy": policy.model_dump(mode="json")}
                    arm_id = hashlib.sha256(canonical_json(identity).encode()).hexdigest()[:24]
                    arms.append(ExperimentArm(
                        arm_id=arm_id, spec_digest=digest, case=case,
                        session_cases=session_cases,
                        session_assignment=spec.workload.session_assignment,
                        rollouts_per_case=spec.workload.rollouts_per_case,
                        repetition=repetition, concurrency=concurrency, policy=policy,
                        agent=spec.agent, inference=spec.inference, runtime=spec.runtime,
                        sandbox=spec.sandbox,
                        execution=execution, resources=resources,
                        validation=spec.validation,
                    ))
    if spec.execution.randomized_order:
        random.Random(spec.execution.random_seed).shuffle(arms)
    return tuple(arms)


def load_workload_cases(workload: WorkloadSpec) -> tuple[WorkloadCase, ...]:
    if workload.cases:
        return workload.cases
    path = Path(workload.input)
    if workload.source is WorkloadSource.RECORDED_TRACE:
        return (WorkloadCase(case_id=path.stem or "recorded-trace", source=workload.source,
                             source_reference=str(path), replay_trace_reference=str(path)),)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read workload input {path}: {exc}") from exc
    if not isinstance(raw, (dict, list)):
        raise ValueError(f"{path}: workload input must be an object or a list")
    records = raw if isinstance(raw, list) else raw.get(
        "tasks" if workload.source is WorkloadSource.SWE_REBENCH else "cases", [])
    if not isinstance(records, list):
        raise ValueError("workload input must contain a list")
    cases: list[WorkloadCase] = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("every workload record must be an object")
        case_id = str(record.get("instance_id") or record.get("task_id") or record.get("case_id") or record.get("id") or "").strip()
        if not case_id:
            raise ValueError("every workload record needs an id")
        replay_reference = record.get("replay_trace_reference")
        if replay_reference and not Path(str(replay_reference)).is_absolute():
            replay_reference = str((path.parent / str(replay_reference)).resolve())
        cases.append(WorkloadCase(
            case_id=case_id,
            qos_class=record.get("qos_class", "neutral"),
            prompt=str(record.get("problem_statement") or record.get("problem") or record.get("prompt") or ""),
            source=workload.source,
            source_reference=str(record.get("source_reference") or path),
            repository=str(record.get("repo") or record.get("repository") or "") or None,
            base_commit=str(record.get("base_commit") or "") or None,
            replay_trace_reference=(
                str(replay_reference) if replay_reference else None
            ),
            validation=record.get("validation_command") or record.get("validation"),
            sandbox=record.get("sandbox"),
            snapshot_reuse_probability=record.get("snapshot_reuse_probability"),
            metadata={key: value for key, value in record.items() if key not in {
                "instance_id", "task_id", "case_id", "id", "problem_statement", "problem",
                "prompt", "repo", "repository", "base_commit", "validation_command", "validation",
                "source_reference", "replay_trace_reference", "sandbox",
                "snapshot_reuse_probability", "metadata", "qos_class"}
            } | (record.get("metadata") or {}),
        ))
    if not cases:
        raise ValueError("workload manifest contains no cases")
    if workload.session_assignment is SessionAssignment.ROUND_ROBIN and len(cases) < 2:
        raise ValueError("round_robin session assignment requires at least two cases")
    return tuple(cases)


def load_experiment(path: Path) -> ExperimentSpec:
    from .configuration import load_frozen
    return load_frozen(path)


def ensure_supported_experiment(spec: ExperimentSpec) -> None:
    # Internal models already enforce all mechanism combinations.
    for policy in spec.policies:
        policy.valid_tuple()
