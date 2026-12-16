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

from .spec_types import (
    AdmissionPolicy, AgentDriver, ArrivalSchedule, EvictionPolicy, InferenceBackend,
    ReclamationPolicy, RestorePolicy, RuntimeControl, SessionAssignment, SnapshotTier, WorkloadSource,
)
from .topology import ComputeNode, parse_cpu_list, validate_compute_nodes


class StrictFrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MpamToolClass(StrictFrozenModel):
    name: str = Field(pattern=r'^[a-z][a-z0-9_]*$')
    protect_long: bool = True
    prefixes: tuple[tuple[str, ...], ...] = Field(min_length=1)
    ways: tuple[Annotated[int, Field(strict=True, ge=1)],
                Annotated[int, Field(strict=True, ge=1)],
                Annotated[int, Field(strict=True, ge=1)]]

    @model_validator(mode='after')
    def valid_rule(self):
        if any(not p or any(not t or any(c.isspace() for c in t) or
                            any(c in t for c in '*?/$`;|&<>') for t in p)
               for p in self.prefixes):
            raise ValueError('MPAM prefixes require literal executable/module and argument tokens, not hashes or globs')
        if any(t.startswith('sha256:') for p in self.prefixes for t in p):
            raise ValueError('MPAM class rules do not accept command hashes')
        if list(self.ways) != sorted(self.ways):
            raise ValueError('MPAM class ways must not decrease with duration')
        return self


class MpamPressurePolicy(StrictFrozenModel):
    cpu_enter: float = Field(default=0.70, gt=0, le=1, allow_inf_nan=False)
    cpu_exit: float = Field(default=0.50, ge=0, lt=1, allow_inf_nan=False)
    min_active_vms: int = Field(default=8, ge=2)
    min_protected_vms: int = Field(default=2, ge=1)
    enter_samples: int = Field(default=2, ge=1)
    sample_max_age_seconds: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    idle_grace_seconds: float = Field(default=0.5, ge=0, allow_inf_nan=False)

    @model_validator(mode='after')
    def valid_pressure(self):
        if self.cpu_exit >= self.cpu_enter:
            raise ValueError('MPAM pressure requires cpu_exit < cpu_enter')
        if self.min_protected_vms >= self.min_active_vms:
            raise ValueError('MPAM pressure requires min_protected_vms < min_active_vms')
        return self


class MpamInterferenceRule(StrictFrozenModel):
    name: str = Field(pattern=r'^[a-z][a-z0-9_]*$')
    restricted_classes: tuple[str, ...] = Field(min_length=1)
    protected_classes: tuple[str, ...] = Field(min_length=1)
    required_classes: tuple[str, ...] = ()
    restricted_repositories: tuple[str, ...] = Field(min_length=1)
    protected_repositories: tuple[str, ...] = Field(min_length=1)
    ways: int = Field(default=8, ge=1)
    evidence: Literal['candidate', 'paired'] = 'candidate'
    evidence_reference: str = Field(min_length=1)
    net_gain_lower_bound: float | None = Field(default=None, gt=0, lt=1, allow_inf_nan=False)

    @model_validator(mode='after')
    def valid_evidence(self):
        if not set(self.required_classes) <= (set(self.restricted_classes) & set(self.protected_classes)):
            raise ValueError('MPAM required classes must be permitted on both sides')
        if (self.evidence == 'paired') != (self.net_gain_lower_bound is not None):
            raise ValueError('paired MPAM evidence requires a positive net_gain_lower_bound; candidates cannot claim it')
        if any('/' not in r or any(c in r for c in '*?') for r in
               (*self.restricted_repositories, *self.protected_repositories)):
            raise ValueError('MPAM interference requires explicit owner/repository identities')
        return self


class MpamInterferencePolicy(StrictFrozenModel):
    rules: tuple[MpamInterferenceRule, ...] = Field(min_length=1)
    allow_unvalidated: bool = False
    min_active_vms: int = Field(default=8, ge=2)
    min_protected_vms: int = Field(default=2, ge=1)
    max_restricted_vms: int = Field(default=1, ge=1)
    min_overlap_seconds: float = Field(default=20, gt=0, allow_inf_nan=False)
    switch_p95_seconds: float = Field(default=0.05037, gt=0, allow_inf_nan=False)
    switch_budget_fraction: float = Field(default=0.005, gt=0, lt=1, allow_inf_nan=False)

    @model_validator(mode='after')
    def valid_interference(self):
        if self.min_protected_vms >= self.min_active_vms:
            raise ValueError('MPAM interference requires protected VMs < active VMs')
        if len({r.name for r in self.rules}) != len(self.rules):
            raise ValueError('MPAM interference rule names must be unique')
        return self


class MpamFeedbackPolicy(StrictFrozenModel):
    enabled: bool = True
    random_seed: int = 20261216
    candidate_ways: tuple[Annotated[int, Field(strict=True, ge=1)], ...] = (24, 16, 8)
    min_active_vms: int = Field(default=4, ge=2)
    cohort_vms: int = Field(default=8, ge=2, le=16)
    donor_vms: int = Field(default=1, ge=1, le=4)
    min_age_seconds: float = Field(default=5, gt=0, allow_inf_nan=False)
    sample_seconds: float = Field(default=1, ge=0.25, allow_inf_nan=False)
    window_seconds: float = Field(default=4, ge=1, allow_inf_nan=False)
    min_window_seconds: float = Field(default=1, ge=0.25, allow_inf_nan=False)
    settle_seconds: float = Field(default=1, ge=0, allow_inf_nan=False)
    hold_seconds: float = Field(default=30, ge=1, allow_inf_nan=False)
    cooldown_seconds: float = Field(default=15, ge=0, allow_inf_nan=False)
    min_gain: float = Field(default=0.02, gt=0, lt=1, allow_inf_nan=False)
    min_peer_miss_reduction: float = Field(default=0.01, ge=0, lt=1, allow_inf_nan=False)
    max_donor_loss: float = Field(default=0.05, gt=0, lt=1, allow_inf_nan=False)
    max_baseline_drift: float = Field(default=0.20, gt=0, lt=1, allow_inf_nan=False)
    min_counter_running: float = Field(default=0.95, gt=0, le=1, allow_inf_nan=False)
    confirmations: int = Field(default=2, ge=2)

    @model_validator(mode='after')
    def valid_feedback(self):
        if not self.candidate_ways or list(self.candidate_ways) != sorted(set(self.candidate_ways), reverse=True):
            raise ValueError('MPAM feedback candidate_ways must be unique and descending')
        if self.window_seconds < self.sample_seconds:
            raise ValueError('MPAM feedback window must be at least one sample')
        if not self.sample_seconds <= self.min_window_seconds <= self.window_seconds:
            raise ValueError('MPAM feedback min window must be between sample and initial window')
        if self.donor_vms >= min(self.cohort_vms, self.min_active_vms):
            raise ValueError('MPAM feedback requires observed peers outside the donor pool')
        return self


