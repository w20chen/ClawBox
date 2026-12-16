"""Stable experiment placement intent over CubeSandbox-owned VM cgroups.

The root-owned registry conveys an opaque capability through Cube's persisted
environment. CubeSandbox keeps allocating and recycling its normal fast-pool
cgroups; it publishes the assigned leaf back through that capability so the
experiment can verify and control the official VM cgroup.
"""
from __future__ import annotations

import json
import math
import hashlib
import os
import re
import time
from pathlib import Path
from contextlib import ExitStack, contextmanager
from threading import RLock
from .admission_lock import AdmissionLock, ProgressLock
from .control_timing import timed_lock, operation
from .llc_c2 import C2Placement, cpu_times as c2_cpu_times
from .topology import parse_cpu_list
from .cpu_qos import CoreSchedulingGroups, CpuQosUsageSampler, apply_vcpu_qos, apply_group_idle, restore_group_idle
import uuid

REGISTRY = Path('/run/clawbox/cgroups')
TOKEN_ENV = 'CLAWBOX_CGROUP_TOKEN'
OFFICIAL_CGROUP = re.compile(r'^/cube_sandbox/sandbox/[0-9]+$')
PLACEMENT_SAMPLE_MIN_BYTES = 8 * 1024 * 1024


def tool_call_cpu_applies(execution_scope: str | None, operation: str | None, *, class_duration=False) -> bool:
    """Return whether one admitted operation is eligible for LLC placement."""
    return execution_scope == 'agent-tool' and (operation == 'exec' or class_duration)


def _format_cpu_list(cpus) -> str:
    ordered = sorted(set(cpus))
    ranges = []
    for cpu in ordered:
        if not ranges or cpu != ranges[-1][-1] + 1:
            ranges.append([cpu, cpu])
        else:
            ranges[-1][-1] = cpu
    return ','.join(str(first) if first == last else f'{first}-{last}'
                    for first, last in ranges)


def physical_cluster_groups(cpus: str, *, min_physical_cores: int,
                            include_smt: bool = False,
                            sysfs: Path = Path('/sys/devices/system/cpu')) -> tuple[str, ...]:
    """Return complete Kunpeng cluster masks for the permitted CPU pool.

    Linux reports the outer L3 sharing set in cache ``shared_cpu_list`` and
    the scheduling/LLC cluster in ``cluster_cpus_list``.  A candidate retains
    the complete cluster and is accepted only when the permitted CPU pool
    covers every physical core in it. By default the mask uses one permitted
    representative per core; ``include_smt`` retains all permitted siblings.
    """
    from .topology import parse_cpu_list
    allowed = parse_cpu_list(cpus)
    seen_clusters: set[tuple[tuple[int, ...], tuple[int, ...]]] = set()
    groups = []
    for cpu in sorted(allowed):
        topology = sysfs / f'cpu{cpu}' / 'topology'
        cache_root = sysfs / f'cpu{cpu}' / 'cache'
        cache_candidates = []
        try:
            indexes = tuple(cache_root.glob('index*'))
        except OSError:
            indexes = ()
        for index in indexes:
            try:
                cache_type = (index/'type').read_text().strip()
                level = int((index/'level').read_text().strip())
                shared = tuple(sorted(parse_cpu_list((index/'shared_cpu_list').read_text())))
            except (OSError, ValueError):
                continue
            if cache_type in {'Unified', 'Data'} and shared:
                cache_candidates.append((level, cache_type == 'Unified', shared))
        if not cache_candidates:
            raise RuntimeError(f'CPU {cpu} has no readable LLC sharing metadata')
        llc = max(cache_candidates)[2]
        try:
            cluster = tuple(sorted(parse_cpu_list((topology/'cluster_cpus_list').read_text())))
        except OSError as exc:
            raise RuntimeError(
                f'CPU {cpu} has no readable LLC cluster metadata'
            ) from exc
        key = llc, cluster
        if key in seen_clusters:
            continue
        seen_clusters.add(key)
        if not cluster or not set(cluster) <= set(llc):
            raise RuntimeError(
                f'CPU cluster {cluster} is not contained in reported LLC {llc}'
            )
        physical_cores = set()
        representatives = []
        logical_members = []
        complete = True
        for member in cluster:
            try:
                siblings = tuple(sorted(parse_cpu_list(
                    (sysfs/f'cpu{member}'/'topology'/'thread_siblings_list').read_text()
                )))
            except OSError as exc:
                raise RuntimeError(
                    f'CPU {member} has no readable SMT sibling metadata'
                ) from exc
            if not siblings or siblings in physical_cores:
                continue
            physical_cores.add(siblings)
            permitted = set(siblings) & allowed
            if not permitted:
                complete = False
                break
            representatives.append(min(permitted))
            logical_members.extend(sorted(permitted))
        if complete and len(representatives) >= min_physical_cores:
            groups.append(_format_cpu_list(logical_members if include_smt else representatives))
    if not groups:
        raise RuntimeError(
            'no complete LLC cluster with at least '
            f'{min_physical_cores} permitted physical cores exists in CPUs {cpus}'
        )
    return tuple(groups)


def _pressure_total(path: Path) -> int:
    for line in path.read_text().splitlines():
        fields = line.split()
        if fields and fields[0] == 'some':
            for field in fields[1:]:
                key, separator, value = field.partition('=')
                if separator and key == 'total':
                    return int(value)
    raise RuntimeError(f'cpu pressure lacks some total: {path}')


def _cpu_times(path: Path) -> dict[int, tuple[int, int]]:
    """Read per-CPU busy and total ticks from procfs."""
    result = {}
    for line in path.read_text().splitlines():
        fields = line.split()
        if not fields or not re.fullmatch(r'cpu\d+', fields[0]):
            continue
        values = [int(value) for value in fields[1:]]
        # guest/guest_nice are already included in user/nice.
        total = sum(values[:8])
        idle = sum(values[3:5])
        result[int(fields[0][3:])] = total-idle, total
    return result


