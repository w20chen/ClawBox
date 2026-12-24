"""One explicit baseline and one workload, compiled into the existing worker."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Literal
import hashlib
import json
import os

import yaml
from pydantic import Field, model_validator

from .design import (
    Conditions, DesignExecution, Environment, Evidence, Measurement,
    Mechanisms, subset,
)
from .spec import (
    AgentSpec, ExperimentSpec, InferenceSpec, MpamClassPolicy, StrictFrozenModel, ValidationSpec,
    SnapshotSchedulingStorageSpec, WorkloadSpec,
)


SUBMISSION_FIELDS = {
    'concurrency_levels', 'max_active_sessions', 'arrival_schedule',
    'normal_arrival_std_seconds', 'session_arrival_offsets_seconds',
    'stagger_interval_seconds', 'poisson_arrival_window_fraction',
    'poisson_arrival_window_seconds', 'random_seed', 'randomized_order',
    'measurement_window_seconds',
}
Submission = subset('Submission', DesignExecution, SUBMISSION_FIELDS)
BaselineExecution = subset('BaselineExecution', DesignExecution,
                           set(DesignExecution.model_fields) - SUBMISSION_FIELDS)
BaselineMeasurement = subset('BaselineMeasurement', Measurement,
                             set(Measurement.model_fields) - {'validation'})


class LLCPreset(StrictFrozenModel):
    """Only LLC-specific differences from a shared C0 baseline."""
    name: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')
    tool_call_cpu_include_smt: bool
    mpam_class_policy: MpamClassPolicy | None = None


class PeerStorageInput(StrictFrozenModel):
    """Host evidence resolved once into the normal frozen storage settings."""
    host_receipt: str
    native_control_socket: str
    restore_calibration: str | None = None

    @model_validator(mode='after')
    def absolute_paths(self):
        for name, value in self.model_dump().items():
            if value is not None and (not PurePosixPath(value).is_absolute()
                                      or '..' in PurePosixPath(value).parts):
                raise ValueError(f'peer_storage.{name} must be an absolute host path')
        return self

    def resolve(self, resources) -> dict:
        from .snapshot_host import SnapshotStorageHostSpec, storage_configuration
        try:
            data = Path(self.host_receipt).read_bytes()
            receipt = json.loads(data)
        except (OSError, ValueError) as exc:
            raise ValueError(f'cannot read peer storage receipt {self.host_receipt}: {exc}') from exc
        if (not isinstance(receipt, dict) or receipt.get('schema_version') != 2
                or receipt.get('status') != 'applied'):
            raise ValueError('peer_storage requires an applied schema-2 host receipt')
        plan = SnapshotStorageHostSpec.model_validate(receipt.get('host_configuration'))
        storage = storage_configuration(plan)
        if receipt.get('storage') != storage:
            raise ValueError('peer storage receipt differs from its host configuration')
        if {n.node_id: n.numa_node for n in resources.compute_nodes} != {
                key: n.numa_node for key, n in plan.nodes.items()}:
            raise ValueError('peer storage NUMA nodes must match compute nodes')
        if (plan.shared_dram.numa_node != resources.warm_numa_node
                or plan.shared_dram.root != resources.warm_snapshot_root
                or resources.warm_memory_capacity_mib > plan.shared_dram.capacity_mib):
            raise ValueError('peer storage WARM pool does not match the experiment')
        storage.update(host_receipt=self.host_receipt, native_control_socket=self.native_control_socket,
                       warm_capacity_mib=resources.warm_memory_capacity_mib)
        if self.restore_calibration:
            calibration = read_document(Path(self.restore_calibration))
            if (calibration.get('measured') is not True
                    or calibration.get('host_receipt_sha256') != hashlib.sha256(data).hexdigest()):
                raise ValueError('restore calibration must be measured against this peer storage receipt')
            costs = calibration.get('costs')
            if not isinstance(costs, dict):
                raise ValueError('restore calibration requires a costs mapping')
            storage['restore_costs'] = {**costs, 'provenance': calibration.get('provenance'),
                                        'measured': True, 'host_receipt_sha256': calibration['host_receipt_sha256']}
        return SnapshotSchedulingStorageSpec.model_validate(storage).model_dump(mode='json')


class BaselineConfig(StrictFrozenModel):
    kind: Literal['clawbox-baseline'] = 'clawbox-baseline'
    name: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')
    environment: Environment
    peer_storage: PeerStorageInput | None = None
    llc_presets: dict[Literal['c2', 'b', 'mpam'], LLCPreset] = Field(default_factory=dict)
    agent: AgentSpec = Field(default_factory=AgentSpec)
    inference: InferenceSpec
    evidence: Evidence = Field(default_factory=Evidence)
    measurement: BaselineMeasurement = Field(default_factory=BaselineMeasurement)
    mechanisms: Mechanisms = Field(default_factory=Mechanisms)
    conditions: Conditions = Field(default_factory=Conditions)
    execution: BaselineExecution = Field(default_factory=BaselineExecution)

    @model_validator(mode='after')
    def one_storage_source(self):
        if self.peer_storage is not None:
            r = self.environment.resources
            if r.snapshot_scheduling_storage is not None or r.cold_snapshot_root:
                raise ValueError('peer_storage conflicts with inline storage or cold_snapshot_root')
            if (self.mechanisms.placement.resume_policy == 'cost-aware'
                    and not self.peer_storage.restore_calibration):
                raise ValueError('cost-aware peer_storage requires restore_calibration')
        return self

    @model_validator(mode='after')
    def validate_llc_presets(self):
        placement = self.mechanisms.placement
        if self.llc_presets and (placement.tool_call_cpu_policy != 'c0'
                                 or placement.mpam_class_policy is not None):
            raise ValueError('llc_presets requires a C0 baseline without mpam_class_policy')
        for policy, preset in self.llc_presets.items():
            if (policy == 'mpam') != (preset.mpam_class_policy is not None):
                raise ValueError('only llc_presets.mpam requires mpam_class_policy')
        return self

    def select_llc(self, policy: str | None) -> BaselineConfig:
        """Resolve one comparison input before ordinary validation and freezing."""
        if policy is None:
            return self
        if not self.llc_presets or (policy != 'c0' and policy not in self.llc_presets):
            raise ValueError(f'--llc-policy {policy} unavailable, use a baseline with matching llc_presets')
        if policy == 'c0':
            return self
        preset = self.llc_presets[policy]
        raw = self.model_dump(mode='json', exclude={'llc_presets'})
        raw['name'] = preset.name
        raw['mechanisms']['placement'].update(
            tool_call_cpu_policy=policy,
            **preset.model_dump(mode='json', exclude={'name'}),
        )
        return BaselineConfig.model_validate(raw)

    @model_validator(mode='before')
    @classmethod
    def removed_settings(cls, value):
        if isinstance(value, dict):
            measurement = value.get('measurement')
            if isinstance(measurement, dict) and 'output' in measurement:
                raise ValueError('measurement.output is not an experiment setting; '
                                 'use CLI --output-root or CLAWBOX_OUTPUT_ROOT for all run commands')
            evidence = value.get('evidence')
            if isinstance(evidence, dict) and 'idle_reclaim_costs' in evidence:
                raise ValueError('evidence.idle_reclaim_costs was unused by context-first; remove it')
        return value


class WorkloadConfig(StrictFrozenModel):
    kind: Literal['clawbox-workload'] = 'clawbox-workload'
    name: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')
    tasks: WorkloadSpec
    submission: Submission = Field(default_factory=Submission)
    validation: ValidationSpec = Field(default_factory=ValidationSpec)


def read_document(path: Path) -> dict:
    try:
        value = yaml.safe_load(path.read_text(encoding='utf-8'))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f'cannot read configuration {path}: {exc}') from exc
    if not isinstance(value, dict):
        raise ValueError(f'{path}: configuration must be a YAML mapping')
    return value


def _file(value: str | None, root: Path) -> str | None:
    if not value:
        return value
    path = Path(value).expanduser()
    # Absolute Linux paths describe the target host, even when validated on Windows.
    if value.startswith('/'):
        return value
    if path.is_absolute():
        return str(path)
    return str((root / path).resolve())


def resolved_documents(baseline_path: Path, workload_path: Path) -> tuple[dict, dict]:
    """Resolve input files relative to their owning document, never the shell cwd."""
    baseline = BaselineConfig.model_validate(read_document(baseline_path)).model_dump(mode='json')
    workload = WorkloadConfig.model_validate(read_document(workload_path)).model_dump(mode='json')
    baseline_root, workload_root = baseline_path.resolve().parent, workload_path.resolve().parent
    evidence = baseline.get('evidence', {})
    for key in ('prediction_artifact', 'template_base_sharing_artifact'):
        if evidence.get(key):
            evidence[key] = _file(evidence[key], baseline_root)
    inference = baseline.get('inference', {}).get('configuration', {})
    for key in ('clawtune_config', 'clawtune_root', 'serving_sim_catalog_manifest'):
        if inference.get(key):
            inference[key] = _file(inference[key], baseline_root)
    launch = inference.get('serving_sim_launch') or {}
    for key in ('venv', 'trace_catalog', 'tokenizer_dir', 'cache_dir', 'hf_hub_cache'):
        if launch.get(key):
            launch[key] = _file(launch[key], baseline_root)
    tasks = workload.get('tasks', {})
    if tasks.get('input'):
        tasks['input'] = _file(tasks['input'], workload_root)
    for case in tasks.get('cases', []):
        for key in ('replay_trace_reference',):
            if case.get(key):
                case[key] = _file(case[key], workload_root)
        if case.get('source') == 'recorded_trace':
            case['source_reference'] = _file(case['source_reference'], workload_root)
    return baseline, workload


def load_configuration(baseline_path: Path, workload_path: Path, *,
                       llc_policy: str | None = None) -> ExperimentSpec:
    baseline, workload = resolved_documents(baseline_path, workload_path)
    return compile_configuration(BaselineConfig.model_validate(baseline).select_llc(llc_policy),
                                 WorkloadConfig.model_validate(workload))


def compile_configuration(baseline: BaselineConfig, workload: WorkloadConfig) -> ExperimentSpec:
    raw = baseline.model_dump(mode='json', exclude={'llc_presets', 'peer_storage'})
    if baseline.peer_storage is not None:
        raw['environment']['resources']['snapshot_scheduling_storage'] = (
            baseline.peer_storage.resolve(baseline.environment.resources))
    elif (storage := baseline.environment.resources.snapshot_scheduling_storage) is not None:
        # Validate editable inline inputs against the same live plan as peer_storage.
        # A frozen experiment remains self-contained until host preflight.
        plan = PeerStorageInput(host_receipt=storage.host_receipt,
                                native_control_socket=storage.native_control_socket)
        expected = plan.resolve(baseline.environment.resources)
        actual = storage.model_dump(mode='json')
        if any(actual[k] != v for k, v in expected.items()
               if k not in {'restore_costs', 'transfer_timeout_seconds'}):
            raise ValueError('inline peer storage differs from its applied receipt')
        if storage.restore_costs and storage.restore_costs.host_receipt_sha256 != hashlib.sha256(
                Path(storage.host_receipt).read_bytes()).hexdigest():
            raise ValueError('inline restore calibration must match this peer storage receipt')
    raw.pop('kind')
    name = raw.pop('name')
    raw.update(schema_version=4, experiment_id=f'{name}-{workload.name}',
               workload=workload.tasks.model_dump(mode='json'),
               comparison={'recipe': 'custom', 'arms': [{'name': name}]})
    raw['execution'].update(workload.submission.model_dump(mode='json'))
    raw['measurement']['validation'] = workload.validation.model_dump(mode='json')
    return ExperimentSpec.model_validate(raw)


def freeze_experiment(spec: ExperimentSpec) -> dict:
    """Internal, self-contained run snapshot. Not another editable input interface."""
    from .design import export_design
    # Qualification may change workload/limits on a model_copy; recompile the
    # exported design so serialized resources and arm identities stay consistent.
    if spec.design is not None:
        spec = ExperimentSpec.model_validate(export_design(spec))
    return {'kind': 'clawbox-resolved-experiment', 'schema_version': 5,
            'specification': spec.model_dump(mode='json')}


def load_frozen(path: Path) -> ExperimentSpec:
    raw = read_document(path)
    if set(raw) != {'kind', 'schema_version', 'specification'} or (
        raw.get('kind') != 'clawbox-resolved-experiment' or raw.get('schema_version') != 5
    ):
        raise ValueError('use --baseline BASELINE.yaml --workload WORKLOAD.yaml; '
                         'positional inputs must be a resolved run snapshot (schema 5)')
    return ExperimentSpec.model_validate(raw['specification'])


def dump_experiment(spec: ExperimentSpec, *, compact: bool = False) -> str:
    return yaml.safe_dump(freeze_experiment(spec), sort_keys=False, allow_unicode=True)


def experiment_overview(spec: ExperimentSpec) -> dict:
    from .design import design_overview
    return design_overview(spec)


def require_configured_node(target_node: str) -> str:
    """A stale shell override must not make readiness and execution disagree."""
    inherited = os.environ.get('CLAWBOX_WORKER_NODE', '').strip()
    if inherited and inherited != target_node:
        raise ValueError('CLAWBOX_WORKER_NODE cannot override environment.resources.target_node; '
                         'unset CLAWBOX_WORKER_NODE and edit the baseline target_node if needed')
    return target_node