class MpamClassPolicy(StrictFrozenModel):
    layout: Literal['nested', 'short_isolated', 'pressure_shared', 'interference_shared', 'feedback_shared'] = 'nested'
    pressure: MpamPressurePolicy | None = None
    interference: MpamInterferencePolicy | None = None
    feedback: MpamFeedbackPolicy | None = None
    duration_source: Literal['tool', 'lattice'] = 'tool'
    short_seconds: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    long_seconds: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    classes: tuple[MpamToolClass, ...] = ()

    @model_validator(mode='after')
    def valid_policy(self):
        if (self.layout == 'feedback_shared') != (self.feedback is not None):
            raise ValueError('MPAM feedback settings require feedback_shared layout and vice versa')
        if self.layout == 'feedback_shared' and self.classes:
            raise ValueError('MPAM feedback uses live counters, not tool class rules')
        if self.layout != 'feedback_shared' and not self.classes:
            raise ValueError('MPAM class layouts require at least one class')
        if (self.layout == 'interference_shared') != (self.interference is not None):
            raise ValueError('MPAM interference settings require interference_shared layout and vice versa')
        if (self.layout == 'pressure_shared') != (self.pressure is not None):
            raise ValueError('MPAM pressure settings require pressure_shared layout and vice versa')
        if self.short_seconds >= self.long_seconds:
            raise ValueError('MPAM requires short_seconds < long_seconds')
        names = [c.name for c in self.classes]
        prefixes = [p for c in self.classes for p in c.prefixes]
        if len(set(names)) != len(names) or len(set(prefixes)) != len(prefixes):
            raise ValueError('MPAM class names and prefixes must be unique')
        if self.interference is not None:
            widths = {w for c in self.classes for w in c.ways}
            for rule in self.interference.rules:
                if not set((*rule.restricted_classes, *rule.protected_classes)) <= set(names):
                    raise ValueError('MPAM interference rules reference unknown classes')
                if rule.ways not in widths:
                    raise ValueError('MPAM interference rule ways must occur in class ways')
        if self.layout == 'short_isolated':
            widths = {c.ways for c in self.classes}
            if len(widths) != 1 or self.classes[0].ways[1] != self.classes[0].ways[2]:
                raise ValueError('short_isolated requires identical short/long widths in every class and medium == long')
        return self


class ToolPlacementGroup(StrictFrozenModel):
    parent_node_id: str = Field(min_length=1)
    packed: tuple[int, int, int, int]
    spread: tuple[int, int, int, int]
    within_numa: tuple[int, int, int, int] | None = None

    @field_validator('packed', 'spread', 'within_numa')
    @classmethod
    def distinct_cpus(cls, value):
        if value is not None and (len(set(value)) != 4 or min(value) < 0):
            raise ValueError('each layout requires four distinct nonnegative CPU IDs')
        return value


class ToolPlacementMpamTreatment(StrictFrozenModel):
    name: str = Field(pattern=r'^[a-z][a-z0-9_-]*$')
    layout: Literal['packed', 'spread', 'within_numa'] = 'spread'
    masks: tuple[Annotated[int, Field(strict=True, ge=1)],
                 Annotated[int, Field(strict=True, ge=1)],
                 Annotated[int, Field(strict=True, ge=1)],
                 Annotated[int, Field(strict=True, ge=1)]]


class ToolPlacementStudySpec(StrictFrozenModel):
    targets_file: str = Field(min_length=1)
    prefix_sequences_file: str = Field(min_length=1)
    groups: tuple[ToolPlacementGroup, ...] = Field(min_length=1)
    strata: tuple[Literal['long', 'short'], ...] = ('long', 'short')
    repetitions: int = Field(default=1, ge=1)
    isolation_domain: Literal['llc', 'cluster'] = 'llc'
    random_seed: int = 0
    control_timeout_seconds: int = Field(default=86400, ge=3600)
    max_targets_per_case: int | None = Field(default=None, ge=1)
    mpam_treatments: tuple[ToolPlacementMpamTreatment, ...] = ()

    @model_validator(mode='after')
    def valid_mpam_treatments(self):
        names = [t.name for t in self.mpam_treatments]
        if len(names) != len(set(names)):
            raise ValueError('MPAM study treatment names must be unique')
        if any(t.layout == 'within_numa' for t in self.mpam_treatments) and any(
                g.within_numa is None for g in self.groups):
            raise ValueError('MPAM treatment requires within_numa in every group')
        return self


class MemoryActionCostSpec(StrictFrozenModel):
    """Empirical costs used to compare live borrowing with WARM eviction.

    The rates are workload- and host-specific measurements over configured VM
    GiB.  They intentionally do not derive an application slowdown from a raw
    NUMA latency or bandwidth number.
    """

    provenance: str = Field(min_length=1)
    live_borrow_service_seconds_per_gib: float = Field(gt=0, allow_inf_nan=False)
    live_borrow_runtime_penalty_seconds_per_gib: float = Field(
        ge=0, allow_inf_nan=False,
    )
    warm_checkpoint_seconds_per_gib: float = Field(gt=0, allow_inf_nan=False)
    warm_restore_seconds_per_gib: float = Field(gt=0, allow_inf_nan=False)
    cold_checkpoint_seconds_per_gib: float | None = Field(
        default=None, gt=0, allow_inf_nan=False,
    )
    cold_restore_seconds_per_gib: float | None = Field(
        default=None, gt=0, allow_inf_nan=False,
    )
    expected_restore_probability: float = Field(ge=0, le=1, allow_inf_nan=False)
    remote_access_latency_ns: float | None = Field(
        default=None, gt=0, allow_inf_nan=False,
    )
    remote_stream_bandwidth_mib_per_second: float | None = Field(
        default=None, gt=0, allow_inf_nan=False,
    )