def tool_duration_prediction(prediction: dict | None, *, source: str = 'tool') -> dict:
    """Use ToolKB, or prefer LatticeKB with unavailable-target ToolKB fallback."""
    if source not in {'tool', 'lattice'}:
        raise ValueError(f'unknown B duration source: {source}')
    prediction = prediction or {}
    models = prediction.get('models') or {}
    names = ['lattice', 'tool'] if source == 'lattice' else ['tool']
    candidates = ([(name, models.get(name)) for name in names]
                  if models else [('call_prediction', prediction.get('call_prediction'))])
    result = {'predicted_duration_seconds': None, 'prediction_quantile': .5,
              'duration_prediction_status': 'unavailable',
              'duration_prediction_model': None, 'duration_prediction_backend': None,
              'duration_prediction_samples': None, 'duration_prediction_unavailable_models': {}}
    for name, call in candidates:
        target = ((call or {}).get('targets') or {}).get('duration_ms') or {}
        if target.get('status') != 'available':
            result['duration_prediction_unavailable_models'][name] = target.get('status', 'unavailable')
            continue
        value = target.get('p50')
        if (target.get('unit') != 'ms' or target.get('metric_definition') != 'retained_workload_elapsed'
                or isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError(f'B requires a valid {name} pre-call duration_ms p50 (ms, retained_workload_elapsed)')
        result.update(predicted_duration_seconds=value / 1000.,
                      duration_prediction_status='available', duration_prediction_model=name,
                      duration_prediction_backend=target.get('backend'),
                      duration_prediction_samples=target.get('sample_count'))
        break
    return result


def session_priority(index: int, concurrency: int, repetition: int) -> str:
    # Exactly one HIGH session, balanced across paired repetitions. No arm ID,
    # policy, prediction or thread arrival order participates in this mapping.
    return 'high' if index == repetition % concurrency else 'low'


class PriorityDomain:
    leaf_release_grace_seconds = 5.0
    leaf_kill_grace_seconds = 5.0
    native_vcpu_ready_grace_seconds = 5.0

    def __init__(self, parent: Path, *, concurrency: int, repetition: int,
                 registry: Path = REGISTRY, placements: dict | None = None,
                 journal_directory: Path | None = None, legacy: bool = True,
                 topology_mode: str = 'c0',
                 mpam_class_policy: dict | None = None,
                 mpam_background_ways: int = 14,
                 mpam_protected_heads: tuple[str, ...] = (),
                 mpam_tool_masks: dict[str, int | tuple[int, ...]] | None = None,
                 mpam_occupancy_interval_seconds: float = 0.0,
                 mpam_defer_seconds: float = 0.0,
                 mpam_min_recent_calls: int = 0,
                 mpam_mask_priorities: dict[int, int] | None = None,
                 topology_pressure_ratio: float = .10,
                 topology_pressure_samples: int = 2,
                 topology_pressure_duration_seconds: float = 2.0,
                 topology_group_max_active: int = 2,
                 topology_min_duration_seconds: float = 1.0,
                 topology_duration_source: str = 'tool',
                 topology_max_utilization: float | None = None,
                 topology_poll_interval_seconds: float = .25,
                 topology_include_smt: bool = True,
                 topology_group_order: str = 'preferred',
                 topology_observe_wait: bool = False,
                 topology_locality: dict | None = None,
                 topology_spillover: dict | None = None,
                 topology_compute_pools: dict | None = None,
                 qos_classes: dict[int, str] | None = None,
                 cpu_qos_policy: str = 'off',
                 cpu_qos_group_idle: bool = False,
                 cpu_qos_capacity_cpus: str | None = None,
                 emit=None, proc_stat: Path = Path('/proc/stat'),
                 cgroup_mount: Path = Path('/sys/fs/cgroup')):
        self.parent = parent.resolve()
        self.cgroup_mount = cgroup_mount.resolve()
        self.legacy = legacy
        if cpu_qos_policy not in {'off', 'idle', 'idle_core'}:
            raise ValueError(f'unsupported CPU QoS policy: {cpu_qos_policy}')
        requested_classes = qos_classes or {}
        if any(index not in range(concurrency) or value not in {'neutral', 'ls', 'be'}
               for index, value in requested_classes.items()):
            raise ValueError('CPU QoS classes require valid session indexes and neutral, ls or be')
        if legacy and (cpu_qos_policy != 'off' or requested_classes):
            raise ValueError('CPU QoS requires the native CubeSandbox placement path')
        self.cpu_qos_policy = cpu_qos_policy
        self.cpu_qos_group_idle = cpu_qos_group_idle
        self._cpu_group_originals = {}
        if cpu_qos_group_idle and (legacy or cpu_qos_policy == 'off'):
            raise ValueError('VM group idle requires native idle or idle_core CPU QoS')
        self.qos_classes = {index: requested_classes.get(index, 'neutral')
                            for index in range(concurrency)}
        if (cpu_qos_policy == 'idle_core' or cpu_qos_group_idle) and any(
                value == 'neutral' for value in self.qos_classes.values()):
            raise ValueError('idle_core requires explicit ls or be classes for every session')
        self.core_groups = None
        self.cpu_qos_usage_sampler = (
            CpuQosUsageSampler(cpu_qos_capacity_cpus)
            if cpu_qos_capacity_cpus is not None
            and any(value != 'neutral' for value in self.qos_classes.values()) else None
        )
        self.registry = registry
        self.placements = placements or {}
        self.observations = []
        self.topology_mode = topology_mode
        self.topology_pressure_ratio = topology_pressure_ratio
        self.topology_pressure_samples = topology_pressure_samples
        self.topology_pressure_duration_seconds = topology_pressure_duration_seconds
        self.topology_group_max_active = topology_group_max_active
        self.topology_min_duration_seconds = topology_min_duration_seconds
        if topology_duration_source not in {'tool', 'lattice'}:
            raise ValueError(f'unknown B duration source: {topology_duration_source}')
        self.topology_duration_source = topology_duration_source
        self.topology_max_utilization = topology_max_utilization
        self.topology_poll_interval_seconds = topology_poll_interval_seconds
        self.topology_include_smt = topology_include_smt
        self.topology_group_order = topology_group_order
        self.topology_observe_wait = topology_observe_wait
        self.locality = None
        if topology_locality is not None:
            if topology_mode != 'b' or legacy or mpam_tool_masks or topology_spillover or not topology_include_smt:
                raise ValueError('B locality requires native B with SMT siblings, no MPAM masks and no spillover')
            from .b_locality import BLocality
            self.locality = BLocality(self, topology_locality)
        self.spillover = None
        if topology_spillover is not None:
            if topology_mode != 'b' or legacy or mpam_tool_masks:
                raise ValueError('B spillover requires native B without MPAM masks')
            from .llc_spillover import SameSocketSpillover
            self.spillover = SameSocketSpillover(
                topology_compute_pools or {}, topology_spillover,
                lambda cpus, vcpus: physical_cluster_groups(
                    cpus, min_physical_cores=vcpus, include_smt=topology_include_smt))
        self._wait_previous: dict[tuple[int, str], dict[int, tuple[float, int, int]]] = {}
        self._wait_observer_cpu_seconds = 0.0
        self.emit = emit or (lambda event: None)
        self._topology_lock = AdmissionLock()
        self._topology_progress_lock = ProgressLock(self._topology_lock)
        self._topology_sessions = {i: RLock() for i in range(concurrency)}
        self._cpu_sample_at = 0.0
        self._topology_stopping = False
        self._group_load: dict[str, int] = {}
        self._groups_by_pool: dict[tuple[str, int, bool], tuple[str, ...]] = {}
        self._preferred_groups: dict[tuple[int, str], str] = {}
        self._vcpu_threads: dict[tuple[int, str], tuple[tuple[int, str], ...]] = {}
        self._full_masks: dict[tuple[int, str], str] = {}
        self._fine_masks: dict[tuple[int, str], str] = {}
        self._expanded: set[tuple[int, str]] = set()
        self._pressure_previous: dict[tuple[int, str], tuple[float, int]] = {}
        self._pressure_streak: dict[tuple[int, str], int] = {}
        self._pressure_high_seconds: dict[tuple[int, str], float] = {}
        self._candidate_groups: set[str] = set()
        self._latest_group_utilization: dict[str, float | None] = {}
        self._proc_stat = proc_stat
        if topology_mode != 'c0':
            try:
                self._previous_cpu_times = self._read_cpu_times()
            except OSError:
                self._previous_cpu_times = {}
        else:
            self._previous_cpu_times = {}
        self.topology_events: list[dict] = []
        self._call_keys: dict[str, tuple[int, str]] = {}
        self._active_calls: dict[tuple[int, str], set[str]] = {}
        self._pending_started = {}
        self._pending_vcpus = {}
        self._capacity_bypassed = set()
        self._eligible_calls: dict[tuple[int, str], set[str]] = {}
        self._bound_started: dict[tuple[int, str], float] = {}
        self._total_bound_vm_seconds = 0.0
        self._bypass_reasons: dict[str, int] = {}
        self._poll_count = 0
        self._poll_wall_seconds = 0.0
        self._poll_cpu_seconds = 0.0
        self._initial_residency_verified: set[str] = set()
        self._total_call_assignments = 0
        self._total_expansions = 0
        self._total_capacity_bypasses = 0
        self._total_short_bypasses = 0
        self.lock_file = None
        self.prefix = 'clawbox-' + uuid.uuid4().hex
        self.high = self.parent / (self.prefix + '-high')
        self.low = self.parent / (self.prefix + '-low')
        self.paths: list[Path] = []
        self.leaves: dict[tuple[int, str], Path] = {}
        self.priorities = {i: session_priority(i, concurrency, repetition) if legacy else 'neutral'
                           for i in range(concurrency)}
        # Equal sibling defaults would accidentally give one HIGH session half
        # of the CPU shares. Normalize by offered sessions in every arm,
        # including OFF. These are shares, not reservations or measured use.
        self.cpu_weights = {'high': max(1, round(10000/concurrency)),
                            'low': max(1, 10000-round(10000/concurrency))}
        self.tokens = {(i, role): uuid.uuid4().hex for i in self.priorities for role in ('runtime','tool')}
        self.journal = journal_directory / (self.prefix+'.json') if journal_directory else None
        self.mpam = None
        if mpam_class_policy is not None:
            from .mpam import ClassDurationPartition
            from .mpam_pressure import PressureDurationPartition
            from .mpam_interference import InterferencePartition
            from .mpam_feedback import FeedbackPartition
            if topology_mode != 'mpam' or mpam_tool_masks or mpam_defer_seconds or mpam_min_recent_calls or mpam_mask_priorities:
                raise ValueError('MPAM class policy cannot mix with other placement policies')
            partition = (FeedbackPartition if mpam_class_policy.get('layout') == 'feedback_shared'
                         else InterferencePartition if mpam_class_policy.get('layout') == 'interference_shared'
                         else PressureDurationPartition if mpam_class_policy.get('layout') == 'pressure_shared'
                         else ClassDurationPartition)
            self.mpam = partition(self.prefix, mpam_class_policy, self.emit,
                                  occupancy_interval=mpam_occupancy_interval_seconds)
        elif topology_mode == 'mpam' or (topology_mode == 'b' and mpam_tool_masks):
            from .mpam import CachePartition
            self.mpam = CachePartition(self.prefix, mpam_background_ways, mpam_protected_heads,
                                       self.emit, tool_masks=mpam_tool_masks,
                                       occupancy_interval=mpam_occupancy_interval_seconds,
                                       defer_seconds=mpam_defer_seconds,
                                       min_recent_calls=mpam_min_recent_calls,
                                       mask_priorities=mpam_mask_priorities)
        if topology_mode not in {'c0', 'c2', 'b', 'mpam'}:
            raise ValueError(f'unknown topology CPU placement mode: {topology_mode}')
        if topology_group_order not in {'preferred', 'utilization'}:
            raise ValueError(f'unknown topology group order: {topology_group_order}')
        if topology_pressure_samples < 1:
            raise ValueError('topology pressure samples must be positive')
        if not math.isfinite(topology_pressure_duration_seconds) or topology_pressure_duration_seconds <= 0:
            raise ValueError('topology pressure duration must be finite and positive')
        if topology_group_max_active < 1:
            raise ValueError('topology group maximum active assignments must be positive')
        if topology_min_duration_seconds < 0:
            raise ValueError('topology minimum call duration must not be negative')
        for index, (cpus, node) in sorted(self.placements.items()):
            self.configure_topology_placement(index, cpus, node)

    @contextmanager
    def _topology_io(self):
        """Keep same-VM ordering while releasing cross-VM accounting for I/O."""
        owned = self._topology_lock._is_owned()
        state = self._topology_lock._release_save() if owned else None
        try:
            yield
        finally:
            if owned:
                self._topology_lock._acquire_restore(state)

    def _record_topology_event(self, event):
        event["placement_monotonic_s"] = time.monotonic()
        self.topology_events.append(event)
        with self._topology_io():
            self.emit(event)

    def _read_cpu_times(self):
        reader = c2_cpu_times if self.topology_mode == 'c2' else _cpu_times
        return reader(self._proc_stat)

    def _cpu_observation(self):
        with self._topology_io():
            try:
                current = self._read_cpu_times()
            except OSError:
                current = {}
            captured = time.monotonic()
        return current, self._previous_cpu_times, captured

    def _sample_group_utilization(self, groups, *, observation=None) -> dict[str, float | None]:
        from .topology import parse_cpu_list
        current, previous, captured = observation if observation is not None else self._cpu_observation()
        if captured < self._cpu_sample_at:
            return {group: self._latest_group_utilization.get(group) for group in groups}
        self._cpu_sample_at = captured
        utilization = {}
        for group in groups:
            busy_delta = total_delta = 0
            for cpu in parse_cpu_list(group):
                if cpu not in current or cpu not in previous:
                    continue
                busy_delta += current[cpu][0] - previous[cpu][0]
                total_delta += current[cpu][1] - previous[cpu][1]
            utilization[group] = (max(0., min(1., busy_delta/total_delta))
                                  if total_delta > 0 else None)
        self._previous_cpu_times = current
        self._latest_group_utilization.update(utilization)
        return utilization

    def _admission_group_utilization(self, groups):
        # Admission consumes one shared sample, never a procfs scan per call.
        age = time.monotonic() - self._cpu_sample_at
        if age < 0 or age > 2 * self.topology_poll_interval_seconds:
            return {group: None for group in groups}
        return {group: self._latest_group_utilization.get(group) for group in groups}

    def configure_topology_placement(self, index: int, cpus: str | None, node: int | None):
        """Record the existing NUMA placement without changing C0 CPU behavior."""
        with self._topology_lock:
            self._topology_sessions.setdefault(index, RLock())
            existing = self.placements.get(index)
            if existing is not None and existing != (cpus, node):
                raise RuntimeError(f'CPU placement changed for session {index}: {existing} -> {(cpus, node)}')
            self.placements[index] = cpus, node
            if self.topology_mode != 'c0' and cpus is None:
                raise RuntimeError('LLC Tool-call placement requires an explicit compute CPU pool')
            if self.spillover and (node not in self.spillover.pools
                    or parse_cpu_list(cpus) != parse_cpu_list(self.spillover.pools[node])):
                raise ValueError('B spillover home CPUs must match a configured compute pool')

    def handoff_swapped_placement(self, index: int, cpus: str, node: int, *,
                                  tool, runtime) -> None:
        """Change only a completely paused pair; native restore verifies new leaves."""
        with self._topology_sessions[index], self._topology_lock:
            if self.legacy:
                raise RuntimeError('cross-node handoff requires native Cube cgroups')
            for vm in (tool, runtime):
                state = getattr(vm, '_state', None)
                if getattr(state, 'value', state) != 'swapped':
                    raise RuntimeError('CPU handoff requires both roles SWAPPED')
            keys = ((index, 'runtime'), (index, 'tool'))
            if any(self._active_calls.get(key) for key in keys):
                raise RuntimeError('CPU handoff has active or pending Tool assignments')
            previous = self.placements.get(index)
            self.placements[index] = cpus, node
            for key in keys:
                if self.locality:
                    self.locality.forget(key)
                self._vcpu_threads.pop(key, None)
                self._full_masks.pop(key, None)
                self._fine_masks.pop(key, None)
                self._preferred_groups.pop(key, None)
                self._pressure_previous.pop(key, None)
                self._pressure_streak.pop(key, None)
                self._pressure_high_seconds.pop(key, None)
                self._expanded.discard(key)
            self._record_topology_event({
                'event': 'session_cpu_handoff', 'session_index': index,
                'previous': previous, 'cpus': cpus, 'numa_node': node,
            })

    def acquire_tool_call(self, index: int, execution_id: str, *, vcpus: int,
                          prediction: dict | None = None, command: str | None = None,
                          repository: str | None = None) -> dict | None:
        """Decide from the pre-call p50 and current load before releasing exec."""
        if self.topology_mode == 'c0':
            return None
        if self.topology_mode == 'mpam':
            from .mpam import ClassDurationPartition
            from .mpam_interference import InterferencePartition
            if isinstance(self.mpam, ClassDurationPartition):
                duration = tool_duration_prediction(prediction, source=self.mpam.policy.duration_source)
                if isinstance(self.mpam, InterferencePartition):
                    return self.mpam.acquire(index, execution_id, command, duration=duration, repository=repository)
                return self.mpam.acquire(index, execution_id, command, duration=duration)
            return self.mpam.acquire(index, execution_id, command)
        if self.topology_mode == 'c2':
            with timed_lock(self._topology_sessions[index], 'cpu.session'):
                return C2Placement._acquire_tool_call(self, index, execution_id, vcpus=vcpus)
        duration = tool_duration_prediction(prediction, source=self.topology_duration_source)
        with timed_lock(self._topology_sessions[index], 'cpu.session'):
            event = self._acquire_tool_call(index, execution_id, vcpus=vcpus, duration=duration)
            if self.mpam is not None:
                try:
                    self.mpam.acquire(index, execution_id, command)
                except BaseException:
                    self._release_tool_call(execution_id)
                    raise
            return event

    def _acquire_tool_call(self, index, execution_id, *, vcpus, duration):
        key = index, 'tool'
        with timed_lock(self._topology_lock, 'cpu.registry'):
            if self._topology_stopping:
                raise RuntimeError('Tool-call CPU placement is stopping for VM teardown')
            if execution_id in self._call_keys:
                raise RuntimeError(f'duplicate Tool-call CPU assignment: {execution_id}')
            if self.placements.get(index, (None, None))[0] is None:
                raise RuntimeError(f'LLC placement has no selected-NUMA CPU mask for session {index}')
            seconds = duration['predicted_duration_seconds']
            eligible = seconds is not None and seconds > self.topology_min_duration_seconds
            if self.locality:
                self.locality.expire(key)
            self._active_calls.setdefault(key, set()).add(execution_id)
            self._eligible_calls.setdefault(key, set())
            self._call_keys[execution_id] = key
            if eligible:
                self._eligible_calls[key].add(execution_id)
            metadata = {**duration, 'minimum_duration_seconds': self.topology_min_duration_seconds,
                        'trigger': 'predicted_p50_before_exec'}
            try:
                if self.locality and key in self._fine_masks:
                    if eligible:
                        self.locality.deadlines.pop(key, None)
                    event = {'event': 'tool_call_cpu_placement', 'action': 'share_locality',
                             'strategy': 'b-locality-v1', 'mode': 'b', 'session_index': index,
                             'execution_id': execution_id, 'selected_cpus': self._fine_masks[key],
                             'eligible': eligible, 'lease_deadline': self.locality.deadlines.get(key),
                             'release_required': True, **metadata}
                    self._record_topology_event(event)
                elif not eligible:
                    reason = 'prediction_unavailable' if seconds is None else 'predicted_short'
                    if seconds is not None:
                        self._total_short_bypasses += 1
                    event = self._bypass_call(index, execution_id, reason, **metadata)
                elif key in self._expanded:
                    event = self._bypass_call(index, execution_id, 'already_expanded', **metadata)
                elif self.locality and self.locality.cooling(key):
                    event = self._bypass_call(index, execution_id, 'locality_cooldown', **metadata)
                elif key in self._fine_masks:
                    event = {'event': 'tool_call_cpu_placement', 'action': 'share',
                             'session_index': index, 'execution_id': execution_id,
                             'selected_cpus': self._fine_masks[key],
                             'active_calls': len(self._active_calls[key]), 'release_required': True,
                             'mode': self.topology_mode, **metadata}
                    self._record_topology_event(event)
                else:
                    event = self._assign_tool_call(index, execution_id, vcpus=vcpus,
                                                   decision_metadata=metadata)
                return event
            except BaseException:
                self._active_calls[key].discard(execution_id)
                self._eligible_calls[key].discard(execution_id)
                self._call_keys.pop(execution_id, None)
                if not self._active_calls[key]:
                    self._active_calls.pop(key)
                    self._eligible_calls.pop(key)
                raise

    def _bypass_call(self, index, execution_id, reason, **details):
        self._bypass_reasons[reason] = self._bypass_reasons.get(reason, 0) + 1
        event = {'event': 'tool_call_cpu_placement', 'action': 'bypass_full_numa',
                 'session_index': index, 'execution_id': execution_id, 'reason': reason,
                 'full_cpus': self.placements[index][0],
                 # A short call may share a VM with an already bound long call.
                 'selected_cpus': self._fine_masks.get((index, 'tool')),
                 'inherits_vm_binding': (index, 'tool') in self._fine_masks,
                 'release_required': True, 'mode': self.topology_mode, **details}
        self._record_topology_event(event)
        return event

    def _assign_tool_call(self, index: int, execution_id: str, *, vcpus: int,
                          decision_metadata=None, cpu_observation=None) -> dict:
        """Apply the selected policy's admission and group ordering."""
        if self.topology_mode == 'c2':
            return C2Placement._assign_tool_call(
                self, index, execution_id, vcpus=vcpus, cpu_observation=cpu_observation)
        key = index, 'tool'
        cpus, node = self.placements.get(index, (None, None))
        if cpus is None:
            raise RuntimeError(f'LLC placement has no selected-NUMA CPU mask for session {index}')
        pool_key = cpus, vcpus, self.topology_include_smt
        groups = self._groups_by_pool.get(pool_key)
        if groups is None:
            if self.topology_include_smt:
                groups = physical_cluster_groups(
                    cpus, min_physical_cores=vcpus, include_smt=True,
                )
            else:
                groups = physical_cluster_groups(cpus, min_physical_cores=vcpus)
            self._groups_by_pool[pool_key] = groups
        if len(groups) < 2:
            raise RuntimeError(
                f'LLC placement requires at least two LLC/cluster physical-core groups in CPUs {cpus}'
            )
        self._candidate_groups.update(groups)
        peer_groups = self.spillover.groups(node, vcpus) if self.spillover else {}
        sample_groups = set(groups)
        if self.spillover:
            sample_groups.update(peer_groups)
            sample_groups.update(self.spillover.pools.values())
            self._candidate_groups.update(sample_groups)
        measured_load = self._admission_group_utilization(sample_groups)
        capacity = tuple(group for group in groups
                         if self._group_load.get(group, 0) < self.topology_group_max_active)
        available = tuple(group for group in capacity
                          if measured_load.get(group) is not None
                          and (self.topology_max_utilization is None
                               or measured_load[group] < self.topology_max_utilization))
        spillover_selected = False
        if not available and self.spillover:
            available = self.spillover.available(node, peer_groups, measured_load,
                self._group_load, self.topology_group_max_active)
            spillover_selected = bool(available)
        if not available:
            reason = ('group_capacity' if not capacity else
                      'load_unavailable' if any(measured_load.get(g) is None for g in capacity)
                      else 'cpu_busy')
            if reason == 'group_capacity':
                self._total_capacity_bypasses += 1
            return self._bypass_call(index, execution_id, reason,
                group_max_active=self.topology_group_max_active,
                max_utilization=self.topology_max_utilization,
                group_active_assignments={g: self._group_load.get(g, 0) for g in groups},
                candidate_group_cpu_utilization=measured_load, **(decision_metadata or {}))
        preferred = self._preferred_groups.get(key)
        decision_counts = {g: self._group_load.get(g, 0) for g in (*groups, *peer_groups)}
        def rank(item):
            preference, utilization = item != preferred, measured_load[item]
            secondary = ((utilization, preference) if self.topology_group_order == 'utilization'
                         else (preference, utilization))
            return self._group_load.get(item, 0), *secondary, item
        locality_info = {}
        if self.locality:
            group, locality_info = self.locality.choose(key, groups, available)
            if group is None:
                return self._bypass_call(index, execution_id, locality_info['reason'],
                    locality_observation=locality_info, **(decision_metadata or {}))
        else:
            group = min(available, key=rank)
        # Reserve group capacity atomically before releasing the registry for
        # affinity I/O. Other VMs can choose groups without overcommitting it.
        self._group_load[group] = self._group_load.get(group, 0) + 1
        # Do not publish assignment ownership until every extant vCPU
        # thread has accepted and verified the narrow mask.  A failed
        # multi-thread update may already have changed earlier threads, so
        # restore the C0 mask before propagating the policy failure.
        try:
            applied = self._apply_thread_affinity(index, 'tool', group)
        except BaseException:
            try:
                self._apply_thread_affinity(index, 'tool', cpus, strict=False)
            except BaseException:
                pass
            self._group_load[group] -= 1
            raise
        self._preferred_groups[key] = group
        self._full_masks[key] = cpus
        self._fine_masks[key] = group
        self._bound_started[key] = time.monotonic()
        self._expanded.discard(key)
        self._pressure_streak.pop(key, None)
        self._pressure_high_seconds.pop(key, None)
        try:
            with self._topology_io():
                initial_pressure = _pressure_total(self.leaves[key]/'cpu.pressure')
                initial_captured = time.monotonic()
            self._pressure_previous[key] = initial_captured, initial_pressure
        except (OSError, RuntimeError, ValueError):
            self._pressure_previous.pop(key, None)
        self._observe_vcpu_wait(key, fine=group, phase='bind', threads=applied)
        self._total_call_assignments += 1
        event = {
            'event': 'tool_call_cpu_placement', 'action': 'assign',
            'execution_id': execution_id, 'session_index': index,
            'compute_numa': node, 'selected_cpus': group, 'full_cpus': cpus,
            **({'spillover': spillover_selected,
                'execution_numa': peer_groups[group] if spillover_selected else node,
                'memory_numa': node,
                'spillover_thresholds': self.spillover.settings}
               if self.spillover else {}),
            'topology_level': ('complete_llc_cluster_logical_cpus'
                               if self.topology_include_smt
                               else 'complete_llc_cluster_physical_cores'),
            'candidate_group_cpu_utilization': measured_load,
            'group_active_assignments': self._group_load[group],
            'group_max_active': self.topology_group_max_active,
            'preferred_group_reused': group == preferred,
            **({'strategy': 'b-locality-v1', 'locality_observation': locality_info}
               if self.locality else {}),
            'group_order': self.topology_group_order,
            'preferred_group': preferred,
            'candidate_group_active_assignments': decision_counts,
            'group_count_snapshot': 'before_affinity',
            'threads': applied, 'mode': self.topology_mode, 'release_required': True,
            **(decision_metadata or {}),
        }
        self._record_topology_event(event)
        return event

    def active_tool_call_ids(self) -> tuple[str, ...]:
        if self.topology_mode == 'mpam':
            return self.mpam.active_ids()
        with self._topology_lock:
            return tuple(sorted(self._call_keys))

    def begin_teardown(self, *, cancel_calls: bool = False) -> None:
        """Quiesce LLC placement before destroying VMs, retaining explicit cancellation evidence."""
        if self.topology_mode == 'mpam':
            self.mpam.stop(cancel_calls)
            return
        with self._topology_lock:
            self._topology_stopping = True
            session_locks = tuple(self._topology_sessions.values())
        # Existing same-VM operations may be outside the registry doing I/O.
        # Drain them before clearing ownership and before the caller destroys VMs.
        with ExitStack() as guards:
            for lock in session_locks:
                guards.enter_context(lock)
            self._finish_topology_teardown(cancel_calls)
            if self.mpam is not None:
                self.mpam.stop(cancel_calls)

    def _finish_topology_teardown(self, cancel_calls):
        if self.topology_mode == 'c2':
            return C2Placement._finish_topology_teardown(self, cancel_calls)
        with self._topology_lock:
            if self.locality:
                self.locality.stop()
            if cancel_calls and self._call_keys:
                event = {
                    'event': 'tool_call_cpu_placement', 'action': 'cancel_for_teardown',
                    'execution_ids': sorted(self._call_keys), 'mode': self.topology_mode,
                }
                self.topology_events.append(event); self.emit(event)
                self._call_keys.clear()
                self._active_calls.clear()
                self._eligible_calls.clear()
                for key in tuple(self._fine_masks):
                    self._release_binding_slot(key)
                self._full_masks.clear()
                self._fine_masks.clear()
                self._group_load.clear()
                self._expanded.clear()
                self._pressure_previous.clear()
                self._pressure_streak.clear()
                self._pressure_high_seconds.clear()

    def release_tool_call(self, execution_id: str) -> dict | None:
        if self.topology_mode == 'mpam':
            return self.mpam.release(execution_id)
        if self.topology_mode == 'c0':
            return None
        # Lookup only selects a stable session lock. Ownership is rechecked
        # under that lock and the registry before changing any assignment.
        key = self._call_keys.get(execution_id)
        if key is None:
            if self._topology_stopping:
                return None
            raise RuntimeError(f'no Tool-call CPU assignment for completion: {execution_id}')
        with timed_lock(self._topology_sessions[key[0]], 'cpu.session'):
            if self.mpam is not None:
                self.mpam.release(execution_id, if_assigned=True)
            return self._release_tool_call(execution_id)

    def _release_binding_slot(self, key):
        fine = self._fine_masks.pop(key)
        self._observe_vcpu_wait(key, fine=fine, phase='release')
        self._wait_previous.pop(key, None)
        self._group_load[fine] -= 1
        elapsed = max(0., time.monotonic() - self._bound_started.pop(key))
        self._total_bound_vm_seconds += elapsed
        self._pressure_previous.pop(key, None)
        self._pressure_streak.pop(key, None)
        self._pressure_high_seconds.pop(key, None)
        return fine, elapsed

    def _release_tool_call(self, execution_id):
        if self.topology_mode == 'c2':
            return C2Placement._release_tool_call(self, execution_id)
        with timed_lock(self._topology_progress_lock, 'cpu.placement'):
            key = self._call_keys.get(execution_id)
            if key is None:
                if self._topology_stopping:
                    return None
                raise RuntimeError(f'no Tool-call CPU assignment for completion: {execution_id}')
            if self.locality:
                return self.locality.release(execution_id)
            active = self._active_calls[key]
            eligible = self._eligible_calls[key]
            restore = key in self._fine_masks and not (eligible - {execution_id})
            details = {}
            if restore:
                # Keep ownership intact if a strict restoration fails.
                applied = self._apply_thread_affinity(key[0], 'tool', self._full_masks[key])
                fine, elapsed = self._release_binding_slot(key)
                details = {'from_cpus': fine, 'to_cpus': self._full_masks.pop(key),
                           'threads': applied, 'bound_seconds': elapsed}
            active.remove(execution_id)
            eligible.discard(execution_id)
            self._call_keys.pop(execution_id)
            event = {'event': 'tool_call_cpu_placement',
                     'action': 'restore_c0' if restore else 'unshare' if active else 'complete_full_numa',
                     'execution_id': execution_id, 'session_index': key[0],
                     'selected_cpus': self._fine_masks.get(key),
                     'active_calls': len(active), 'eligible_calls': len(eligible),
                     'mode': self.topology_mode, **details}
            if not active:
                self._active_calls.pop(key)
                self._eligible_calls.pop(key)
                self._expanded.discard(key)
                self._full_masks.pop(key, None)
            self._record_topology_event(event)
            return event

    @operation('cpu.affinity')
    def _apply_thread_affinity(self, index: int, role: str, cpus: str, *, strict: bool = True) -> list[dict]:
        with self._topology_io():
            return self._apply_thread_affinity_io(index, role, cpus, strict=strict)

    def _apply_thread_affinity_io(self, index, role, cpus, *, strict):
        from .topology import parse_cpu_list
        leaf = self.leaves[index, role]
        requested = parse_cpu_list(cpus)
        key = index, role
        cached = self._vcpu_threads.get(key)
        if cached is None:
            discovered = []
            for tid_text in (leaf/'cgroup.threads').read_text().split():
                tid = int(tid_text)
                try:
                    name = next(line.split(':', 1)[1].strip()
                                for line in Path(f'/proc/{tid}/status').read_text().splitlines()
                                if line.startswith('Name:'))
                except (FileNotFoundError, ProcessLookupError, StopIteration):
                    continue
                if name.startswith('vcpu'):
                    discovered.append((tid, name))
            cached = tuple(discovered)
            if cached:
                self._vcpu_threads[key] = cached
        applied = []
        stale = False
        for tid, name in cached:
            try:
                os.sched_setaffinity(tid, requested)
                effective = set(os.sched_getaffinity(tid))
            except ProcessLookupError:
                stale = True
                continue
            if effective != requested:
                raise RuntimeError(
                    f'vCPU affinity mismatch for {tid}: requested {cpus}, got {_format_cpu_list(effective)}'
                )
            applied.append({'tid': tid, 'name': name, 'cpus_allowed': _format_cpu_list(effective)})
        if stale:
            self._vcpu_threads.pop(key, None)
        if not applied and strict:
            raise RuntimeError(f'no vCPU threads available for topology placement: {leaf}')
        return applied

    def sample_topology_placement(self) -> list[dict]:
        if self.topology_mode == 'mpam':
            from .mpam_interference import InterferencePartition
            if isinstance(self.mpam, InterferencePartition):
                return self.mpam.sample()
            from .mpam_pressure import PressureDurationPartition
            if isinstance(self.mpam, PressureDurationPartition):
                loads = self._sample_group_utilization(self.mpam.cpu_pools())
                return self.mpam.sample(load_by_pool=loads)
            return self.mpam.sample()
        if self.topology_mode == 'c2':
            return C2Placement.sample_topology_placement(self)
        started, cpu_started = time.monotonic(), time.thread_time()
        try:
            changes = self._sample_topology_placement()
            if self.mpam is not None:
                changes.extend(self.mpam.sample())
            return changes
        finally:
            self._poll_count += 1
            self._poll_wall_seconds += time.monotonic() - started
            self._poll_cpu_seconds += time.thread_time() - cpu_started

    def _observe_vcpu_wait(self, key, *, fine, phase, threads=None, psi_ratio=None):
        """Diagnostic only: completed scheduler accounting intervals, not live queue age.

        A missing/reset counter has no delta. Baselines are scoped to one binding;
        snapshots exclude the later full-NUMA execution of an expanded VM.
        """
        if not self.topology_observe_wait:
            return
        cpu_started = time.thread_time()
        previous = self._wait_previous.get(key, {})
        tids = ([t['tid'] for t in threads] if threads is not None else
                list(previous) or [tid for tid, _ in self._vcpu_threads.get(key, ())])
        current, rows = {}, []
        with self._topology_io():
            for tid in tids:
                try:
                    values = Path(f'/proc/{tid}/schedstat').read_text().split()
                    run_ns, wait_ns = int(values[0]), int(values[1])
                    if run_ns < 0 or wait_ns < 0:
                        raise ValueError('negative schedstat counter')
                    captured = time.monotonic()
                except (OSError, ValueError, IndexError) as exc:
                    rows.append({'tid': tid, 'status': 'unavailable', 'error': type(exc).__name__})
                    continue
                current[tid] = captured, run_ns, wait_ns
                row = {'tid': tid, 'status': 'baseline', 'captured_monotonic_s': captured,
                       'run_ns': run_ns, 'wait_ns': wait_ns}
                before = previous.get(tid)
                if before is not None:
                    elapsed = captured - before[0]
                    drun, dwait = run_ns - before[1], wait_ns - before[2]
                    if elapsed > 0 and drun >= 0 and dwait >= 0:
                        row.update(status='measured', elapsed_seconds=elapsed,
                                   run_delta_ns=drun, wait_delta_ns=dwait,
                                   wait_demand_ratio=dwait/(drun+dwait) if drun+dwait else None)
                    else:
                        row['status'] = 'reset'
                rows.append(row)
        self._wait_previous[key] = current
        self._record_topology_event({
            'event': 'tool_call_cpu_wait', 'session_index': key[0], 'phase': phase,
            'selected_cpus': fine, 'bound_seconds': max(0., time.monotonic()-self._bound_started[key])
                if key in self._bound_started else None,
            'psi_ratio': psi_ratio, 'pressure_high_seconds': self._pressure_high_seconds.get(key, 0.),
            'threads': rows, 'diagnostic_only': True,
        })
        self._wait_observer_cpu_seconds += time.thread_time() - cpu_started

    def _sample_topology_placement(self) -> list[dict]:
        if self.topology_mode == 'c0':
            return []
        changes = []
        with self._topology_lock:
            if self._topology_stopping:
                return []
            cpu_observation = self._cpu_observation()
            measured_load = self._sample_group_utilization(
                sorted(self._candidate_groups), observation=cpu_observation,
            )
            if measured_load:
                self._record_topology_event({
                    'event': 'topology_cpu_group_load',
                    'mode': self.topology_mode,
                    'candidate_group_cpu_utilization': measured_load,
                })
            assigned = tuple((key, fine, self._active_calls.get(key))
                             for key, fine in self._fine_masks.items())
        for key, fine, active in assigned:
            with timed_lock(self._topology_sessions[key[0]], 'cpu.session'), \
                    timed_lock(self._topology_lock, 'cpu.poll_vm'):
                if self._topology_stopping:
                    return changes
                if (self._active_calls.get(key) is not active
                        or self._fine_masks.get(key) != fine):
                    continue
                if key in self._expanded:
                    continue
                index, role = key
                leaf = self.leaves.get(key)
                try:
                    with self._topology_io():
                        populated = leaf is not None and bool((leaf/'cgroup.procs').read_text().strip())
                except FileNotFoundError:
                    if self.locality:
                        self.locality.forget(key)
                    continue
                if not populated:
                    if self.locality:
                        self.locality.forget(key)
                    continue
                if self.locality:
                    expired = self.locality.expire(key)
                    if expired is not None:
                        changes.append(expired)
                        continue
                try:
                    with self._topology_io():
                        total = _pressure_total(leaf/'cpu.pressure')
                        captured = time.monotonic()
                except (OSError, RuntimeError, ValueError) as exc:
                    applied = self._apply_thread_affinity(
                        index, role, self._full_masks[key], strict=False,
                    )
                    if not applied:
                        continue
                    self._expanded.add(key)
                    _, elapsed = self._release_binding_slot(key)
                    if self.locality:
                        self.locality.expanded(key)
                    event = {'bound_seconds': elapsed, 'slot_released': True,
                        'event': 'tool_call_cpu_placement', 'action': 'expand',
                        'session_index': index, 'role': role, 'mode': self.topology_mode,
                        'from_cpus': fine, 'to_cpus': self._full_masks[key],
                        'reason': 'pressure_unavailable', 'detail': str(exc),
                        'selected_group_cpu_utilization': measured_load.get(fine),
                        'threads': applied,
                    }
                    self._record_topology_event(event); changes.append(event)
                    self._total_expansions += 1
                    continue
                previous = self._pressure_previous.get(key)
                self._pressure_previous[key] = captured, total
                if previous is None or captured <= previous[0] or total < previous[1]:
                    self._pressure_streak.pop(key, None)
                    self._pressure_high_seconds.pop(key, None)
                    self._observe_vcpu_wait(key, fine=fine, phase='sample')
                    continue
                elapsed = captured - previous[0]
                ratio = (total-previous[1]) / (elapsed*1_000_000)
                streak = self._pressure_streak.get(key, 0) + 1 if ratio >= self.topology_pressure_ratio else 0
                self._pressure_streak[key] = streak
                high_seconds = (self._pressure_high_seconds.get(key, 0.) + elapsed
                                if ratio >= self.topology_pressure_ratio else 0.)
                self._pressure_high_seconds[key] = high_seconds
                self._observe_vcpu_wait(key, fine=fine, phase='sample', psi_ratio=ratio)
                if (streak < self.topology_pressure_samples
                        or high_seconds < self.topology_pressure_duration_seconds):
                    continue
                applied = self._apply_thread_affinity(
                    index, role, self._full_masks[key], strict=False,
                )
                if not applied:
                    continue
                self._expanded.add(key)
                _, elapsed = self._release_binding_slot(key)
                if self.locality:
                    self.locality.expanded(key)
                event = {'bound_seconds': elapsed, 'slot_released': True,
                    'event': 'tool_call_cpu_placement', 'action': 'expand',
                    'session_index': index, 'role': role, 'mode': self.topology_mode,
                    'from_cpus': fine, 'to_cpus': self._full_masks[key],
                    'reason': 'cpu_pressure', 'pressure_ratio': ratio,
                    'pressure_high_seconds': high_seconds,
                    'pressure_duration_seconds': self.topology_pressure_duration_seconds,
                    'threshold': self.topology_pressure_ratio, 'threads': applied,
                    'selected_group_cpu_utilization': measured_load.get(fine),
                }
                self._record_topology_event(event); changes.append(event)
                self._total_expansions += 1
        return changes

    def topology_summary(self) -> dict:
        if self.topology_mode == 'mpam':
            return self.mpam.summary()
        if self.topology_mode == 'c2':
            return C2Placement.topology_summary(self)
        return {
            'mode': self.topology_mode,
            'scope': 'agent_tool_exec',
            **({'strategy': 'b-locality-v1', 'locality': self.locality.settings.model_dump()}
               if self.locality else {}),
            **({'mpam': self.mpam.summary()} if self.mpam is not None else {}),
            'pressure_ratio': self.topology_pressure_ratio,
            'pressure_samples': self.topology_pressure_samples,
            'pressure_duration_seconds': self.topology_pressure_duration_seconds,
            'group_max_active': self.topology_group_max_active,
            'minimum_duration_seconds': self.topology_min_duration_seconds,
            'trigger': 'predicted_p50_before_exec' if self.topology_mode == 'b' else 'disabled',
            'duration_prediction_source': self.topology_duration_source if self.topology_mode == 'b' else None,
            'duration_prediction_policy': (['lattice', 'tool'] if self.topology_duration_source == 'lattice'
                                           else ['tool']) if self.topology_mode == 'b' else None,
            'slot_accounting': 'currently_bound',
            'cpu_accounting': 'guest_excluded_from_total',
            'max_utilization': self.topology_max_utilization,
            'poll_interval_seconds': self.topology_poll_interval_seconds,
            'bound_vm_seconds': self._total_bound_vm_seconds,
            'bypass_reasons': dict(self._bypass_reasons),
            'poll_count': self._poll_count,
            'poll_wall_seconds': self._poll_wall_seconds,
            'poll_thread_cpu_seconds': self._poll_cpu_seconds,
            'include_smt': self.topology_include_smt,
            'group_order': self.topology_group_order,
            'observe_wait': self.topology_observe_wait,
            'spillover': self.spillover.settings if self.spillover else None,
            'wait_observer_thread_cpu_seconds': self._wait_observer_cpu_seconds,
            'assignments': self._total_call_assignments,
            'capacity_bypasses': self._total_capacity_bypasses,
            'short_call_bypasses': self._total_short_bypasses,
            'active_assignments': len(self._fine_masks),
            'total_expansions': self._total_expansions,
            'active_expanded': len(self._expanded),
            'latest_candidate_group_cpu_utilization': dict(self._latest_group_utilization),
            'events': list(self.topology_events),
        }

    def _journal(self, *, update=False):
        if self.journal is None:
            return
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        with self.journal.open('w' if update else 'x', encoding='utf-8') as stream:
            os.chmod(self.journal, 0o600)
            json.dump({'parent':str(self.parent),'prefix':self.prefix,
                       'priorities':self.priorities,'tokens':list(self.tokens.values()),
                       'native': not self.legacy,
                       'cpu_group_originals': self._cpu_group_originals},stream)
            stream.flush()
            os.fsync(stream.fileno())

    @staticmethod
    def _enable(path: Path):
        controllers = (path / 'cgroup.controllers').read_text().split()
        required = {'memory', 'cpu', 'cpuset'}
        if not required.issubset(controllers):
            raise RuntimeError(f'missing cgroup controllers at {path}: {required-set(controllers)}')
        (path / 'cgroup.subtree_control').write_text('+memory +cpu +cpuset')

    def _create(self, path: Path, *, branch: bool, high: bool = False):
        path.mkdir()
        self.paths.append(path)
        # Explicit descendant protection also works without memory_recursiveprot.
        # The HIGH ancestor's changing memory.low remains the effective budget.
        if high:
            (path / 'memory.low').write_text('max')
        if branch:
            self._enable(path)

    def start(self):
        if os.geteuid() != 0:
            raise RuntimeError('priority domain registration requires a root experiment worker')
        if not self.parent.is_relative_to(self.cgroup_mount/'cube_sandbox'/'sandbox'):
            raise ValueError('priority domain must be inside the Cube VM memory subtree')
        self.registry.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.registry.mkdir(exist_ok=True, mode=0o700)
        for directory in (self.registry.parent, self.registry):
            st = directory.lstat()
            if directory.is_symlink() or st.st_uid != 0 or st.st_mode & 0o077:
                raise RuntimeError('unsafe Cube cgroup registry ownership or permissions')
        self._enable(self.parent)
        try:
            import fcntl
            name = hashlib.sha256(str(self.parent).encode()).hexdigest() + '.lock'
            self.lock_file = (self.registry / name).open('a')
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._journal()
            if self.mpam is not None:
                self.mpam.start()
            if not self.legacy:
                self.cpu_weights = {'default': 100}
                if self.cpu_qos_policy == 'idle_core':
                    self.core_groups = CoreSchedulingGroups()
                    self.core_groups.start()
                return
            events = dict(
                line.split()
                for line in (self.parent/'cgroup.events').read_text().splitlines()
            )
            if events.get('populated') != '0':
                raise RuntimeError('physical VM domain is not empty before the arm')
            self._create(self.high, branch=True)
            self._create(self.low, branch=True)
            (self.high/'cpu.weight').write_text(str(self.cpu_weights['high']))
            (self.low/'cpu.weight').write_text(str(self.cpu_weights['low']))
            for index, priority in self.priorities.items():
                session = (self.high if priority == 'high' else self.low) / f'session-{index:04d}'
                self._create(session, branch=True, high=priority == 'high')
                for role in ('runtime', 'tool'):
                    leaf = session / role
                    self._create(leaf, branch=False, high=priority == 'high')
                    token = self.tokens[index, role]
                    self.leaves[index, role] = leaf
                    self.prepare(index, role)
                    with (self.registry / token).open('x', encoding='utf-8') as stream:
                        os.chmod(stream.name, 0o600)
                        json.dump({'path': '/' + leaf.relative_to('/sys/fs/cgroup').as_posix()}, stream)
        except BaseException:
            self.close()
            raise

    def token(self, index: int, role: str) -> str:
        return self.tokens[index, role]

    def register_replica_slot(self, index: int, cpu: int, numa_node: int) -> None:
        """Register an extra native VM slot inside the worker's existing domain."""
        with self._topology_lock:
            if self.legacy or index in self.priorities:
                raise ValueError('replica slots require a new index in the native domain')
            if self.cpu_qos_policy == 'idle_core':
                raise ValueError('idle_core does not support unlabelled placement replica slots')
            self.priorities[index] = 'neutral'
            self.qos_classes[index] = 'neutral'
            for role in ('runtime', 'tool'):
                self.tokens[index, role] = uuid.uuid4().hex
            self.configure_topology_placement(index, str(cpu), numa_node)
            self._journal(update=True)

    def prepare(self, index: int, role: str):
        if not self.legacy:
            if self.locality:
                with self._topology_sessions[index], self._topology_lock:
                    self.locality.forget((index, role))
            self._vcpu_threads.pop((index, role), None)
            self.leaves.pop((index, role), None)
            _cpus, node = self.placements.get(index, (None, None))
            if node is None:
                raise RuntimeError(
                    f'CubeSandbox native placement has no NUMA node for session {index}'
                )
            token = self.tokens[index, role]
            target = self.registry / token
            temporary = self.registry / f'.{token}.{os.getpid()}'
            temporary.unlink(missing_ok=True)
            try:
                with temporary.open('x', encoding='utf-8') as stream:
                    os.chmod(stream.name, 0o600)
                    json.dump({'numa_node': node}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
            return
        leaf = self.leaves[index, role]
        self._vcpu_threads.pop((index, role), None)
        # Cube's pause/destroy response can precede the final VMM thread leaving
        # its preallocated leaf. Restore may immediately reuse that same leaf.
        deadline = time.monotonic() + self.leaf_release_grace_seconds
        while (leaf/'cgroup.procs').read_text().strip() and time.monotonic() < deadline:
            time.sleep(.05)
        # A failed Cube resume can leave its old shim alive indefinitely even
        # though the API operation has ended.  prepare() runs before Cube is
        # asked to create the replacement VM, so every remaining process is a
        # stale owner of this exact preallocated leaf.  Use the kernel's narrow
        # cgroup kill operation rather than scanning or killing unrelated PIDs.
        if (leaf/'cgroup.procs').read_text().strip():
            kill = leaf/'cgroup.kill'
            if kill.exists():
                kill.write_text('1')
                deadline = time.monotonic() + self.leaf_kill_grace_seconds
                while ((leaf/'cgroup.procs').read_text().strip()
                       and time.monotonic() < deadline):
                    time.sleep(.05)
        if (leaf/'cgroup.procs').read_text().strip():
            raise RuntimeError(f'priority VM leaf is already populated: {leaf}')
        cpus, node = self.placements.get(index, (None, None))
        # Even an unchanged cpuset write flushes the kernel's migration work
        # queue. Preallocated LOCAL leaves need no rewrite on ordinary create;
        # a borrowed/restored leaf must still be reset when its value differs.
        if cpus is not None and (leaf/'cpuset.cpus').read_text().strip() != cpus:
            (leaf/'cpuset.cpus').write_text(cpus)
        if node is not None and (leaf/'cpuset.mems').read_text().strip() != str(node):
            (leaf/'cpuset.mems').write_text(str(node))

    def verify(self, index: int, role: str, sandbox_id: str) -> dict:
        evidence = self._verify_vm(index, role, sandbox_id)
        if self.mpam is not None:
            self.mpam.attach(index, role, self.placements[index][0],
                             self._vcpu_threads[index, role], self.leaves[index, role])
        return evidence

    def _verify_vm(self, index: int, role: str, sandbox_id: str) -> dict:
        if not self.legacy:
            return self._verify_native(index, role, sandbox_id)
        from .topology import parse_cpu_list
        from .numa_borrow import read_numa_lru_bytes
        expected = self.leaves[index, role]
        # The leaf was empty immediately before Cube received the opaque token,
        # and Cubelet can resolve that token only to this root-owned registry
        # entry.  A populated leaf with vCPU threads therefore proves routing
        # without an O(number of host processes) /proc scan for every VM.
        actual = expected.resolve()
        if actual == self.parent or not actual.is_relative_to(self.parent):
            raise RuntimeError(f'Cube preallocation cgroup escaped its domain: {actual}')
        cpus = (actual/'cpuset.cpus.effective').read_text().strip()
        mems = (actual/'cpuset.mems.effective').read_text().strip()
        configured_cpus, configured_node = self.placements.get(index, (None, None))
        required_cpus = configured_cpus or (self.parent/'cpuset.cpus.effective').read_text().strip()
        required_mems = (str(configured_node) if configured_node is not None else
                         (self.parent/'cpuset.mems.effective').read_text().strip())
        if parse_cpu_list(cpus) != parse_cpu_list(required_cpus) or parse_cpu_list(mems) != parse_cpu_list(required_mems):
            raise RuntimeError(f'VM effective cpuset mismatch at {actual}: CPUs={cpus}, memory={mems}')
        topology_threads = None
        key = index, role
        if key in self._fine_masks:
            selected = self._full_masks[key] if key in self._expanded else self._fine_masks[key]
            topology_threads = self._apply_thread_affinity(index, role, selected)
            try:
                self._pressure_previous[key] = time.monotonic(), _pressure_total(actual/'cpu.pressure')
            except (OSError, RuntimeError, ValueError):
                pass
        threads = []
        for tid in (actual/'cgroup.threads').read_text().split():
            try:
                status = dict(line.split(':', 1) for line in Path(f'/proc/{tid}/status').read_text().splitlines() if ':' in line)
            except (FileNotFoundError, ProcessLookupError):
                continue  # auxiliary I/O threads may exit during observation
            allowed = status['Cpus_allowed_list'].strip()
            if not parse_cpu_list(allowed) <= parse_cpu_list(cpus):
                raise RuntimeError(f'VM thread {tid} escaped compute cpuset')
            threads.append({'tid':int(tid), 'name':status['Name'].strip(), 'cpus_allowed':allowed})
        if not any(t['name'].startswith('vcpu') for t in threads):
            raise RuntimeError(f'Cube preallocation cgroup routing failed: no vCPU threads in {actual}')
        self._vcpu_threads[key] = tuple(
            (thread['tid'], thread['name']) for thread in threads
            if thread['name'].startswith('vcpu')
        )
        resident, unattributed = read_numa_lru_bytes(actual)
        evidence = {'priority': self.priorities[index], 'cgroup': str(actual),
                'sandbox_id': sandbox_id, 'role': role, 'compute_numa':configured_node,
                'effective_cpus':cpus, 'memory_nodes':sorted(parse_cpu_list(mems)),
                'actual_residency_bytes':resident, 'unattributed_bytes':unattributed,
                'threads':threads, 'enforcement':'preallocation_cgroup',
                'tool_call_cpu_placement': ({
                    'mode': self.topology_mode,
                    'selected_cpus': self._full_masks[key] if key in self._expanded else self._fine_masks[key],
                    'full_cpus': self._full_masks[key], 'target_threads': topology_threads,
                } if topology_threads is not None else None)}
        self.observations.append(evidence)
        return evidence

    def _verify_native(self, index: int, role: str, sandbox_id: str) -> dict:
        from .topology import parse_cpu_list
        from .numa_borrow import read_numa_anon_bytes, read_numa_lru_bytes

        token = self.tokens[index, role]
        record = json.loads((self.registry/token).read_text(encoding='utf-8'))
        relative = record.get('path')
        _configured_cpus, configured_node = self.placements.get(index, (None, None))
        if (record.get('numa_node') != configured_node
                or not isinstance(relative, str)
                or OFFICIAL_CGROUP.fullmatch(relative) is None):
            raise RuntimeError(
                f'CubeSandbox did not publish a valid native VM cgroup for {sandbox_id}'
            )
        actual = (self.cgroup_mount/relative.lstrip('/')).resolve()
        if actual.parent != self.parent:
            raise RuntimeError(f'CubeSandbox VM cgroup escaped its official pool: {actual}')
        key = index, role
        self.leaves[key] = actual
        cpus = (actual/'cpuset.cpus.effective').read_text().strip()
        mems = (actual/'cpuset.mems.effective').read_text().strip()
        configured_cpus, configured_node = self.placements[index]
        required_cpus = (
            configured_cpus
            or Path(f'/sys/devices/system/node/node{configured_node}/cpulist').read_text().strip()
        )
        if not parse_cpu_list(required_cpus) <= parse_cpu_list(cpus):
            raise RuntimeError(
                f'CubeSandbox native cgroup excludes requested CPUs at {actual}: '
                f'requested={required_cpus}, effective={cpus}'
            )
        if self.spillover and role == 'tool':
            socket = self.spillover.topology[configured_node][0]
            peer_cpus = set().union(*(parse_cpu_list(pool)
                for node, pool in self.spillover.pools.items()
                if self.spillover.topology[node][0] == socket))
            if not peer_cpus <= parse_cpu_list(cpus):
                raise RuntimeError('B spillover peer CPUs are outside the native VM cpuset; '
                                   'include the reviewed compute pools in the host plan and requalify')
        effective_mems = parse_cpu_list(mems)
        if effective_mems != {configured_node}:
            raise RuntimeError(
                f'CubeSandbox native cgroup has wrong memory policy at {actual}: '
                f'requested={configured_node}, effective={mems}'
            )
        deadline = time.monotonic() + self.native_vcpu_ready_grace_seconds
        while True:
            threads = []
            for tid_text in (actual/'cgroup.threads').read_text().split():
                tid = int(tid_text)
                try:
                    status = dict(
                        line.split(':', 1)
                        for line in Path(f'/proc/{tid}/status').read_text().splitlines()
                        if ':' in line
                    )
                except (FileNotFoundError, ProcessLookupError):
                    continue
                threads.append({
                    'tid': tid,
                    'name': status['Name'].strip(),
                    'cpus_allowed': status['Cpus_allowed_list'].strip(),
                })
            vcpus = [
                thread for thread in threads
                if thread['name'].startswith('vcpu')
            ]
            if vcpus:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f'CubeSandbox native cgroup has no vCPU threads: {actual}'
                )
            time.sleep(.05)
        requested = parse_cpu_list(required_cpus)
        for thread in vcpus:
            os.sched_setaffinity(thread['tid'], requested)
            effective = set(os.sched_getaffinity(thread['tid']))
            if effective != requested:
                raise RuntimeError(
                    f'CubeSandbox native vCPU affinity could not be enforced '
                    f'for {thread["tid"]}: requested={required_cpus}, '
                    f'effective={_format_cpu_list(effective)}'
                )
            thread['cpus_allowed'] = _format_cpu_list(effective)
        self._vcpu_threads[key] = tuple(
            (thread['tid'], thread['name']) for thread in vcpus
        )
        cpu_qos = apply_vcpu_qos(
            vcpus, policy=self.cpu_qos_policy, qos_class=self.qos_classes[index],
            core_groups=self.core_groups,
        )
        if self.cpu_qos_group_idle:
            with self._topology_lock:
                if str(actual) not in self._cpu_group_originals:
                    self._cpu_group_originals[str(actual)] = {
                        'idle': int((actual/'cpu.idle').read_text()),
                        'weight': int((actual/'cpu.weight').read_text()),
                    }
                    self._journal(update=True)
            cpu_qos['cgroup'] = apply_group_idle(actual, qos_class=self.qos_classes[index])
        if self.cpu_qos_usage_sampler is not None:
            self.cpu_qos_usage_sampler.register(
                key, self.qos_classes[index], [thread['tid'] for thread in vcpus],
            )
        resident, unattributed = read_numa_lru_bytes(actual)
        anon_resident = read_numa_anon_bytes(actual)
        attributed_anon = sum(anon_resident.values())
        initial_residency_check = sandbox_id not in self._initial_residency_verified
        # Incremental restore can leave all guest RAM file-backed until the
        # guest dirties it. Shared template/snapshot cache is not controlled by
        # the VMM allocation policy, so keep anonymous residency as a separate
        # observation rather than using file cache to judge placement.
        local_anon = anon_resident.get(configured_node, 0)
        # The native Cube cgroup is published after its VMM process starts.
        # A small amount of VMM startup memory can therefore predate the
        # authoritative cpuset policy and remain on another node.  Treat the
        # effective cpuset checked above as policy correctness, and retain the
        # residency observation as audit evidence instead of misclassifying
        # those pre-policy pages as misplaced guest RAM.
        self._initial_residency_verified.add(sandbox_id)
        topology_threads = None
        if key in self._fine_masks:
            selected = self._full_masks[key] if key in self._expanded else self._fine_masks[key]
            topology_threads = self._apply_thread_affinity(index, role, selected)
            try:
                self._pressure_previous[key] = (
                    time.monotonic(), _pressure_total(actual/'cpu.pressure')
                )
            except (OSError, RuntimeError, ValueError):
                pass
        evidence = {
            'priority': self.priorities[index],
            'cgroup': str(actual),
            'sandbox_id': sandbox_id,
            'role': role,
            'compute_numa': configured_node,
            'effective_cpus': cpus,
            'memory_nodes': sorted(parse_cpu_list(mems)),
            'requested_cpus': required_cpus,
            'cpu_qos': cpu_qos,
            'actual_residency_bytes': resident,
            'actual_anon_residency_bytes': anon_resident,
            'unattributed_bytes': unattributed,
            'residency_basis': (
                'anonymous_initial_create'
                if initial_residency_check and attributed_anon >= PLACEMENT_SAMPLE_MIN_BYTES
                else 'insufficient_anonymous_sample_initial_create'
                if initial_residency_check
                else 'restore_policy_only'
            ),
            'local_residency_fraction': (
                local_anon / attributed_anon
                if (initial_residency_check
                    and attributed_anon >= PLACEMENT_SAMPLE_MIN_BYTES) else None
            ),
            'remote_anon_residency_bytes': attributed_anon - local_anon,
            'threads': threads,
            'enforcement': 'cubesandbox_native_mempolicy_and_affinity',
            'tool_call_cpu_placement': ({
                'mode': self.topology_mode,
                'selected_cpus': (
                    self._full_masks[key] if key in self._expanded else self._fine_masks[key]
                ),
                'full_cpus': self._full_masks[key],
                'target_threads': topology_threads,
            } if topology_threads is not None else None),
        }
        self.observations.append(evidence)
        return evidence

    def close(self):
        if self.mpam is not None:
            self.mpam.close()
        if self.core_groups is not None:
            self.core_groups.close()
            self.core_groups = None
        # Revoke capabilities first; never recursively delete an arbitrary path.
        for token in self.tokens.values():
            (self.registry / token).unlink(missing_ok=True)
        if not self.legacy:
            restore_group_idle(self.parent, self._cpu_group_originals)
            self._cpu_group_originals.clear()
            if self.lock_file is not None:
                self.lock_file.close()
                self.lock_file = None
            if self.journal is not None:
                self.journal.unlink(missing_ok=True)
            return
        # Cube's destroy response can precede the final VMM thread leaving its
        # cgroup by a few seconds.  Retry the same known leaves rather than
        # making the next qualification or arm fail on that teardown race.
        pending = list(reversed(self.paths))
        deadline = time.monotonic() + 15
        last_errors: dict[Path, OSError] = {}
        while pending:
            retry = []
            for path in pending:
                try:
                    path.rmdir()
                    last_errors.pop(path, None)
                except FileNotFoundError:
                    last_errors.pop(path, None)
                except OSError as exc:
                    retry.append(path)
                    last_errors[path] = exc
            if not retry or time.monotonic() >= deadline:
                pending = retry
                break
            pending = retry
            time.sleep(0.1)
        # Cube may lose the API record while an owned shim remains alive.  At
        # this point every sandbox has already been destroyed and capabilities
        # are revoked, so terminate processes only inside our exact leaves.
        if pending:
            for path in pending:
                kill = path / 'cgroup.kill'
                try:
                    if kill.exists():
                        kill.write_text('1')
                except FileNotFoundError:
                    pass
            deadline = time.monotonic() + 5
            while pending:
                retry = []
                for path in pending:
                    try:
                        path.rmdir()
                        last_errors.pop(path, None)
                    except FileNotFoundError:
                        last_errors.pop(path, None)
                    except OSError as exc:
                        retry.append(path)
                        last_errors[path] = exc
                if not retry or time.monotonic() >= deadline:
                    pending = retry
                    break
                pending = retry
                time.sleep(0.1)
        if self.lock_file is not None:
            self.lock_file.close()
            self.lock_file = None
        if pending:
            raise RuntimeError(
                'priority domain cleanup failed: '
                + '; '.join(str(last_errors[path]) for path in pending)
            )
        if self.journal is not None:
            self.journal.unlink(missing_ok=True)


def cleanup_priority_domains(directory: Path):
    """Supervisor recovery after a worker is forcibly killed; VMs must die first."""
    import fcntl
    REGISTRY.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    REGISTRY.mkdir(exist_ok=True, mode=0o700)
    for folder in (REGISTRY.parent, REGISTRY):
        st=folder.lstat()
        if folder.is_symlink() or st.st_uid!=0 or st.st_mode&0o077:
            raise RuntimeError('unsafe priority cleanup registry')
    for journal in directory.glob('clawbox-*.json'):
        st=journal.lstat()
        if journal.is_symlink() or st.st_uid != 0 or st.st_mode & 0o077:
            raise RuntimeError('unsafe priority cleanup journal')
        record=json.loads(journal.read_text())
        prefix=record['prefix']; parent=Path(record['parent']).resolve()
        if (not re.fullmatch(r'clawbox-[0-9a-f]{32}',prefix)
                or journal.name != prefix+'.json'
                or not parent.is_relative_to(Path('/sys/fs/cgroup/cube_sandbox/sandbox'))):
            raise ValueError('invalid priority cleanup domain')
        name=hashlib.sha256(str(parent).encode()).hexdigest()+'.lock'
        with (REGISTRY/name).open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            for token in record['tokens']:
                if not re.fullmatch(r'[0-9a-f]{32}',token):
                    raise ValueError('invalid priority cleanup token')
                (REGISTRY/token).unlink(missing_ok=True)
            if record.get('native'):
                restore_group_idle(parent, record.get('cpu_group_originals', {}))
                journal.unlink()
                continue
            paths=[]
            for index,priority in record['priorities'].items():
                if not index.isdecimal() or priority not in ('high','low','neutral'):
                    raise ValueError('invalid priority cleanup session')
                session=parent/(prefix+'-'+priority)/f'session-{int(index):04d}'
                paths.extend([session/'runtime',session/'tool',session])
            paths.extend([parent/(prefix+'-high'),parent/(prefix+'-low')])
            # A killed worker cannot run PriorityDomain.close().  Cube's API
            # can still report a sandbox destroyed before its last shim leaves
            # the owned leaf, so recovery needs the same bounded wait and
            # exact-cgroup kill used by normal teardown.
            pending=list(paths)
            deadline=time.monotonic()+15
            last_errors: dict[Path,OSError]={}
            while pending:
                retry=[]
                for path in pending:
                    try:
                        path.rmdir()
                        last_errors.pop(path,None)
                    except FileNotFoundError:
                        last_errors.pop(path,None)
                    except OSError as exc:
                        retry.append(path); last_errors[path]=exc
                if not retry or time.monotonic()>=deadline:
                    pending=retry; break
                pending=retry; time.sleep(.1)
            if pending:
                for path in pending:
                    kill=path/'cgroup.kill'
                    try:
                        if kill.exists():
                            kill.write_text('1')
                    except FileNotFoundError:
                        pass
                deadline=time.monotonic()+5
                while pending:
                    retry=[]
                    for path in pending:
                        try:
                            path.rmdir()
                            last_errors.pop(path,None)
                        except FileNotFoundError:
                            last_errors.pop(path,None)
                        except OSError as exc:
                            retry.append(path); last_errors[path]=exc
                    if not retry or time.monotonic()>=deadline:
                        pending=retry; break
                    pending=retry; time.sleep(.1)
            if pending:
                raise RuntimeError('priority recovery cleanup failed: '
                                   +'; '.join(str(last_errors[path]) for path in pending))
            journal.unlink()