class SnapshotResidencyCostSpec(StrictFrozenModel):
    """Measured restore costs used by the WARM/SSD residency policy."""

    provenance: str = Field(min_length=1)
    warm_restore_seconds_per_gib: float = Field(gt=0, allow_inf_nan=False)
    cold_restore_seconds_per_gib: float = Field(gt=0, allow_inf_nan=False)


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
    collaboration_policy: Literal['off', 'retention-only', 'joint-kv'] = 'off'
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
            'tool_placement_control_timeout_seconds': 'execution.tool_placement.control_timeout_seconds',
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


class SnapshotBranchingSpec(StrictFrozenModel):
    """One BPO-style parent/branch scheduling arm.

    ``concurrency_levels`` remains the public bound on simultaneous rollout
    VMs.  This object describes the fixed workload shared by all comparison
    arms; placement policy is still selected by ``mechanisms.placement``.
    """

    pressure: Literal["compute-memory", "local-disk"]
    transfer_mode: Literal["shared-relay", "peer-direct"] = "shared-relay"
    parent_nodes: tuple[str, ...] = (
        *("node0" for _ in range(12)), *("node1" for _ in range(4)),
    )
    branches_per_parent: int = Field(default=8, ge=1)
    arrival_batches: tuple[int, ...] = (32, 32, 32, 32)
    arrival_batch_interval_seconds: float = Field(
        default=1.0, ge=0, allow_inf_nan=False,
    )
    per_node_concurrency: int = Field(default=32, ge=1)
    per_node_memory_mib: int = Field(default=32768, ge=128)
    migration_threshold_seconds: float = Field(
        default=0.25, ge=0, allow_inf_nan=False,
    )
    initial_restore_seconds: float = Field(
        default=0.5, gt=0, allow_inf_nan=False,
    )
    initial_transfer_mib_per_second: float = Field(
        default=256.0, gt=0, allow_inf_nan=False,
    )
    parent_memory_state_mib: int = Field(default=64, ge=1)
    parent_rootfs_payload_mib: int = Field(default=16, ge=1)
    branch_memory_work_mib: int = Field(default=128, ge=1)
    branch_file_work_mib: int = Field(default=64, ge=1)
    branch_disk_reservation_mib: int = Field(default=128, ge=1)
    branch_cpu_rounds: int = Field(default=48, ge=1)
    command_timeout_seconds: float = Field(
        default=300.0, gt=0, allow_inf_nan=False,
    )
    snapshot_version: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def complete_arrival_plan(self) -> "SnapshotBranchingSpec":
        rollouts = len(self.parent_nodes) * self.branches_per_parent
        if sum(self.arrival_batches) != rollouts:
            raise ValueError(
                "snapshot branching arrival_batches must sum to "
                f"parents x branches ({rollouts})"
            )
        if len(set(self.parent_nodes)) != 2:
            raise ValueError("snapshot branching requires exactly two logical parent nodes")
        return self


class PeerTransferEndpoint(StrictFrozenModel):
    netns: str = Field(min_length=1, pattern=r"^[a-zA-Z0-9_.-]+$")
    address: str = Field(min_length=1)
    port: int = Field(default=19450, ge=1, le=65535)


class PeerRestoreCosts(StrictFrozenModel):
    """Frozen calibration inputs, distinct from configured bandwidth limits."""
    provenance: str = Field(min_length=1)
    effective_transfer_mib_per_second: float = Field(gt=0, allow_inf_nan=False)
    import_seconds: float = Field(ge=0, allow_inf_nan=False)
    native_restore_seconds: float = Field(ge=0, allow_inf_nan=False)
    resource_wait_seconds: float = Field(ge=0, allow_inf_nan=False)


class SnapshotSchedulingStorageSpec(StrictFrozenModel):
    """Applied logical-node storage used by the snapshot scheduling study."""

    topology: Literal["simulated-shared", "peer-local-ssd"] = "simulated-shared"
    transport: Literal["simulated", "peer-network"] = "simulated"
    local_roots: dict[str, str]
    shared_mounts: dict[str, str] = Field(default_factory=dict)
    warm_root: str
    local_capacity_mib: int | None = Field(default=None, ge=512)
    shared_capacity_mib: int | None = Field(default=None, ge=512)
    local_capacity_mib_by_node: dict[str, int] = Field(default_factory=dict)
    transfer_endpoints: dict[str, PeerTransferEndpoint] = Field(default_factory=dict)
    restore_costs: PeerRestoreCosts | None = None
    native_control_socket: str | None = None
    transfer_timeout_seconds: float = Field(default=300, gt=0, allow_inf_nan=False)
    warm_capacity_mib: int = Field(default=32768, ge=1)
    host_receipt: str = Field(min_length=1)

    @model_validator(mode="after")
    def two_isolated_nodes(self) -> "SnapshotSchedulingStorageSpec":
        nodes = set(self.local_roots)
        if len(nodes) != 2:
            raise ValueError("snapshot storage requires exactly two local node roots")
        if self.topology == "peer-local-ssd":
            socket = PurePosixPath(self.native_control_socket or '')
            if not socket.is_absolute() or '..' in socket.parts:
                raise ValueError("peer-local-ssd requires an absolute native_control_socket")
            if self.transport != "peer-network" or self.shared_mounts or self.shared_capacity_mib is not None:
                raise ValueError("peer-local-ssd requires peer-network and forbids shared SSD/NFS mounts")
            if set(self.local_capacity_mib_by_node) != nodes or any(
                value < 512 for value in self.local_capacity_mib_by_node.values()
            ):
                raise ValueError("peer-local-ssd requires a capacity of at least 512 MiB for each node")
            if set(self.transfer_endpoints) != nodes:
                raise ValueError("peer-local-ssd requires a transfer endpoint for each node")
        elif set(self.shared_mounts) != nodes or self.local_capacity_mib is None or self.shared_capacity_mib is None:
            raise ValueError(
                "snapshot storage requires the same two node IDs in "
                "local_roots and shared_mounts"
            )
        paths = [*self.local_roots.values(), *self.shared_mounts.values(), self.warm_root]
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


class SnapshotPageProfileSpec(StrictFrozenModel):
    """Sparse, profiling-only access-window telemetry for restored VM pages."""

    roles: tuple[Literal["runtime", "tool"], ...] = ("runtime", "tool")
    case_ids: tuple[str, ...] = Field(min_length=1)
    interval_seconds: float = Field(default=2.0, ge=0.1, allow_inf_nan=False)
    max_windows_per_generation: int = Field(default=3600, ge=1, le=65535)
    force_model_wait_checkpoints: bool = False
    checkpoint_tiers: tuple[Literal["warm", "cold"], ...] = ()

    @model_validator(mode="after")
    def unique_values(self):
        if not self.roles:
            raise ValueError("snapshot_page_profile.roles must not be empty")
        if len(set(self.roles)) != len(self.roles):
            raise ValueError("snapshot_page_profile.roles must be unique")
        if len(set(self.case_ids)) != len(self.case_ids):
            raise ValueError("snapshot_page_profile.case_ids must be unique")
        if self.force_model_wait_checkpoints and not self.checkpoint_tiers:
            raise ValueError(
                "snapshot_page_profile.checkpoint_tiers is required when "
                "force_model_wait_checkpoints is true"
            )
        if not self.force_model_wait_checkpoints and self.checkpoint_tiers:
            raise ValueError(
                "snapshot_page_profile.checkpoint_tiers requires "
                "force_model_wait_checkpoints"
            )
        return self


class SnapshotCheckpointGateSpec(StrictFrozenModel):
    """Evaluation-only COLD checkpoints at real model-wait boundaries.

    This keeps checkpoint/restore populations identical between a demand arm
    and a speculative-preparation arm.  It is deliberately separate from page
    profiling and from the production pressure policy.
    """

    case_ids: tuple[str, ...] = Field(min_length=1)
    checkpoint_tiers: tuple[Literal["warm", "cold"], ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_values(self):
        if len(set(self.case_ids)) != len(self.case_ids):
            raise ValueError("snapshot_checkpoint_gate.case_ids must be unique")
        return self


class IdlePageReclaimSpec(StrictFrozenModel):
    max_mib: int = Field(default=256, ge=1, strict=True)
    min_run_kib: int = Field(default=4, ge=4, strict=True)
    min_reclaimed_mib: int = Field(default=32, ge=1, strict=True)

    @model_validator(mode='after')
    def valid_limits(self):
        if self.min_run_kib % 4 or self.min_run_kib > self.max_mib * 1024:
            raise ValueError('idle_page_reclaim.min_run_kib must be 4 KiB aligned and fit max_mib')
        if self.min_reclaimed_mib > self.max_mib:
            raise ValueError('idle_page_reclaim.min_reclaimed_mib must not exceed max_mib')
        return self


class SnapshotPageManagementSpec(StrictFrozenModel):
    """Bounded snapshot preparation of authoritative shared-lineage ranges."""

    mode: Literal["gpu_event", "state_driven"] = "gpu_event"
    candidate_source: Literal["shared_lineage", "restore_resident", "tool_access"] = "shared_lineage"
    backend: Literal["page_cache", "warm_blocks", "pinned_page_cache"] = "page_cache"
    access_history_steps: int = Field(default=3, ge=1, le=16)
    warm_cache_max_mappings: int = Field(default=4096, ge=1, le=16384)
    shared_node_limit_mib: int | None = Field(default=None, ge=1)
    warm_cache_mib: int = Field(default=1024, ge=1)
    warm_cache_vmm_binary: str | None = None
    observe_after_seconds: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    trigger_event: Literal["queued", "prefill_start"] = "prefill_start"
    runtime_trigger_event: Literal["queued", "prefill_start", "first_token"] = "prefill_start"
    tool_trigger_event: Literal["queued", "prefill_start", "first_token", "disabled"] = "first_token"
    expansion_budget_mib: int = Field(default=1024, ge=1)
    prefetch_budget_mib: int = Field(ge=1)
    per_vm_prefetch_mib: int = Field(default=32, ge=1)
    max_inflight_mib: int = Field(default=128, ge=1)
    io_workers: int = Field(default=2, ge=1, le=32)
    candidate_chunk_kib: int = Field(default=128, ge=4, le=4096)
    prefetch_merge_kib: int | None = Field(default=None, ge=4, le=4096)
    batch_window_milliseconds: float = Field(
        default=25.0, ge=0, le=1000, allow_inf_nan=False,
    )
    prefetch_bandwidth_mib_s: float = Field(
        default=256.0, gt=0, allow_inf_nan=False,
    )
    max_ranges_per_vm: int = Field(default=512, ge=1, le=65536)
    signal_max_age_seconds: float = Field(
        default=5.0, gt=0, allow_inf_nan=False,
    )

    @model_validator(mode="after")
    def valid_budgets(self):
        if self.candidate_source == 'tool_access' and self.candidate_chunk_kib != 4:
            raise ValueError('tool_access requires candidate_chunk_kib: 4; do not label unobserved neighboring pages hot')
        if self.backend == 'pinned_page_cache' and self.candidate_source != 'tool_access':
            raise ValueError('pinned_page_cache requires tool_access candidates')
        if self.prefetch_merge_kib is not None:
            if self.backend not in {"page_cache", "pinned_page_cache"} or self.candidate_source not in {"restore_resident", "tool_access"}:
                raise ValueError("prefetch_merge_kib requires page_cache/pinned_page_cache and a working set")
            if (self.prefetch_merge_kib % 4
                    or self.prefetch_merge_kib < self.candidate_chunk_kib
                    or self.prefetch_merge_kib > self.max_inflight_mib * 1024):
                raise ValueError("prefetch_merge_kib must be 4 KiB aligned, at least candidate_chunk_kib and within max_inflight_mib")
        if self.backend == "warm_blocks" and not self.warm_cache_vmm_binary:
            raise ValueError("warm_blocks requires warm_cache_vmm_binary pointing to the installed patched shim")
        if self.candidate_chunk_kib % 4 or self.candidate_chunk_kib & (self.candidate_chunk_kib - 1):
            raise ValueError(
                "snapshot_page_management.candidate_chunk_kib must be a 4 KiB-aligned power of two"
            )
        if self.per_vm_prefetch_mib > self.max_inflight_mib:
            raise ValueError(
                "snapshot_page_management.per_vm_prefetch_mib exceeds max_inflight_mib"
            )
        if self.max_inflight_mib > self.prefetch_budget_mib:
            raise ValueError(
                "snapshot_page_management.max_inflight_mib exceeds prefetch_budget_mib"
            )
        if self.candidate_chunk_kib > self.max_inflight_mib * 1024:
            raise ValueError("snapshot page candidate chunk exceeds max_inflight_mib")
        return self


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
    finishing_lead_seconds: float = Field(default=5., gt=0, allow_inf_nan=False)
    progress_min_interval_seconds: float = Field(default=1., gt=0, allow_inf_nan=False)
    progress_min_delta_seconds: float = Field(default=.5, gt=0, allow_inf_nan=False)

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
        if self.gpu_scheduler_bridge and self.endpoint is not None:
            raise ValueError(
                'clawtune_signals.gpu_scheduler_bridge and endpoint are mutually exclusive'
            )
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


L3Mask = Annotated[int, Field(strict=True, ge=1)]


class ToolCallCpuLocalitySpec(StrictFrozenModel):
    idle_hold_seconds: float = Field(default=1.0, gt=0, le=5, allow_inf_nan=False)
    cooldown_seconds: float = Field(default=2.0, gt=0, allow_inf_nan=False)


class ToolCallCpuSpilloverSpec(StrictFrozenModel):
    home_min_utilization: float = Field(default=.90, gt=0, le=1, allow_inf_nan=False)
    peer_max_utilization: float = Field(default=.80, gt=0, le=1, allow_inf_nan=False)
    group_max_utilization: float = Field(default=.65, gt=0, le=1, allow_inf_nan=False)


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
        "affinity", "snapshot_aware",
    ] = "round_robin"
    placement_cpu_overcommit: float = Field(default=1024.0, ge=1, allow_inf_nan=False)
    template_balance_slack: float = Field(default=0.10, ge=0, le=1, allow_inf_nan=False)
    resume_policy: Literal["home", "load-aware", "cost-aware"] = "home"
    migration_threshold_seconds: float = Field(default=0.25, ge=0, allow_inf_nan=False)
    # C0 is the pre-extension behavior: full selected-NUMA CPU masks and Linux
    # scheduling. C2 is the elapsed-time baseline; B uses pre-call predictions.
    @property
    def llc_poll_interval_seconds(self) -> float:
        return self.tool_call_cpu_poll_interval_seconds

    tool_call_cpu_policy: Literal["c0", "c2", "b", "mpam"] = "c0"
    mpam_class_policy: MpamClassPolicy | None = None
    mpam_background_ways: int = Field(default=14, ge=1)
    mpam_occupancy_interval_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    mpam_defer_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    mpam_min_recent_calls: int = Field(default=0, ge=0)
    mpam_mask_priorities: dict[int, Annotated[int, Field(strict=True, ge=0, le=3)]] = Field(default_factory=dict)
    mpam_protected_heads: tuple[str, ...] = ("pytest", "py.test", "python", "python3")
    mpam_tool_masks: dict[Annotated[str, Field(pattern=r'^[^\s/]+$')],
                          L3Mask | tuple[L3Mask, ...]] = Field(default_factory=dict)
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
    tool_call_cpu_spillover: ToolCallCpuSpilloverSpec | None = None
    tool_call_cpu_locality: ToolCallCpuLocalitySpec | None = None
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
    snapshot_page_profile: SnapshotPageProfileSpec | None = None
    snapshot_checkpoint_gate: SnapshotCheckpointGateSpec | None = None
    snapshot_page_management: SnapshotPageManagementSpec | None = None
    idle_page_reclaim: IdlePageReclaimSpec | None = None
    snapshot_branching: SnapshotBranchingSpec | None = None
    tool_placement: ToolPlacementStudySpec | None = None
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

    @field_validator("mpam_tool_masks")
    @classmethod
    def validate_tool_masks(cls, value):
        for head, masks in value.items():
            if head.startswith('sha256:') and (
                len(head) != 71 or any(c not in '0123456789abcdef' for c in head[7:])
            ):
                raise ValueError('MPAM command keys require sha256: followed by 64 lowercase hex digits')
            if isinstance(masks, tuple) and (
                head == '*' or len(masks) < 2 or len(set(masks)) != len(masks)
            ):
                raise ValueError('MPAM profiling needs distinct masks for a named tool, or a single integer')
        return value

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
    idle_cpu_weight: int | None = Field(default=None, ge=1, lt=100)
    release_history_samples: int = Field(default=3, ge=3, le=8)
    release_forecast_ttl_factor: float = Field(default=3., gt=1, allow_inf_nan=False)
    psi_ratio: float = Field(default=.10, gt=0, le=1, allow_inf_nan=False)
    exit_hysteresis_seconds: float = Field(default=1., gt=0, allow_inf_nan=False)
    cooldown_seconds: float = Field(default=10., gt=0, allow_inf_nan=False)
    action_window_seconds: float = Field(default=2., gt=0, allow_inf_nan=False)
    protection_budget_mib: int = Field(default=256, ge=0)
    max_boosted_vms: int = Field(default=1, ge=0, le=4)
    boost_cpu_weight: int = Field(default=200, ge=100, le=400)
    min_release_mib: int = Field(default=64, ge=1)


class ManagedSnapshotSpec(StrictFrozenModel):
    """Idle snapshot policy; restored pages belong to VM running-memory budgets."""
    library: str = '/usr/local/lib/clawbox/libclawbox-snapshot.so'
    private_storage: Literal['predictive', 'raw', 'tool_warm'] = 'predictive'
    tool_warm_seconds: float = Field(default=30., gt=0, allow_inf_nan=False)
    tool_return_history: bool = False
    raw_restore_io: Literal['direct', 'buffered'] = 'direct'
    access_sample_every: int = Field(default=8, ge=1)
    access_sample_pages: int = Field(default=4096, ge=1)
    access_max_windows: int = Field(default=1, ge=1, le=64)
    access_window_seconds: float = Field(default=.1, gt=0, le=10, allow_inf_nan=False)
    metrics_interval_seconds: float = Field(default=5., gt=0, allow_inf_nan=False)
    placement_interval_seconds: float = Field(default=1., gt=0, allow_inf_nan=False)
    hot_prefetch_mib: int = Field(default=64, ge=0)
    prefetch_profile: Literal['role', 'generic'] = 'role'
    restore_fault_history: bool = False
    local_compressed_mib: int = Field(default=256, ge=0)
    local_root: str = '/dev/shm'
    shared_high: float = Field(default=0.9, gt=0, lt=1)
    shared_low: float = Field(default=0.75, gt=0, lt=1)
    reclaim_mib_per_second: float = Field(default=1024, gt=0, allow_inf_nan=False)
    ssd_restore_mib_per_second: float = Field(default=512, gt=0, allow_inf_nan=False)

    @model_validator(mode='after')
    def ordered_watermarks(self):
        if self.restore_fault_history and self.private_storage == 'predictive':
            raise ValueError('restore_fault_history requires raw or tool_warm private increments')
        if self.tool_return_history and self.private_storage != 'tool_warm':
            raise ValueError('tool_return_history requires managed_snapshot.private_storage=tool_warm')
        if self.raw_restore_io == 'buffered' and self.private_storage != 'raw':
            raise ValueError('buffered restore requires managed_snapshot.private_storage=raw')
        if self.shared_low >= self.shared_high:
            raise ValueError('snapshot shared_low must be below shared_high')
        return self


class ResourcesSpec(StrictFrozenModel):
    managed_snapshot: ManagedSnapshotSpec = Field(default_factory=ManagedSnapshotSpec)
    pressure_control: PressureControlSpec = Field(default_factory=PressureControlSpec)
    lifecycle_admission: Literal["configured-capacity", "os-managed"] = "configured-capacity"
    resident_capacity_accounting: bool = False
    lifecycle_reservation_scale: float = Field(default=1.0, gt=0, le=1, allow_inf_nan=False)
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
    memory_action_costs: MemoryActionCostSpec | None = None
    snapshot_residency_costs: SnapshotResidencyCostSpec | None = None
    template_base_sharing: Literal["disabled", "required"] = "disabled"
    template_base_sharing_artifact: str | None = None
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
        if self.base_template_cache == "required" and (
            self.snapshot_mechanism != "incremental-cow" or not self.lazy_restore
            or not self.warm_snapshot_root or not self.warm_memory_capacity_mib
            or self.warm_numa_node is None
        ):
            raise ValueError("base_template_cache requires incremental-cow, lazy restore and a configured WARM NUMA pool")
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
        if self.memory_action_costs is not None and self.memory_scheduling not in {"joint", "snapshot_only"}:
            raise ValueError("memory_action_costs requires joint or snapshot_only memory scheduling")
        return self


class SnapshotTimingSpec(StrictFrozenModel):
    """Explicit bootstrap budgets; observations replace them within each arm."""

    initial_checkpoint_seconds: float = Field(gt=0, allow_inf_nan=False)
    initial_restore_seconds: float = Field(gt=0, allow_inf_nan=False)
    initial_queue_seconds: float = Field(default=0., ge=0, allow_inf_nan=False)
    prewarm_forecast: Literal['median', 'p25'] = 'median'
    admission_mode: Literal['idle_only', 'queued'] = 'idle_only'
    safety_margin_seconds: float = Field(default=.5, ge=0, allow_inf_nan=False)
    minimum_released_seconds: float = Field(default=1., ge=0, allow_inf_nan=False)
    runtime_respect_prewarm: bool = False
    interleave_restores: bool = False
    demand_restore_headroom: bool = False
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
    template_aware_placement: bool = False
    snapshot_aware_residency: bool = False
    snapshot_next_use_residency: bool = False
    snapshot_restore_promotion: Literal["off", "if_fit"] = "off"
    memory_protection: bool = False
    cpu_release_boost: bool = False
    idle_release_ranking: bool = False
    runtime_snapshot: bool = True
    gpu_reclaim_min_remaining_seconds: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    gpu_signal_max_age_seconds: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    gpu_prewarm: Literal['off', 'eta'] = 'off'
    gpu_prewarm_lead_seconds: float = Field(default=2., gt=0, allow_inf_nan=False)
    snapshot_cost_aware_reclaim: bool = False
    runtime_checkpoint: Literal['always', 'response_pending', 'amortized'] = 'always'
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

    @property
    def coordinates_release(self):
        return self.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE and (
            self.idle_release_ranking or self.runtime_control.coordinates_release
        )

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
        if self.idle_release_ranking or self.runtime_control.coordinates_release:
            raise ValueError("CPU-side model-wait runtime prediction is unsupported; use GPU response forecasts or wait_aware_pressure, without idle_release_ranking or release-cost runtime control")
        if self.deployment == "os-default" and (
            self.admission is not AdmissionPolicy.OFF
            or self.runtime_control not in {RuntimeControl.OFF, RuntimeControl.NO_CONTROL}
            or self.reclamation is not ReclamationPolicy.RESIDENT
            or self.template_aware_placement or self.snapshot_aware_residency
            or self.snapshot_next_use_residency
        ):
            raise ValueError("os-default deployment requires resident VMs with admission and runtime control off")
        if self.eviction not in {EvictionPolicy.NONE, EvictionPolicy.WAIT_AWARE_PRESSURE, EvictionPolicy.GPU_AWARE_PRESSURE}:
            raise ValueError("supported eviction policies: none, wait_aware_pressure, gpu_aware_pressure")
        if self.restore not in {RestorePolicy.NONE, RestorePolicy.REACTIVE}:
            raise ValueError("supported restore policies: none, reactive")
        if self.reclamation is ReclamationPolicy.RESIDENT:
            if self.eviction is not EvictionPolicy.NONE or self.restore is not RestorePolicy.NONE:
                raise ValueError("resident requires eviction=none and restore=none")
        elif self.eviction is EvictionPolicy.NONE or self.restore is RestorePolicy.NONE:
            raise ValueError("snapshot_pause requires an eviction and restore policy")
        if self.snapshot_aware_residency and (
            self.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE
            or self.eviction is EvictionPolicy.NONE
        ):
            raise ValueError(
                "snapshot_aware_residency requires snapshot_pause with an eviction policy"
            )
        if self.snapshot_aware_residency and self.snapshot_next_use_residency:
            raise ValueError(
                "snapshot value and next-use residency policies are mutually exclusive"
            )
        if self.snapshot_next_use_residency and (
            self.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE
        ):
            raise ValueError(
                "snapshot_next_use_residency requires snapshot pause"
            )
        if self.gpu_prewarm == 'eta' and self.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE:
            raise ValueError('GPU prewarm requires snapshot pause')
        if self.snapshot_restore_promotion != "off" and self.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE:
            raise ValueError("restore.promotion requires snapshot pause")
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
            if launch.collaboration_policy != 'joint-kv':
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
        if (self.resources.memory_action_costs is not None
                and self.resources.snapshot_storage == 'tiered'
                and any(p.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE for p in self.policies)
                and (self.resources.memory_action_costs.cold_checkpoint_seconds_per_gib is None
                     or self.resources.memory_action_costs.cold_restore_seconds_per_gib is None)):
            raise ValueError('tiered reclaim requires measured COLD checkpoint and restore costs')
        if (self.execution.snapshot_branching is None
                and self.execution.placement_policy in {'affinity', 'snapshot_aware'}):
            raise ValueError('affinity/snapshot_aware placement requires execution.snapshot_branching; '
                             'ordinary sessions use round_robin, explicit, load_aware or os_default')
        branching = self.execution.snapshot_branching
        storage = self.resources.snapshot_scheduling_storage
        if branching is not None and storage is None:
            raise ValueError(
                "snapshot_branching requires snapshot_scheduling_storage"
            )
        peer_storage = storage is not None and storage.topology == "peer-local-ssd"
        if storage is not None:
            if set(storage.local_roots) != {node.node_id for node in self.resources.compute_nodes}:
                raise ValueError("snapshot storage node IDs must match compute_nodes")
            if storage.warm_capacity_mib != self.resources.warm_memory_capacity_mib:
                raise ValueError("snapshot storage WARM capacity must equal resources.warm_memory_capacity_mib")
            if branching is None and not peer_storage:
                raise ValueError("ordinary trace storage requires topology=peer-local-ssd")
        if self.execution.resume_policy != "home":
            if any(p.runtime_checkpoint != 'always' for p in self.policies):
                raise ValueError('adaptive runtime checkpoint requires resume_policy=home')
            if not peer_storage or branching is not None:
                raise ValueError("non-home resume requires peer-local-ssd in the ordinary trace worker")
            if self.execution.placement_policy == "os_default" or self.execution.session_cpu_slots:
                raise ValueError("non-home resume requires managed compute nodes without fixed session CPU slots")
            if any(p.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE or not p.runtime_snapshot for p in self.policies):
                raise ValueError("non-home resume requires snapshot_pause reclamation of Runtime and Tool")
            if self.execution.resume_policy == "cost-aware" and storage.restore_costs is None:
                raise ValueError("cost-aware resume requires snapshot storage restore_costs with calibration provenance")
        if branching is not None:
            node_ids = {node.node_id for node in self.resources.compute_nodes}
            if len(node_ids) != 2:
                raise ValueError("snapshot branching requires exactly two compute_nodes")
            if set(branching.parent_nodes) != node_ids:
                raise ValueError("snapshot branching parent_nodes must name both compute_nodes")
            if set(storage.local_roots) != node_ids:
                raise ValueError("snapshot storage node IDs must match compute_nodes")
            if self.execution.placement_policy not in {
                "affinity", "load_aware", "snapshot_aware",
            }:
                raise ValueError(
                    "snapshot branching placement must be affinity, load_aware, or snapshot_aware"
                )
            if max(self.execution.concurrency_levels) > (
                len(self.resources.compute_nodes) * branching.per_node_concurrency
            ):
                raise ValueError(
                    "snapshot branching concurrency exceeds the two per-node limits"
                )
            if storage.warm_capacity_mib != self.resources.warm_memory_capacity_mib:
                raise ValueError(
                    "snapshot storage WARM capacity must equal resources.warm_memory_capacity_mib"
                )
            if self.sandbox.memory_mib > branching.per_node_memory_mib:
                raise ValueError("one rollout VM exceeds the per-node memory budget")
            if not self.resources.local_memory_cgroup:
                raise ValueError(
                    "snapshot branching requires resources.local_memory_cgroup for NUMA verification"
                )
            cold_root = (self.resources.cold_snapshot_root or "").strip()
            if not cold_root:
                raise ValueError(
                    "snapshot branching requires resources.cold_snapshot_root "
                    "for direct native memory snapshots"
                )
            cold_path = PurePosixPath(cold_root)
            if not cold_path.is_absolute() or ".." in cold_path.parts:
                raise ValueError(
                    "snapshot branching cold_snapshot_root must be an absolute "
                    "path without '..'"
                )
            if any(policy.admission is not AdmissionPolicy.OFF for policy in self.policies):
                raise ValueError("snapshot branching uses node admission; tool admission must be off")
            if any(policy.reclamation is not ReclamationPolicy.RESIDENT for policy in self.policies):
                raise ValueError("snapshot branching requires resident rollout VMs")
            return self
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
        if self.execution.mpam_class_policy is not None:
            if (self.execution.tool_call_cpu_policy != 'mpam' or self.execution.mpam_tool_masks
                    or self.execution.mpam_defer_seconds or self.execution.mpam_min_recent_calls
                    or self.execution.mpam_mask_priorities):
                raise ValueError('mpam_class_policy requires mpam and cannot mix with legacy masks, priorities or deferral')
        if self.execution.mpam_occupancy_interval_seconds and not (
            self.execution.tool_call_cpu_policy == 'mpam' or
            (self.execution.tool_call_cpu_policy == 'b' and self.execution.mpam_tool_masks)
        ):
            raise ValueError("mpam_occupancy_interval_seconds requires MPAM allocation")
        if self.execution.mpam_tool_masks and self.execution.tool_call_cpu_policy not in ('mpam', 'b'):
            raise ValueError("mpam_tool_masks requires tool_call_cpu_policy: mpam or b")
        if self.execution.mpam_defer_seconds and not self.execution.mpam_tool_masks:
            raise ValueError("mpam_defer_seconds requires mpam_tool_masks")
        if self.execution.mpam_min_recent_calls and not self.execution.mpam_defer_seconds:
            raise ValueError("mpam_min_recent_calls requires positive mpam_defer_seconds")
        if self.execution.mpam_mask_priorities:
            masks = {m for rule in self.execution.mpam_tool_masks.values()
                     for m in ((rule,) if isinstance(rule, int) else rule)}
            if not self.execution.mpam_mask_priorities.keys() <= masks:
                raise ValueError("mpam_mask_priorities requires corresponding mpam_tool_masks")
        if self.execution.tool_call_cpu_locality is not None:
            if (self.execution.tool_call_cpu_policy != 'b'
                    or self.execution.tool_call_cpu_spillover is not None
                    or self.execution.mpam_tool_masks
                    or not self.execution.tool_call_cpu_include_smt):
                raise ValueError('tool_call_cpu_locality requires B with SMT siblings, no spillover and no MPAM masks')
        if self.execution.tool_call_cpu_spillover is not None:
            if (self.execution.tool_call_cpu_policy != 'b'
                    or self.execution.mpam_tool_masks
                    or len(self.resources.compute_nodes) < 2):
                raise ValueError('tool_call_cpu_spillover requires B, at least two compute nodes and no MPAM masks')
            spill = self.execution.tool_call_cpu_spillover
            if not spill.group_max_utilization <= spill.peer_max_utilization < spill.home_min_utilization:
                raise ValueError('tool_call_cpu_spillover requires group_max <= peer_max < home_min utilization')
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
        page_profile = self.execution.snapshot_page_profile
        if page_profile is not None:
            case_ids = {case.case_id for case in cases}
            missing = set(page_profile.case_ids) - case_ids
            if missing:
                raise ValueError(
                    "snapshot_page_profile.case_ids are absent from the workload: "
                    + ", ".join(sorted(missing))
                )
            if self.agent.driver is not AgentDriver.OPENCLAW:
                raise ValueError("snapshot_page_profile requires agent.driver=openclaw")
            if self.resources.snapshot_mechanism != "incremental-cow":
                raise ValueError("snapshot_page_profile requires incremental-cow snapshots")
            if page_profile.force_model_wait_checkpoints and any(
                policy.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE
                or not policy.runtime_snapshot
                for policy in self.policies
            ):
                raise ValueError(
                    "forced snapshot page profiling requires agent_and_tool snapshot pause"
                )
        checkpoint_gate = self.execution.snapshot_checkpoint_gate
        if checkpoint_gate is not None:
            case_ids = {case.case_id for case in cases}
            missing = set(checkpoint_gate.case_ids) - case_ids
            if missing:
                raise ValueError(
                    "snapshot_checkpoint_gate.case_ids are absent from the workload: "
                    + ", ".join(sorted(missing))
                )
            if self.agent.driver is not AgentDriver.OPENCLAW:
                raise ValueError("snapshot_checkpoint_gate requires agent.driver=openclaw")
            if self.inference.backend is not InferenceBackend.SERVING_SIM:
                raise ValueError("snapshot_checkpoint_gate requires inference.backend=serving_sim")
            if self.resources.snapshot_mechanism != "incremental-cow":
                raise ValueError("snapshot_checkpoint_gate requires incremental-cow snapshots")
            if any(
                policy.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE
                or not policy.runtime_snapshot
                for policy in self.policies
            ):
                raise ValueError(
                    "snapshot_checkpoint_gate requires agent_and_tool snapshot pause"
                )
        if self.execution.idle_page_reclaim is not None:
            if self.execution.idle_page_reclaim.max_mib > self.resources.checkpoint_restore_headroom_mib:
                raise ValueError('idle_page_reclaim.max_mib must fit checkpoint_restore_headroom_mib')
            if (self.resources.snapshot_mechanism != 'incremental-cow'
                    or not self.resources.cold_snapshot_root
                    or self.resources.snapshot_scheduling_storage is not None
                    or self.resources.resident_capacity_accounting
                    or self.execution.snapshot_page_profile is not None
                    or self.execution.snapshot_checkpoint_gate is not None
                    or any(not p.runtime_snapshot or p.reclamation is not ReclamationPolicy.SNAPSHOT_PAUSE
                           or p.eviction is EvictionPolicy.NONE for p in self.policies)):
                raise ValueError('idle_page_reclaim requires idle snapshot reclaim, incremental-cow, local COLD storage and physical memory accounting; profiling, checkpoint gates and peer storage are unsupported')
        page_management = self.execution.snapshot_page_management
        if page_management is not None:
            raise ValueError('snapshot_page_management has been replaced by resources.managed_snapshot; remove the old setting')
        if any(policy.snapshot_restore_promotion == "if_fit" for policy in self.policies):
            if (self.resources.snapshot_storage != "tiered"
                    or not self.resources.warm_memory_capacity_mib
                    or not self.resources.warm_snapshot_root
                    or not self.resources.cold_snapshot_root):
                raise ValueError("restore.promotion=if_fit requires tiered storage, WARM capacity and both snapshot roots")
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
        if any(policy.template_aware_placement for policy in self.policies):
            if not self.resources.compute_nodes:
                raise ValueError("template_aware_placement requires resources.compute_nodes")
            if self.execution.placement_policy != "load_aware":
                raise ValueError(
                    "template_aware_placement requires load_aware placement for matched comparisons"
                )
            if self.resources.template_base_sharing != "required":
                raise ValueError("template_aware_placement requires template_base_sharing=required")
        if any(policy.snapshot_aware_residency for policy in self.policies):
            if not cases:
                raise ValueError("snapshot_aware_residency requires explicit workload.cases with reuse probabilities")
            if self.resources.snapshot_storage != "tiered":
                raise ValueError("snapshot_aware_residency requires tiered snapshot storage")
            if self.resources.snapshot_residency_costs is None:
                raise ValueError(
                    "snapshot_aware_residency requires measured resources.snapshot_residency_costs"
                )
            missing_reuse = [
                case.case_id for case in cases
                if case.snapshot_reuse_probability is None
            ]
            if missing_reuse:
                raise ValueError(
                    "snapshot_aware_residency requires snapshot_reuse_probability for "
                    + ", ".join(missing_reuse)
                )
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
                or not self.resources.cold_snapshot_root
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
        study = self.execution.tool_placement
        if study is not None:
            if (not slots or self.agent.driver is not AgentDriver.OPENCLAW
                    or self.inference.backend is not InferenceBackend.REPLAY
                    or any(p.admission is not AdmissionPolicy.OFF or p.runtime_control.adaptive
                           or p.reclamation is not ReclamationPolicy.RESIDENT for p in self.policies)):
                raise ValueError('tool_placement requires OpenClaw replay, exclusive session slots, resident VMs and admission/runtime control off')
            parents = [g.parent_node_id for g in study.groups]
            if parents != [s.node_id for s in slots]:
                raise ValueError('tool_placement groups must correspond to parent session slots in order')
            allowed = set().union(*(parse_cpu_list(node.cpus) for node in nodes))
            for group, slot in zip(study.groups, slots):
                trial_cpus = set(group.packed + group.spread + (group.within_numa or ()))
                if not trial_cpus <= allowed:
                    raise ValueError('tool_placement CPUs must belong to configured compute nodes')
                parent_cpus = parse_cpu_list(slot.cpus)
                if trial_cpus & parent_cpus:
                    raise ValueError('tool_placement parent VMs must use separate cores from measured replicas')
        if slots:
            if (not nodes or not self.resources.local_memory_cgroup
                    or self.execution.placement_policy != 'round_robin'
                    or self.execution.tool_call_cpu_policy != 'c0'
                    or self.execution.snapshot_branching is not None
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
        if AdmissionPolicy.FIXED in admissions and self.resources.static_tool_memory_mib is None:
            raise ValueError("fixed admission requires resources.static_tool_memory_mib")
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
