from __future__ import annotations

from pathlib import Path

import random
import time
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from enum import Enum
from threading import Lock, RLock
from collections.abc import Callable
from typing import Any, Mapping

from clawbox.replay.lifecycle import LifecycleError
from clawbox.experiments.control_timing import capture_spans

from .client import CubeSandboxClient, Ownership
from clawbox.experiments.snapshot_pool import SnapshotKey, SnapshotManifest, WarmSnapshotPool, WarmCapacityError
from clawbox.experiments.spec_types import SnapshotTier


class SandboxState(str, Enum):
    NEW = "new"
    CREATING = "creating"
    RUNNING = "running"
    CHECKPOINTING = "checkpointing"
    UNKNOWN = "unknown"
    SWAPPED = "swapped"
    RESTORING = "restoring"
    DESTROYING = "destroying"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class LifecycleTiming:
    operation: str
    started_unix_s: float
    completed_unix_s: float
    started_monotonic_s: float
    completed_monotonic_s: float
    service_seconds: float
    state_before: str
    state_after: str
    status: str = "ok"
    error_type: str | None = None
    host_memory_before: dict[str, Any] | None = None
    host_memory_after: dict[str, Any] | None = None
    host_observed_reclaimed_bytes: int | None = None
    host_observed_growth_bytes: int | None = None
    host_observed_net_change_bytes: int | None = None
    host_reclamation_evidence: str = "unavailable"
    lifecycle_mechanism: str | None = None
    tier_from: str | None = None
    tier_to: str | None = None
    snapshot_generation: int | None = None
    snapshot_path: str | None = None
    snapshot_metrics: dict[str, Any] | None = None
    host_memory_effect: dict[str, dict[str, int]] | None = None
    stage_seconds: dict[str, float] | None = None
    create_attempts: list[dict[str, Any]] | None = None
    stage_spans: list[dict[str, Any]] | None = None
    storage_observations: dict[str, Any] | None = None


class _StageSeconds(dict):
    def __init__(self):
        super().__init__()
        self.spans = []


class CubeSandboxLifecycle:
    """Concurrency-safe policy layer over official CubeSandbox lifecycle calls."""

    def __init__(self, client: CubeSandboxClient, *, template: str,
                 node_name: str, ownership: Ownership,
                 storage_domain: str | None = None,
                 storage_domain_root: str | None = None,
                 peer_control_socket: str | None = None,
                 allow_internet_access: bool = True,
                 env_vars: Mapping[str, str] | None = None,
                 network_allow_out: list[str] | None = None,
                 network_deny_out: list[str] | None = None,
                 physical_observation: Callable[[], Mapping[str, Any]] | None = None,
                 storage_observation: Callable[[], Mapping[str, Any]] | None = None,
                 role: str = "tool", warm_snapshot_root: str | None = None,
                 cold_snapshot_root: str | None = None,
                 snapshot_pool: WarmSnapshotPool | None = None,
                 snapshot_reservation_bytes: int | None = None,
                 snapshot_mechanism: str = "incremental-cow", lazy_restore: bool = True,
                 snapshot_compression: str = "none",
                 snapshot_compression_binary: str = "clawbox-zstd-page-snapshot",
                 snapshot_storage: str = "tiered", numa_borrower: Any = None,
                 configured_memory_bytes: int | None = None,
                 charge_sample: Callable[[], int] | None = None,
                 cgroup_token: str | None = None,
                 verify_cgroup: Callable[[str], Any] | None = None,
                 prepare_cgroup: Callable[[], Any] | None = None,
                 default_snapshot_tier: SnapshotTier | None = None,
                 snapshot_reuse_probability: float | None = None,
                 warm_restore_seconds_per_gib: float | None = None,
                 cold_restore_seconds_per_gib: float | None = None,
                 next_use_residency: bool = False,
                 restore_promotion: str = "off",
                 snapshot_page_profiler: Any = None,
                 managed_snapshot_store: Any = None,
                 snapshot_home_node: int | None = None,
                 snapshot_hot_prefetch_bytes: int = 64 * 1024 * 1024,
                 snapshot_page_event: Callable[[Mapping[str, Any]], None] | None = None) -> None:
        self.managed_snapshot_store = managed_snapshot_store
        self.snapshot_home_node = snapshot_home_node
        self.snapshot_hot_prefetch_bytes = snapshot_hot_prefetch_bytes
        if managed_snapshot_store is not None:
            snapshot_mechanism, snapshot_compression = 'incremental-cow', 'none'
            snapshot_storage, lazy_restore = 'tiered', True
            restore_promotion, default_snapshot_tier = 'off', SnapshotTier.COLD
        if snapshot_storage not in {"tiered", "warm-only"}:
            raise ValueError("invalid snapshot storage")
        self.snapshot_storage = snapshot_storage
        if snapshot_mechanism not in {"full-copy", "incremental-cow"}:
            raise ValueError("invalid snapshot mechanism")
        if snapshot_mechanism == "incremental-cow" and not lazy_restore:
            raise ValueError("incremental-cow requires lazy restore")
        self.snapshot_mechanism = snapshot_mechanism
        if snapshot_compression not in {"none", "zstd-page"}:
            raise ValueError("invalid snapshot compression")
        self.snapshot_compression = snapshot_compression
        self.snapshot_compression_binary = snapshot_compression_binary
        self.lazy_restore = lazy_restore
        self._snapshot_tier: SnapshotTier | None = None
        self.client = client
        self.template = template
        self.node_name = node_name
        self.storage_domain = storage_domain
        self.storage_domain_root = storage_domain_root
        self.peer_control_socket = peer_control_socket
        self._replica_memory_path: str | None = None
        self._compression_reuse_manifest: str | None = None
        self._peer_retired_warm_paths: set[str] = set()
        self.ownership = ownership
        self.allow_internet_access = allow_internet_access
        self.env_vars = dict(env_vars or {})
        if cgroup_token:
            self.env_vars['CLAWBOX_CGROUP_TOKEN'] = cgroup_token
        self.verify_cgroup = verify_cgroup
        self.prepare_cgroup = prepare_cgroup
        self.network_allow_out = list(network_allow_out or [])
        self.network_deny_out = list(network_deny_out or [])
        self.physical_observation = physical_observation
        self.storage_observation = storage_observation
        self.role = role
        self.warm_snapshot_root = warm_snapshot_root
        self.cold_snapshot_root = cold_snapshot_root
        self.snapshot_pool = snapshot_pool
        self.default_snapshot_tier = default_snapshot_tier
        self.snapshot_reuse_probability = snapshot_reuse_probability
        self.warm_restore_seconds_per_gib = warm_restore_seconds_per_gib
        self.cold_restore_seconds_per_gib = cold_restore_seconds_per_gib
        self.next_use_residency = next_use_residency
        if restore_promotion not in {"off", "if_fit"}:
            raise ValueError("invalid snapshot restore promotion")
        self.restore_promotion = restore_promotion
        self._snapshot_next_use_monotonic_s: float | None = None
        self._snapshot_next_use_revision = 0
        self._tool_paused_at = None
        self._placement_basis = None
        self._snapshot_next_use_expires_at: float | None = None
        self._snapshot_next_use_lock = Lock()
        self.snapshot_reservation_bytes = snapshot_reservation_bytes
        self.numa_borrower = numa_borrower
        self.configured_memory_bytes = configured_memory_bytes
        self.charge_sample = charge_sample
        self.checkpoint_charge_bytes: int | None = None
        self.sandbox = None
        self.sandbox_id: str | None = None
        self._state = SandboxState.NEW
        self._lock = RLock()
        self._timings: list[LifecycleTiming] = []
        self._page_reclaim_files: list[Path] = []
        self._tier = SnapshotTier.LOCAL
        self._generation = 0
        self._snapshot_key: SnapshotKey | None = None
        self._snapshot_parent_key: SnapshotKey | None = None
        self._pending_snapshot_keys: set[SnapshotKey] = set()
        self._warm_paths: set[str] = set()
        self._first_tool_restore: dict[str, Any] | None = None
        self._restore_fault_sampler = None
        self.snapshot_page_profiler = snapshot_page_profiler
        self.snapshot_page_event = snapshot_page_event
        self.snapshot_page_controller = None
        self._cache_snapshot: Path | None = None
        self._snapshot_cold_ready: Callable[[int], None] | None = None

    def set_snapshot_cold_ready(
        self, callback: Callable[[int], None] | None,
    ) -> None:
        """Publish COLD availability without doing speculative I/O inline."""
        with self._lock:
            self._snapshot_cold_ready = callback

    def _commit_managed_snapshot(self, manifest, path):
        store = self.managed_snapshot_store
        if store is None:
            return manifest
        with self._snapshot_next_use_lock:
            forecast = dict(next_use=self._snapshot_next_use_monotonic_s,
                            next_use_expires_at=self._snapshot_next_use_expires_at,
                            next_use_revision=self._snapshot_next_use_revision)
        owner = (self.ownership.session_id, self.role)
        if hasattr(store, 'register_lineage_async'):
            accepted = store.register_lineage_async(
                path, owner=owner, home_node=self.snapshot_home_node, **forecast,
            )
            return {**manifest, 'snapshot_backend': 'idle-private-increments-v2',
                    'native_staging_bytes': manifest['allocated_bytes'],
                    'managed_encoding_pending': accepted,
                    'managed_objects': [],
                    'managed_shared_bytes': store.used}
        objects = store.register_lineage(
            path, owner=owner, home_node=self.snapshot_home_node, **forecast,
        )
        return {**manifest, 'snapshot_backend': 'idle-private-increments-v2',
                'native_staging_bytes': manifest['allocated_bytes'],
                'managed_encoding_pending': False,
                'managed_objects': [asdict(record) for record in objects],
                'managed_shared_bytes': store.used}

    def set_snapshot_next_use(self, deadline: float | None, revision: int = 0, *, expires_at: float | None = None) -> None:
        """Publish the current response forecast and its observation expiry."""
        # GPU queue updates are frequent. Never wait for a checkpoint/restore
        # that holds the lifecycle lock; a dedicated short lock orders only
        # deadline revisions and the pool update takes its metadata lock.
        with self._snapshot_next_use_lock:
            if revision < self._snapshot_next_use_revision:
                return
            self._snapshot_next_use_monotonic_s = deadline
            self._snapshot_next_use_revision = revision
            self._snapshot_next_use_expires_at = expires_at
        if self.managed_snapshot_store is not None:
            self.managed_snapshot_store.update_next_use(
                (self.ownership.session_id, self.role), deadline, expires_at, revision=revision)
        key = self._snapshot_key
        # Running VMs either have no snapshot or retain a WARM predecessor that
        # cannot be evicted. Their next checkpoint reads the scalar directly,
        # so avoid a global pool-lock acquisition on every GPU queue update.
        if (
            key is not None
            and self._state is SandboxState.SWAPPED
            and self._snapshot_tier is SnapshotTier.WARM
            and self.snapshot_pool is not None
        ):
            self.snapshot_pool.update_next_use(key, deadline, revision, expires_at=expires_at)

    def _emit_snapshot_page_event(self, event: Mapping[str, Any] | None) -> None:
        if event is not None and self.snapshot_page_event is not None:
            self.snapshot_page_event(event)

    def _stop_snapshot_page_profile(self, reason: str) -> None:
        if self.snapshot_page_profiler is not None:
            self._emit_snapshot_page_event(
                self.snapshot_page_profiler.stop(reason=reason)
            )

    def claim_first_tool_after_restore(self, execution_id: str) -> None:
        """Claim at admission, so concurrent completion order cannot relabel it."""
        with self._lock:
            marker = self._first_tool_restore
            if marker is not None and marker.get("execution_id") is None:
                marker["execution_id"] = execution_id

    def complete_first_tool_after_restore(self, execution_id: str, *,
                                         tool_seconds: float, status: str) -> dict[str, Any] | None:
        with self._lock:
            marker = self._first_tool_restore
            if marker is None or marker.get("execution_id") != execution_id:
                return None
            completed = time.monotonic()
            faults = self._restore_fault_sampler.stop() if self._restore_fault_sampler else {}
            self._restore_fault_sampler = None
            self._first_tool_restore = None
            return {
                **marker,
                "first_tool_after_restore_seconds": max(0.0, tool_seconds),
                "restore_ready_to_first_tool_complete_seconds": max(
                    0.0, completed - marker["restore_ready_monotonic_s"]),
                "status": status,
                **{key: value for key, value in faults.items()
                   if key in {"host_vm_minor_faults_delta", "host_vm_major_faults_delta",
                              "host_vm_disk_read_bytes_delta"}},
                "fault_counter_scope": "host_vm_processes_restore_ready_to_first_tool_complete",
            }

    @property
    def state(self) -> SandboxState:
        with self._lock:
            return self._state

    @property
    def resident(self) -> bool:
        # A single-state observation is not a transition guard. Admission and
        # victim selection call this while holding their global condition;
        # waiting for a slow cpuset rebind/RPC here stalls unrelated sessions.
        # Lifecycle operations still acquire _lock and recheck their state.
        return self._state is SandboxState.RUNNING

    @property
    def preparation_generation(self) -> int | None:
        """Nonblocking hint; preparation rechecks under the snapshot lock."""
        return self._generation if self._state is SandboxState.SWAPPED else None

    @property
    def preparation_cold_generation(self) -> int | None:
        """Return the paused generation only after its COLD path is authoritative."""
        return (
            self._generation
            if self._state is SandboxState.SWAPPED
            and self._snapshot_tier is SnapshotTier.COLD
            else None
        )

    @property
    def tier(self) -> SnapshotTier:
        with self._lock:
            return self._tier

    @property
    def timings(self) -> list[dict[str, object]]:
        with self._lock:
            return [asdict(item) for item in self._timings]

    def _record(self, operation: str, before: SandboxState, after: SandboxState,
                started_wall: float, started_mono: float, *,
                status: str = "ok", error_type: str | None = None,
                host_memory_before: Mapping[str, Any] | None = None,
                tier_from: str | None = None, tier_to: str | None = None,
                snapshot_generation: int | None = None,
                snapshot_path: str | None = None,
                snapshot_metrics: Mapping[str, Any] | None = None,
                storage_observations: Mapping[str, Any] | None = None,
                stage_seconds: Mapping[str, float] | None = None,
                create_attempts: list[dict[str, Any]] | None = None) -> float:
        completed_wall = time.time()
        completed_mono = time.monotonic()
        duration = max(0.0, completed_mono - started_mono)
        measured_stages = dict(stage_seconds or {})
        observation_started = time.monotonic()
        try:
            host_memory_after = self._observe_physical()
        finally:
            measured_stages["physical_observation_after_s"] = max(
                0.0, time.monotonic() - observation_started,
            )
        before_used = self._host_used(host_memory_before)
        after_used = self._host_used(host_memory_after)
        reclaimed = growth = net_change = None
        evidence = "unavailable"
        if before_used is not None and after_used is not None:
            reclaimed = max(0, before_used - after_used)
            growth = max(0, after_used - before_used)
            net_change = after_used - before_used
            if operation == "checkpoint":
                scope = ("local_cgroup" if host_memory_before is not None and
                         "local_used_bytes" in host_memory_before else "whole_host")
                evidence = (
                    f"observed_{scope}_reclamation"
                    if reclaimed > 0
                    else f"not_observed_{scope}_reclamation"
                )
        memory_effect: dict[str, dict[str, int]] = {}
        if host_memory_before is not None and host_memory_after is not None:
            for key in (
                "local_used_bytes", "shared_live_used_bytes",
                "combined_live_used_bytes", "host_used_bytes",
            ):
                before_value = host_memory_before.get(key)
                after_value = host_memory_after.get(key)
                if (isinstance(before_value, int) and not isinstance(before_value, bool)
                        and isinstance(after_value, int) and not isinstance(after_value, bool)):
                    memory_effect[key] = {
                        "before_bytes": before_value,
                        "after_bytes": after_value,
                        "net_change_bytes": after_value - before_value,
                        "reclaimed_bytes": max(0, before_value - after_value),
                        "growth_bytes": max(0, after_value - before_value),
                    }
        self._timings.append(LifecycleTiming(
            operation, started_wall, completed_wall, started_mono,
            completed_mono, duration, before.value, after.value,
            status, error_type,
            dict(host_memory_before) if host_memory_before is not None else None,
            dict(host_memory_after) if host_memory_after is not None else None,
            reclaimed, growth, net_change, evidence,
            "cubesandbox_pause_snapshot_destroy" if operation == "checkpoint" else None,
            tier_from, tier_to, snapshot_generation, snapshot_path,
            dict(snapshot_metrics) if snapshot_metrics is not None else None,
            memory_effect or None,
            measured_stages or None,
            create_attempts,
            getattr(stage_seconds, 'spans', None),
            dict(storage_observations) if storage_observations is not None else None,
        ))
        return duration

    @contextmanager
    def _measure_stage(self, timings: dict[str, float], name: str):
        started = time.monotonic()
        cpu = time.thread_time_ns()
        status = 'error'
        try:
            with capture_spans() as nested:
                yield
            status = 'ok'
        finally:
            ended = time.monotonic()
            timings[name] = max(0.0, ended - started)
            if isinstance(timings, _StageSeconds):
                timings.spans.extend(nested)
                timings.spans.append({'stage': name, 'start_ns': int(started * 1e9),
                                      'end_ns': int(ended * 1e9), 'status': status,
                                      'thread_cpu_ns': time.thread_time_ns() - cpu})

    def _observe_physical(self) -> Mapping[str, Any] | None:
        return self.physical_observation() if self.physical_observation is not None else None

    def _observe_storage(self) -> Mapping[str, Any] | None:
        return self.storage_observation() if self.storage_observation is not None else None

    def _capture_storage(self, observations: dict[str, Any], label: str) -> None:
        try:
            sample = self._observe_storage()
        except Exception as exc:
            observations[label] = {
                "status": "error",
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
            return
        if sample is not None:
            observations[label] = dict(sample)

    @staticmethod
    def _host_used(sample: Mapping[str, Any] | None) -> int | None:
        if sample is None:
            return None
        value = sample.get("local_used_bytes", sample.get("host_used_bytes"))
        return int(value) if isinstance(value, int) and not isinstance(value, bool) else None

    def start(self) -> float:
        with self._lock:
            if self._state is not SandboxState.NEW:
                raise LifecycleError("CubeSandbox lifecycle already started")
            before = self._state
            self._state = SandboxState.CREATING
            started_wall, started_mono = time.time(), time.monotonic()
            stage_seconds: dict[str, float] = _StageSeconds()
            create_attempts: list[dict[str, Any]] = []
            with self._measure_stage(stage_seconds, "physical_observation_before_s"):
                host_memory_before = self._observe_physical()
            try:
                if self.prepare_cgroup is not None:
                    with self._measure_stage(stage_seconds, "prepare_cgroup_s"):
                        self.prepare_cgroup()
                # CubeMaster's 130597 response is a definite scheduler
                # rejection: no VM was created, so retrying is safe. Sleep
                # outside the shared lifecycle slot so checkpoints that free
                # capacity cannot be starved by rejected create calls.
                capacity_retry_seconds = float(
                    getattr(self.client, "create_capacity_retry_seconds", 0.0)
                )
                retry_deadline = time.monotonic() + capacity_retry_seconds
                retry_attempt = 0
                while True:
                    attempt_stages: dict[str, float] = {}
                    attempt = {"attempt": len(create_attempts) + 1, "spans": []}
                    create_attempts.append(attempt)
                    try:
                        # Bound concurrent lifecycle calls and measure queue
                        # time separately from the actual Cube API operation.
                        with self._transfer("create", attempt_stages):
                            with self._measure_stage(attempt_stages, "api_create_s"):
                                self.sandbox = self.client.create_sandbox(
                                    template=self.template, node_name=self.node_name,
                                    ownership=self.ownership, env_vars=self.env_vars or None,
                                    allow_internet_access=self.allow_internet_access,
                                    network_allow_out=self.network_allow_out or None,
                                    network_deny_out=self.network_deny_out or None,
                                    create_trace=attempt["spans"],
                                    **({"storage_domain": self.storage_domain} if self.storage_domain else {}),
                                )
                        break
                    except Exception as exc:
                        attempt["error_type"] = type(exc).__name__
                        if (capacity_retry_seconds <= 0
                                or not self.client.is_create_capacity_error(exc)):
                            raise
                        retry_attempt += 1
                        ceiling = min(2.0, 0.25 * (2 ** min(retry_attempt - 1, 3)))
                        delay = random.uniform(0.0, ceiling)
                        remaining = retry_deadline - time.monotonic()
                        if remaining <= 0 or delay > remaining:
                            raise
                        stage_seconds["create_capacity_retry_count"] = float(retry_attempt)
                        stage_seconds["create_capacity_retry_sleep_s"] = (
                            stage_seconds.get("create_capacity_retry_sleep_s", 0.0) + delay
                        )
                        time.sleep(delay)
                    finally:
                        for name in ("transfer_slot_wait_s", "api_create_s"):
                            stage_seconds[name] = (
                                stage_seconds.get(name, 0.0) + attempt_stages.get(name, 0.0)
                            )
                self.sandbox_id = self.client.sandbox_id(self.sandbox)
                verified = None
                if self.verify_cgroup is not None:
                    with self._measure_stage(stage_seconds, "verify_cgroup_s"):
                        verified = self.verify_cgroup(self.sandbox_id)
                if self.numa_borrower is not None:
                    with self._measure_stage(stage_seconds, "pin_local_s"):
                        verified_cgroup = verified.get('cgroup') if isinstance(verified, Mapping) else None
                        placement = (
                            verified if isinstance(verified, Mapping)
                            and isinstance(verified.get('actual_residency_bytes'), Mapping)
                            and isinstance(verified.get('actual_anon_residency_bytes'), Mapping)
                            else None
                        )
                        if verified_cgroup is None:
                            pin_observation = self.numa_borrower.pin_local(self.sandbox_id)
                        else:
                            pin_observation = self.numa_borrower.pin_local(
                                self.sandbox_id, verified_cgroup=verified_cgroup,
                                **({'verified_placement': placement} if placement else {}),
                            )
                        if isinstance(pin_observation, Mapping):
                            for name in ("vm_lock_wait_seconds", "discovery_seconds",
                                         "placement_service_seconds"):
                                stage_seconds[f"pin_local_{name}"] = pin_observation[name]
                self._state = SandboxState.RUNNING
                return self._record("create", before, self._state,
                                    started_wall, started_mono,
                                    host_memory_before=host_memory_before,
                                    stage_seconds=stage_seconds, create_attempts=create_attempts)
            except Exception as exc:
                self._state = before
                self._record(
                    "create", before, before, started_wall, started_mono,
                    status="error", error_type=type(exc).__name__,
                    host_memory_before=host_memory_before,
                    stage_seconds=stage_seconds,
                    create_attempts=create_attempts,
                )
                raise

    @property
    def uses_tool_warm(self):
        return (self.role == 'tool'
                and getattr(self.managed_snapshot_store, 'private_storage', None) == 'tool_warm')

    def _managed_checkpoint_tier(self):
        if self.uses_tool_warm:
            with self._snapshot_next_use_lock:
                warm, self._placement_basis = self.managed_snapshot_store.tool_return_soon(
                    self._snapshot_next_use_monotonic_s,
                    self._snapshot_next_use_expires_at, time.monotonic())
            if warm:
                return SnapshotTier.WARM
        return SnapshotTier.COLD

    @contextmanager
    def reserve_checkpoint(self, *, tier: SnapshotTier | None = None):
        """Reserve WARM capacity before any member of an idle VM pair pauses.

        The caller enters both lifecycles' contexts before checkpointing either.
        Failed pair admission therefore releases reservations without pausing a VM.
        """
        with self._lock:
            target = SnapshotTier.COLD if self.managed_snapshot_store is not None else (tier or self.default_snapshot_tier)
            if self.snapshot_storage == "warm-only":
                if target is SnapshotTier.COLD:
                    raise ValueError("COLD snapshots are disabled by warm-only storage")
                target = SnapshotTier.WARM
            key = None
            if self.resident and target is SnapshotTier.WARM:
                if self.snapshot_pool is None or self.snapshot_reservation_bytes is None:
                    raise RuntimeError("WARM snapshot accounting is not configured")
                key = SnapshotKey(self.ownership.session_id, self.role, self._generation + 1)
                self.snapshot_pool.reserve_for_admission(
                    key, self.snapshot_reservation_bytes, timeout_s=0,
                    retention_value_seconds=self._retention_value_seconds(
                        self.configured_memory_bytes or self.snapshot_reservation_bytes),
                    next_use_monotonic_s=self._snapshot_next_use_monotonic_s,
                    next_use_expires_at=self._snapshot_next_use_expires_at,
                )
                self._pending_snapshot_keys.add(key)
            try:
                yield
            finally:
                if (key is not None and key in self._pending_snapshot_keys
                        and self._state is SandboxState.RUNNING):
                    self.snapshot_pool.abort(key)
                    self._pending_snapshot_keys.discard(key)

    @staticmethod
    def _pause_application_code(exc: BaseException) -> int | None:
        # The SDK exposes the HTTP status; CubeMaster's code is in its message.
        import re
        match = re.search(r"CubeMaster returned error code (\d+):", str(exc))
        return int(match.group(1)) if match else getattr(exc, "status_code", None)

    @staticmethod
    def _is_pause_incomplete_error(exc: BaseException) -> bool:
        from requests import Timeout
        code = CubeSandboxLifecycle._pause_application_code(exc)
        return (isinstance(exc, (Timeout, TimeoutError))
                or code in {408, 504}
                or (code == 130595 and any(word in str(exc).lower()
                    for word in ('deadline exceeded', 'timed out'))))

    @staticmethod
    def _is_pause_begin_connection_error(exc: BaseException) -> bool:
        return (
            CubeSandboxLifecycle._pause_application_code(exc) == 130400
            and "begin pause snapshot: invalid connection" in str(exc).lower()
        )

    @staticmethod
    def _is_pause_already_committed_error(exc: BaseException) -> bool:
        """Recognize Cube's idempotent BeginPause conflict precisely.

        CubeMaster can commit PauseToSnapshot and then retry BeginPause after
        the original control response is lost.  The retry reports 130400 even
        though the VM is paused and the requested snapshot is complete.  The
        caller still requires both of those authoritative facts before it
        reconciles the operation.
        """
        return (
            CubeSandboxLifecycle._pause_application_code(exc) == 130400
            and "begin pause snapshot:" in str(exc).lower()
            and "already has pause snapshot" in str(exc).lower()
        )

    def checkpoint_and_evict(self, *, tier: SnapshotTier | None = None) -> float | None:
        """Ask CubeSandbox to snapshot the VM and destroy its live runtime.

        CubeSandbox commit 64102d9 implements its pause API as
        ``PauseToSnapshot`` followed by a keep-tombstone destroy. The API
        completion is still not, by itself, physical-memory evidence; the
        before/after host observations below remain explicit in every record.
        """
        with self._lock:
            # Pressure eviction and the session's delayed eager callback can
            # converge on the same idle VM. The lifecycle lock serializes the
            # calls; the loser observes the already-swapped state and treats
            # the desired state as satisfied instead of failing an unrelated
            # Tool admission.
            if self._state is SandboxState.SWAPPED:
                return None
            if self.sandbox is None or self._state is not SandboxState.RUNNING:
                raise LifecycleError("CubeSandbox is not resident")
            if tier is None:
                tier = self.default_snapshot_tier
            if self.managed_snapshot_store is not None:
                tier = self._managed_checkpoint_tier()
            if self.snapshot_storage == "warm-only":
                if tier is SnapshotTier.COLD:
                    raise ValueError("COLD snapshots are disabled by warm-only storage")
                tier = SnapshotTier.WARM
            if tier is None and self.snapshot_mechanism == "incremental-cow":
                tier = SnapshotTier.COLD
            if tier is SnapshotTier.COLD and not self.cold_snapshot_root:
                raise ValueError("COLD checkpoint requires cold_snapshot_root")
            before = self._state
            started_wall, started_mono = time.time(), time.monotonic()
            stage_seconds: dict[str, float] = _StageSeconds()
            if self.snapshot_page_profiler is not None:
                with self._measure_stage(stage_seconds, "snapshot_page_profile_stop_s"):
                    self._stop_snapshot_page_profile(
                        f"checkpoint_g{self._generation + 1}"
                    )
            # Read the verified VM leaf while it is still live. Include pages on
            # every NUMA node because a borrowed VM resumes on LOCAL memory.
            if self.charge_sample is not None:
                self.checkpoint_charge_bytes = self.charge_sample()
            self._state = SandboxState.CHECKPOINTING
            with self._measure_stage(stage_seconds, 'physical_observation_before_s'):
                host_memory_before = self._observe_physical()
            key = None
            lineage_parent = self._snapshot_key
            pause_attempted = False
            pause_completed = False
            path = None
            predecessor = (self._snapshot_key if self._snapshot_tier is SnapshotTier.WARM
                           and self._tier is SnapshotTier.LOCAL else None)
            try:
                manifest = None
                # A disabled or undersized WARM pool is the SSD-only ablation,
                # not a failed checkpoint. Keep the same placement policy but
                # materialize this generation in COLD when it cannot fit WARM.
                if (tier is SnapshotTier.WARM and self.snapshot_pool is not None
                        and self.snapshot_reservation_bytes is not None
                        and self.snapshot_reservation_bytes > self.snapshot_pool.capacity_bytes):
                    if self.snapshot_storage == "warm-only":
                        raise WarmCapacityError("WARM pool is too small; disk fallback is disabled")
                    tier = SnapshotTier.COLD
                if tier is None:
                    with self._transfer("checkpoint", stage_seconds), self._measure_stage(stage_seconds, "api_checkpoint_s"):
                        priority = (
                            self.managed_snapshot_store.foreground_checkpoint()
                            if self.managed_snapshot_store is not None
                            and hasattr(self.managed_snapshot_store, "foreground_checkpoint")
                            else nullcontext()
                        )
                        with priority:
                            pause_attempted = True
                            self.client.pause_sandbox(
                                self.sandbox, snapshot_mechanism=self.snapshot_mechanism,
                            )
                            pause_completed = True
                else:
                    if tier is SnapshotTier.LOCAL:
                        raise ValueError("cannot checkpoint a sandbox to LOCAL")
                    self._generation += 1
                    key = SnapshotKey(self.ownership.session_id, self.role, self._generation)
                    if tier is SnapshotTier.WARM:
                        if self.snapshot_pool is None or self.snapshot_reservation_bytes is None:
                            raise RuntimeError("WARM snapshot accounting is not configured")
                        try:
                            retention_value = self._retention_value_seconds(
                                self.configured_memory_bytes
                                or self.snapshot_reservation_bytes
                            )
                            if self.uses_tool_warm:
                                # No tier copies or peer evictions on the pause path.
                                self.snapshot_pool.reserve_without_spill(key, self.snapshot_reservation_bytes)
                            elif key not in self._pending_snapshot_keys:
                                self.snapshot_pool.reserve_for_admission(
                                    key, self.snapshot_reservation_bytes,
                                    timeout_s=0 if predecessor is not None or self.default_snapshot_tier is not None else 120,
                                    retention_value_seconds=retention_value,
                                    next_use_monotonic_s=self._snapshot_next_use_monotonic_s,
                                    next_use_expires_at=self._snapshot_next_use_expires_at,
                                )
                            self._pending_snapshot_keys.add(key)
                        except WarmCapacityError:
                            if self.snapshot_storage == "warm-only":
                                raise
                            if self.uses_tool_warm:
                                self._placement_basis = 'capacity'
                            tier = SnapshotTier.COLD
                    root = (self.warm_snapshot_root if tier is SnapshotTier.WARM
                            else self.cold_snapshot_root)
                    if not root or self.sandbox_id is None:
                        raise RuntimeError(f"{tier.value.upper()} snapshot root is not configured")
                    path = (
                        f"{root.rstrip('/')}/{self.sandbox_id}/"
                        f"{self.role}-g{self._generation}.mem"
                    )
                    if tier is SnapshotTier.WARM:
                        self._warm_paths.add(path)
                    with self._transfer("checkpoint", stage_seconds), self._measure_stage(stage_seconds, "api_checkpoint_s"):
                        priority = (
                            self.managed_snapshot_store.foreground_checkpoint()
                            if self.managed_snapshot_store is not None
                            and hasattr(self.managed_snapshot_store, "foreground_checkpoint")
                            else nullcontext()
                        )
                        with priority:
                            pause_attempted = True
                            try:
                                manifest = self.client.pause_sandbox(
                                    self.sandbox, tier=tier.value,
                                    memory_snapshot_path=path, generation=self._generation,
                                    snapshot_mechanism=self.snapshot_mechanism,
                                )
                            except Exception as pause_error:
                                # CubeMaster 130400 at BeginPause means no pause
                                # was accepted.  Retry this idempotent begin once,
                                # but only after the exact sandbox still reports
                                # Running.  Reuse the generation and path so no
                                # WARM reservation or lineage generation is lost.
                                try:
                                    retry_state = self.client.get_sandbox_state(self.sandbox)
                                except Exception:
                                    retry_state = None
                                if not (
                                    self._is_pause_begin_connection_error(pause_error)
                                    and retry_state == "running"
                                ):
                                    raise
                                stage_seconds["pause_begin_retry_count"] = 1.0
                                manifest = self.client.pause_sandbox(
                                    self.sandbox, tier=tier.value,
                                    memory_snapshot_path=path, generation=self._generation,
                                    snapshot_mechanism=self.snapshot_mechanism,
                                )
                            pause_completed = True
                    manifest = self._annotate_snapshot_lineage(
                        manifest, key=key, parent=lineage_parent, tier=tier,
                    )
                    manifest = self._commit_managed_snapshot(manifest, path)
                    if self.uses_tool_warm:
                        manifest['placement_basis'] = self._placement_basis
                    if self.snapshot_compression == "zstd-page":
                        from .snapshot_compression import (
                            apply_compression_accounting,
                            compress_snapshot,
                        )
                        native_manifest = dict(manifest)
                        with self._measure_stage(stage_seconds, "snapshot_compress_s"):
                            compression_before = self._observe_physical()
                            compression = compress_snapshot(
                                path, binary=self.snapshot_compression_binary,
                                native_snapshot_metrics=native_manifest,
                                **({
                                    "reusable_manifest": self._compression_reuse_manifest,
                                } if self._compression_reuse_manifest else {}),
                            )
                            if compression.get("reuse_manifest_consumed"):
                                self._compression_reuse_manifest = None
                            compression_after = self._observe_physical()
                        manifest = {
                            **apply_compression_accounting(native_manifest, compression),
                            "compression": compression,
                            "compression_host_memory_before": compression_before,
                            "compression_host_memory_after": compression_after,
                        }
                    if tier is SnapshotTier.WARM:
                        self.snapshot_pool.commit(
                            key, path=path,
                            logical_bytes=int(manifest["logical_bytes"]),
                            allocated_bytes=int(manifest["allocated_bytes"]),
                            transferred_bytes=(
                                int(manifest["transferred_bytes"])
                                if manifest["transferred_bytes"] is not None else None
                            ),
                            spiller=(self._spill_to_cold if self.snapshot_storage != "warm-only" else None),
                            replaces=predecessor,
                            template_id=self.template,
                            shared_base_identity=manifest.get("external_base_identity"),
                            shared_base_allocated_bytes=int(
                                manifest.get("external_base_allocated_bytes") or 0
                            ),
                            private_delta_bytes=int(
                                manifest.get("private_delta_bytes") or manifest["allocated_bytes"]
                            ),
                            dependency_count=int(manifest.get("dependency_count") or 0),
                            expected_reuse_probability=self.snapshot_reuse_probability,
                            retention_value_seconds=self._retention_value_seconds(
                                int(manifest["logical_bytes"])
                            ),
                            next_use_monotonic_s=self._snapshot_next_use_monotonic_s,
                            next_use_expires_at=self._snapshot_next_use_expires_at,
                            next_use_revision=self._snapshot_next_use_revision,
                            **self._pool_allocation_fields(manifest),
                            **self._pool_lineage_fields(manifest),
                        )
                        self._pending_snapshot_keys.discard(key)
                    elif self.snapshot_pool is not None:
                        if predecessor is not None:
                            self._verify_warm_files_removed()
                        self.snapshot_pool.commit_cold_dependencies(
                            self._pool_lineage_fields(manifest)['managed_warm_layers'],
                            replaces=predecessor,
                        )
                    self._snapshot_key = key
                    self._snapshot_parent_key = lineage_parent
                    self._replica_memory_path = path
                    self._snapshot_tier = tier
                    self._tier = tier
                self._state = SandboxState.SWAPPED
                self._release_page_reclaim_files()
                if self.snapshot_page_controller is not None:
                    self.snapshot_page_controller.release_vm(self)
                if tier is SnapshotTier.WARM and self.snapshot_pool is not None:
                    # Close the commit/state-publication race with a concurrent
                    # GPU deadline update that deliberately skipped the pool.
                    self.snapshot_pool.update_next_use(
                        key, self._snapshot_next_use_monotonic_s,
                        self._snapshot_next_use_revision,
                        expires_at=self._snapshot_next_use_expires_at,
                    )
                if self.numa_borrower is not None and self.sandbox_id is not None:
                    # Native pause destroys the VM and returns its pooled
                    # cgroup. Settle accounting without migrating a reused leaf.
                    self.numa_borrower.checkpoint_destroyed(self.sandbox_id)
                if self.uses_tool_warm:
                    self._tool_paused_at = time.monotonic()
                return self._record("checkpoint", before, self._state,
                                    started_wall, started_mono,
                                    host_memory_before=host_memory_before,
                                    tier_from=SnapshotTier.LOCAL.value,
                                    stage_seconds=stage_seconds,
                                    tier_to=tier.value if tier is not None else None,
                                    snapshot_generation=key.generation if key is not None else None,
                                    snapshot_path=manifest.get("memory_snapshot_path") if manifest else None,
                                    snapshot_metrics=manifest)
            except Exception as exc:
                if key is not None and self.snapshot_pool is not None and not pause_attempted:
                    self.snapshot_pool.abort(key)
                    self._pending_snapshot_keys.discard(key)
                # A pause can commit remotely and then fail while returning or
                # validating its manifest. Do not admit commands to a VM whose
                # actual state is paused or cannot be determined.
                remote_state = None
                if pause_attempted and self.sandbox_id is not None:
                    try:
                        remote_state = self.client.get_sandbox_state(self.sandbox)
                    except Exception:
                        pass
                incomplete_pause = self._is_pause_incomplete_error(exc)
                if pause_attempted and not pause_completed and incomplete_pause:
                    # A timeout does not cancel native snapshot IO. Keep the
                    # lifecycle lock/reservation and wait for this operation;
                    # never issue another Pause or admit work to a running-looking
                    # VM while the first checkpoint may still be writing.
                    deadline = time.monotonic() + self.client.restore_retry_deadline_s
                    with self._measure_stage(stage_seconds, "pause_reconcile_wait_s"):
                        while remote_state != "paused" and time.monotonic() < deadline:
                            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
                            try:
                                remote_state = self.client.get_sandbox_state(self.sandbox)
                            except Exception:
                                remote_state = None
                # Cube can finish PauseToSnapshot and lose or time out the
                # control response under a large lifecycle wave.  The paused
                # state plus Cube's complete native snapshot metadata are the
                # authoritative completion evidence; publish that generation
                # instead of stranding the VM in UNKNOWN and leaking its WARM
                # reservation.  Never use this path for a transfer-slot wait
                # or for a failure after the manifest was already returned.
                if (
                    pause_attempted and not pause_completed
                    and (
                        self._pause_application_code(exc) in {None, 130595}
                        or incomplete_pause
                        or self._is_pause_already_committed_error(exc)
                    )
                    and remote_state == "paused"
                    and key is not None and tier is not None and path is not None
                ):
                    try:
                        from .snapshot import read_snapshot_metadata
                        manifest = {
                            "memory_snapshot_path": path,
                            "generation": key.generation,
                            "tier": tier.value,
                            **read_snapshot_metadata(
                                path,
                                require_lineage=self.snapshot_mechanism == "incremental-cow",
                            ),
                            "control_response_reconciled": True,
                        }
                        manifest.setdefault("transferred_bytes", None)
                        manifest = self._annotate_snapshot_lineage(
                            manifest, key=key, parent=lineage_parent, tier=tier,
                        )
                        manifest = self._commit_managed_snapshot(manifest, path)
                        if self.snapshot_compression == "zstd-page":
                            from .snapshot_compression import (
                                apply_compression_accounting,
                                compress_snapshot,
                            )
                            native_manifest = dict(manifest)
                            with self._measure_stage(stage_seconds, "snapshot_compress_s"):
                                compression_before = self._observe_physical()
                                compression = compress_snapshot(
                                    path, binary=self.snapshot_compression_binary,
                                    native_snapshot_metrics=native_manifest,
                                    **({
                                        "reusable_manifest": self._compression_reuse_manifest,
                                    } if self._compression_reuse_manifest else {}),
                                )
                                if compression.get("reuse_manifest_consumed"):
                                    self._compression_reuse_manifest = None
                                compression_after = self._observe_physical()
                            manifest = {
                                **apply_compression_accounting(native_manifest, compression),
                                "compression": compression,
                                "compression_host_memory_before": compression_before,
                                "compression_host_memory_after": compression_after,
                            }
                        if tier is SnapshotTier.WARM:
                            if self.snapshot_pool is None:
                                raise RuntimeError("WARM snapshot accounting is not configured")
                            self.snapshot_pool.commit(
                                key, path=path,
                                logical_bytes=int(manifest["logical_bytes"]),
                                allocated_bytes=int(manifest["allocated_bytes"]),
                                transferred_bytes=(
                                    int(manifest["transferred_bytes"])
                                    if manifest["transferred_bytes"] is not None else None
                                ),
                                spiller=(self._spill_to_cold if self.snapshot_storage != "warm-only" else None),
                                replaces=predecessor,
                                template_id=self.template,
                                shared_base_identity=manifest.get("external_base_identity"),
                                shared_base_allocated_bytes=int(
                                    manifest.get("external_base_allocated_bytes") or 0
                                ),
                                private_delta_bytes=int(
                                    manifest.get("private_delta_bytes") or manifest["allocated_bytes"]
                                ),
                                dependency_count=int(manifest.get("dependency_count") or 0),
                                expected_reuse_probability=self.snapshot_reuse_probability,
                                retention_value_seconds=self._retention_value_seconds(
                                    int(manifest["logical_bytes"])
                                ),
                                next_use_monotonic_s=self._snapshot_next_use_monotonic_s,
                                next_use_expires_at=self._snapshot_next_use_expires_at,
                                next_use_revision=self._snapshot_next_use_revision,
                                **self._pool_allocation_fields(manifest),
                                **self._pool_lineage_fields(manifest),
                            )
                            self._pending_snapshot_keys.discard(key)
                        elif self.snapshot_pool is not None:
                            if predecessor is not None:
                                self._verify_warm_files_removed()
                            self.snapshot_pool.commit_cold_dependencies(
                                self._pool_lineage_fields(manifest)['managed_warm_layers'],
                                replaces=predecessor,
                            )
                        self._snapshot_key = key
                        self._snapshot_parent_key = lineage_parent
                        self._snapshot_tier = tier
                        self._tier = tier
                        self._state = SandboxState.SWAPPED
                        self._release_page_reclaim_files()
                        if tier is SnapshotTier.WARM and self.snapshot_pool is not None:
                            self.snapshot_pool.update_next_use(
                                key, self._snapshot_next_use_monotonic_s,
                                self._snapshot_next_use_revision,
                                expires_at=self._snapshot_next_use_expires_at,
                            )
                        if (
                            self.numa_borrower is not None
                            and self.sandbox_id is not None
                        ):
                            self.numa_borrower.checkpoint_destroyed(self.sandbox_id)
                        return self._record(
                            "checkpoint", before, self._state,
                            started_wall, started_mono,
                            host_memory_before=host_memory_before,
                            tier_from=SnapshotTier.LOCAL.value,
                            tier_to=tier.value,
                            snapshot_generation=key.generation,
                            snapshot_path=path,
                            snapshot_metrics=manifest,
                            stage_seconds=stage_seconds,
                        )
                    except Exception:
                        # If either half of the proof is absent, retain the
                        # original failure and the conservative UNKNOWN state.
                        pass
                if (
                    self._is_pause_begin_connection_error(exc)
                    and remote_state == "running"
                    and key is not None
                ):
                    if self.snapshot_pool is not None:
                        self.snapshot_pool.abort(key)
                    self._pending_snapshot_keys.discard(key)
                    if path is not None:
                        self._warm_paths.discard(path)
                    self._generation -= 1
                self._state = (before if not pause_attempted or (remote_state == "running" and not incomplete_pause)
                               else SandboxState.UNKNOWN)
                self._record(
                    "checkpoint", before, self._state, started_wall, started_mono,
                    status="error", error_type=type(exc).__name__,
                    host_memory_before=host_memory_before,
                    stage_seconds=stage_seconds,
                )
                raise

    def _retention_value_seconds(self, state_bytes: int) -> float:
        """Expected restore-time saving for logical VM state.

        WARM capacity is charged by private allocated bytes, while restore cost
        is calibrated per GiB of logical guest state. Keeping those quantities
        separate lets value density reward a small Delta that avoids restoring
        a much larger self-contained COLD Base.
        """
        if (
            self.snapshot_reuse_probability is None
            or self.warm_restore_seconds_per_gib is None
            or self.cold_restore_seconds_per_gib is None
        ):
            return 0.0
        saved_per_gib = max(
            0.0,
            self.cold_restore_seconds_per_gib - self.warm_restore_seconds_per_gib,
        )
        return (
            self.snapshot_reuse_probability * saved_per_gib
            * state_bytes / 1024**3
        )

    def _lineage_snapshot_id(self, key: SnapshotKey | None) -> str | None:
        if key is None:
            return None
        return "/".join((
            self.ownership.run_id,
            self.ownership.attempt_id,
            key.session_id,
            key.role,
            f"g{key.generation}",
        ))

    def _lineage_path_tier(self, path: str | None) -> str:
        if not path:
            return "template"
        candidate = Path(path).resolve()
        for tier, root in (
            (SnapshotTier.WARM, self.warm_snapshot_root),
            (SnapshotTier.COLD, self.cold_snapshot_root),
        ):
            if root and candidate.is_relative_to(Path(root).resolve()):
                return tier.value
        return "external"

    def _annotate_snapshot_lineage(
        self, manifest: Mapping[str, Any], *, key: SnapshotKey,
        parent: SnapshotKey | None, tier: SnapshotTier,
    ) -> dict[str, Any]:
        """Add compact DAG identity without reading RAM or persisting another file."""
        result = dict(manifest)
        result["lineage_snapshot_id"] = self._lineage_snapshot_id(key)
        result["lineage_parent_snapshot_id"] = self._lineage_snapshot_id(parent)
        external = {
            int(item["layer_index"]): item.get("path")
            for item in result.get("external_layer_allocations") or []
            if isinstance(item, Mapping) and type(item.get("layer_index")) is int
        }
        layer_map = []
        for item in result.get("lineage_layer_map") or []:
            if not isinstance(item, Mapping):
                continue
            layer = dict(item)
            index = layer.get("layer_index")
            layer["tier"] = (
                "template" if layer.get("path_kind") == "template_external"
                else self._lineage_path_tier(external.get(index))
                if layer.get("external") else tier.value
            )
            layer_map.append(layer)
        if layer_map:
            result["lineage_layer_map"] = layer_map
        return result

    def _release_peer_retired_warm_paths(self) -> None:
        import shutil
        for retired in self._peer_retired_warm_paths:
            if not self.warm_snapshot_root or not Path(retired).resolve().is_relative_to(Path(self.warm_snapshot_root).resolve()):
                raise LifecycleError("retired WARM snapshot escaped managed root")
            for suffix in ("", ".lineage.json", ".metrics.json", ".zstd-pages.json"):
                Path(retired + suffix).unlink(missing_ok=True)
            for suffix in (".layers", ".zstd-pages"):
                if Path(retired + suffix).exists():
                    shutil.rmtree(retired + suffix)
        self._peer_retired_warm_paths.clear()

    def _pool_lineage_fields(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        from .snapshot import _allocated_bytes
        owned_files = {}
        for item in manifest.get('layer_allocations') or []:
            if item.get('external') or not item.get('path'):
                continue
            path = Path(item['path'])
            if path.exists():  # exclusively owned compressed layers have no raw file
                stat = path.stat()
                owned_files[f'{stat.st_dev}:{stat.st_ino}'] = (
                    str(path), _allocated_bytes(path, stat),
                )
        return {
            'owned_layer_identities': tuple(owned_files),
            'owned_layer_files': owned_files,
            'managed_warm_layers': tuple(
                item for item in manifest.get('external_layer_allocations') or []
                if item.get('managed') and self._lineage_path_tier(item.get('path')) == 'warm'
            ),
        }

    @staticmethod
    def _owned_materialization_headroom(
        manifest: Mapping[str, Any],
        owned_layer_files: Mapping[str, tuple[str, int]] | None = None,
    ) -> int:
        """Remaining physical allocation, summed independently per owned layer."""
        seen = set()
        headroom = 0
        found = False
        for item in manifest.get("lineage_layer_map") or []:
            if item.get("external"):
                continue
            identity = item.get("identity")
            if not identity or identity in seen:
                continue
            seen.add(identity)
            found = True
            allocated = int(item.get("allocated_bytes") or 0)
            if owned_layer_files and identity in owned_layer_files:
                allocated = int(owned_layer_files[identity][1])
            headroom += max(0, int(item.get("range_bytes") or 0) - allocated)
        if found:
            return headroom
        # Non-lineage and older test fixtures have only aggregate accounting.
        return max(
            0,
            int(manifest.get("owned_logical_bytes") or 0)
            - int(manifest.get("owned_allocated_bytes") or 0),
        )

    def _finish_pool_expansion(
        self, key: SnapshotKey, manifest: Mapping[str, Any],
    ) -> SnapshotManifest:
        """Commit one current, internally consistent physical observation."""
        if self.snapshot_pool is None:
            raise RuntimeError("snapshot pool is unavailable")
        lineage = self._pool_lineage_fields(manifest)
        owned_files = lineage["owned_layer_files"]
        current_owned = sum(value[1] for value in owned_files.values())
        recorded_owned = int(manifest.get("owned_allocated_bytes") or 0)
        current_raw = max(
            0,
            int(manifest["allocated_bytes"]) + current_owned - recorded_owned,
        )
        return self.snapshot_pool.finish_expansion(
            key, current_raw,
            runtime_reserve_bytes=self._owned_materialization_headroom(
                manifest, owned_files,
            ),
            owned_allocated_bytes=current_owned,
            owned_layer_files=owned_files,
        )

    @staticmethod
    def _pool_allocation_fields(manifest: Mapping[str, Any]) -> dict[str, Any]:
        compression = manifest.get("compression")
        if not isinstance(compression, Mapping):
            return {
                "compressed_allocated_bytes": 0,
                "raw_allocated_bytes": int(manifest["allocated_bytes"]),
                "expansion_allocated_bytes": 0,
                "owned_materialization_headroom_bytes": (
                    CubeSandboxLifecycle._owned_materialization_headroom(manifest)
                ),
                "owned_logical_bytes": int(manifest.get("owned_logical_bytes") or 0),
                "owned_allocated_bytes": int(manifest.get("owned_allocated_bytes") or 0),
                "expanded": True,
            }
        return {
            "compressed_allocated_bytes": int(manifest["allocated_bytes"]),
            "raw_allocated_bytes": int(
                manifest.get("raw_allocated_bytes") or manifest["allocated_bytes"]
            ),
            "expansion_allocated_bytes": int(
                compression.get("decompression_allocated_bytes")
                or compression.get("baseline_allocated_bytes") or 0
            ),
            "owned_materialization_headroom_bytes": (
                CubeSandboxLifecycle._owned_materialization_headroom(manifest)
            ),
            "owned_logical_bytes": int(manifest.get("owned_logical_bytes") or 0),
            "owned_allocated_bytes": int(manifest.get("owned_allocated_bytes") or 0),
            "expanded": False,
        }

    @staticmethod
    def _promotion_reservation_bytes(manifest: Mapping[str, Any]) -> int:
        """Return the physical WARM allocation after decompression and relocation."""
        reservation = int(
            manifest.get("raw_allocated_bytes") or manifest["allocated_bytes"]
        )
        compression = manifest.get("compression")
        if not isinstance(compression, Mapping):
            return reservation
        decompressed = int(
            compression.get("decompression_allocated_bytes") or 0
        )
        compressed = int(compression.get("compressed_allocated_bytes") or 0)
        if decompressed > 0 and compressed > 0:
            # raw_allocated_bytes describes the allocation which existed when
            # this generation was compressed. Reused parent containers can
            # decode to a larger retained allocation, so derive the post-
            # decompression representation from the current COLD accounting.
            reservation = max(
                reservation,
                int(manifest["allocated_bytes"]) - compressed + decompressed,
            )
        # Relocation copies the effective owned ranges into a new filesystem.
        # Sparse COLD layers can therefore consume up to their logical range
        # coverage in WARM even after decompression itself preserved holes.
        reservation += CubeSandboxLifecycle._owned_materialization_headroom(manifest)
        return reservation

    def _spill_to_cold(self, manifest: SnapshotManifest, *, compress_cold: bool = True) -> None:
        cold_ready = None
        cold_generation = None
        with self._lock:
            if (self._state is not SandboxState.SWAPPED or self.sandbox is None or
                    self._snapshot_key != manifest.key or self._tier is not SnapshotTier.WARM):
                raise LifecycleError(
                    "WARM spill target is not the authoritative swapped generation"
                )
            if not self.cold_snapshot_root or self.sandbox_id is None:
                raise RuntimeError("COLD snapshot root is not configured")
            destination = (
                f"{self.cold_snapshot_root.rstrip('/')}/{self.sandbox_id}/"
                f"{self.role}-g{manifest.key.generation}.mem"
            )
            before = self._state
            started_wall, started_mono = time.time(), time.monotonic()
            host_memory_before = self._observe_physical()
            spill_snapshot_metrics = None
            try:
                if self.snapshot_compression == "zstd-page":
                    from .snapshot import read_snapshot_metadata
                    if manifest.expanded:
                        raw_metrics = read_snapshot_metadata(
                            manifest.path,
                            require_lineage=self.snapshot_mechanism == "incremental-cow",
                        )
                        if self.snapshot_pool is not None:
                            self.snapshot_pool.validate_expanded(
                                manifest.key, int(raw_metrics["allocated_bytes"]),
                            )
                    # Native relocation decodes compressed owned layers on
                    # COLD. Expanding the victim on full WARM would require the
                    # very capacity this spill is supposed to reclaim.
                with self._transfer("spill"):
                    self.client.relocate_snapshot(
                        self.sandbox, tier=SnapshotTier.COLD.value,
                        memory_snapshot_path=destination,
                        generation=manifest.key.generation,
                        **({"storage_domain": self.storage_domain} if self.storage_domain else {}),
                    )
                if self.snapshot_compression == "zstd-page":
                    from .snapshot import read_snapshot_metadata
                    from .snapshot_compression import compress_snapshot, remove_compressed_snapshot
                    remove_compressed_snapshot(manifest.path)
                    native_metrics = read_snapshot_metadata(
                        destination,
                        require_lineage=self.snapshot_mechanism == "incremental-cow",
                    )
                    annotated_metrics = self._annotate_snapshot_lineage(
                        native_metrics, key=manifest.key,
                        parent=self._snapshot_parent_key,
                        tier=SnapshotTier.COLD,
                    )
                    spill_snapshot_metrics = annotated_metrics
                    if compress_cold:
                        spill_snapshot_metrics = {**annotated_metrics, "compression": compress_snapshot(
                            destination, binary=self.snapshot_compression_binary,
                            native_snapshot_metrics=annotated_metrics,
                        )}
                self._release_peer_retired_warm_paths()
                self._verify_warm_files_removed()
                self._tier = SnapshotTier.COLD
                self._snapshot_tier = SnapshotTier.COLD
                self._replica_memory_path = destination
                self._record(
                    "spill", before, before, started_wall, started_mono,
                    host_memory_before=host_memory_before,
                    tier_from=SnapshotTier.WARM.value,
                    tier_to=SnapshotTier.COLD.value,
                    snapshot_generation=manifest.key.generation,
                    snapshot_path=destination,
                    snapshot_metrics=spill_snapshot_metrics,
                )
                cold_ready = self._snapshot_cold_ready
                cold_generation = manifest.key.generation
            except Exception as exc:
                self._record(
                    "spill", before, before, started_wall, started_mono,
                    status="error", error_type=type(exc).__name__,
                    host_memory_before=host_memory_before,
                    tier_from=SnapshotTier.WARM.value,
                    tier_to=SnapshotTier.COLD.value,
                    snapshot_generation=manifest.key.generation,
                    snapshot_path=destination,
                )
                raise
        # The callback only submits bounded background work.  Invoke it after
        # releasing the lifecycle lock so restore and cleanup never wait for
        # the session/controller lock.
        if cold_ready is not None and cold_generation is not None:
            cold_ready(cold_generation)

    pause_and_evict = checkpoint_and_evict

    def _release_page_reclaim_files(self) -> None:
        # Only after native checkpoint/kill destroyed all mappings. Selected
        # pages were marked dirty and are now contained in the new snapshot.
        for path in self._page_reclaim_files:
            path.unlink(missing_ok=True)
        self._page_reclaim_files.clear()

    def reclaim_idle_pages(self, spec) -> dict:
        """Caller must hold the policy's idle pair fence through this operation."""
        from clawbox.experiments.page_reclaim import invoke
        import uuid
        with self._snapshot_access():
            if self._state is not SandboxState.RUNNING or not self.sandbox_id:
                raise LifecycleError('private page reclaim requires a resident idle VM')
            if not self.cold_snapshot_root or self.snapshot_mechanism != 'incremental-cow':
                raise LifecycleError('private page reclaim requires COLD backing and incremental-cow')
            directory = Path(self.cold_snapshot_root)/self.sandbox_id
            directory.mkdir(parents=True, exist_ok=True)
            path = directory/f'{self.role}-pages-{uuid.uuid4().hex}.mem'
            self._page_reclaim_files.extend([path, path.with_suffix('.rebase.json')])
            before = self._state
            started_wall, started_mono = time.time(), time.monotonic()
            self._state = SandboxState.CHECKPOINTING
            try:
                result = invoke(self.sandbox_id, dict(data_path=str(path.resolve()),
                    max_bytes=spec.max_mib * 1024**2, min_run_bytes=spec.min_run_kib * 1024))
                self._state = SandboxState.RUNNING
                self._record('page_reclaim', before, self._state, started_wall, started_mono,
                             snapshot_metrics=result)
                return result
            except Exception as exc:
                self._state = SandboxState.UNKNOWN
                self._record('page_reclaim', before, self._state, started_wall, started_mono,
                             status='error', error_type=type(exc).__name__)
                raise

    @contextmanager
    def _snapshot_access(self):
        # Do not hold this lifecycle's lock while waiting for an in-flight
        # spill: its callback acquires the same lock to publish COLD state.
        while True:
            with self._lock:
                key, pool = self._snapshot_key, self.snapshot_pool
            guard = pool.consume_guard(key) if key is not None and pool else nullcontext()
            with guard, self._lock:
                if key != self._snapshot_key:
                    continue
                yield
                return

    def export_paused_generation(self) -> dict:
        from .peer_replica import export_snapshot
        with self._lock:
            if self._state is not SandboxState.SWAPPED:
                raise LifecycleError("peer export requires a definitively SWAPPED sandbox")
            if not self.storage_domain or not self.storage_domain_root or not self.peer_control_socket:
                raise LifecycleError("peer storage domain/control socket is not configured")
            root = self.warm_snapshot_root if self._snapshot_tier is SnapshotTier.WARM else self.cold_snapshot_root
            path = self._replica_memory_path or f"{root.rstrip('/')}/{self.sandbox_id}/{self.role}-g{self._generation}.mem"
            return export_snapshot(self.peer_control_socket, storage_domain=self.storage_domain,
                                   domain_root=self.storage_domain_root, memory_path=path,
                                   shared_dram_root=self.warm_snapshot_root)

    def bind_replica(self, ready: dict) -> dict:
        from .peer_replica import import_replica
        with self._lock:
            if self._state is not SandboxState.SWAPPED:
                raise LifecycleError("peer binding requires a definitively SWAPPED sandbox")
            if not self.peer_control_socket:
                raise LifecycleError("peer control socket is not configured")
            target = ready["storage_domain"]
            # The package lives below <domain>/.clawbox-peer/replicas/<id>.
            package = Path(ready["target_root"])
            domain_root = package.parents[2]
            result = import_replica(self.peer_control_socket, ready, str(domain_root),
                                    compression_binary=self.snapshot_compression_binary)
            if self._snapshot_tier is SnapshotTier.WARM and self._snapshot_key is not None and self.snapshot_pool:
                old_path = self.snapshot_pool.manifest(self._snapshot_key).path
                if old_path != result["memory_path"]:
                    self.snapshot_pool.rebind_path(self._snapshot_key, expected_path=old_path,
                                                   path=result["memory_path"])
                    self._warm_paths.discard(old_path)
                    self._warm_paths.add(result["memory_path"])
                    self._peer_retired_warm_paths.add(old_path)
                    # A Tool can move A->B->A while remaining paused. Reusing
                    # its original A replica makes that path authoritative again.
                    self._peer_retired_warm_paths.discard(result["memory_path"])
            self.storage_domain = target
            self.storage_domain_root = str(domain_root)
            self._replica_memory_path = result["memory_path"]
            return result

    def prepare_snapshot_pages(
        self, *, controller: Any, cancel: Any,
        context: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Expand a COLD snapshot and read selected ranges before restore.

        This method never changes the lifecycle state or native lineage.  The
        normal restore path takes the same snapshot lock and therefore either
        consumes a completed preparation or waits only for the currently
        running decompression/read chunk.
        """
        started_mono = time.monotonic()
        with self._snapshot_access():
            if self._state is not SandboxState.SWAPPED:
                return {
                    "status": "skipped",
                    "reason": f"lifecycle_{self._state.value}",
                }
            expected = context.get("expected_generation")
            if expected is not None and expected != self._generation:
                return {"status": "skipped", "reason": "snapshot_generation_changed"}
            if self._snapshot_tier is not SnapshotTier.COLD:
                # WARM expansion consumes accounted tmpfs capacity.  The P1
                # experiment targets the dominant COLD path and leaves WARM
                # accounting/retention unchanged.
                return {
                    "status": "skipped",
                    "reason": "warm_snapshot",
                    "snapshot_generation": self._generation,
                    "snapshot_tier": self._snapshot_tier.value,
                }
            if self._snapshot_key is None or not self.cold_snapshot_root:
                return {"status": "skipped", "reason": "snapshot_identity_unavailable"}
            snapshot = Path(self._replica_memory_path or (
                f"{self.cold_snapshot_root.rstrip('/')}/{self.sandbox_id}/"
                f"{self.role}-g{self._snapshot_key.generation}.mem"
            ))
            if cancel.is_set():
                return {
                    "status": "cancelled",
                    "reason": "demand_restore_before_expansion",
                    "snapshot_generation": self._generation,
                    "snapshot_tier": self._snapshot_tier.value,
                }
            decompression = None
            decompression_wall_started = time.monotonic()
            if self.snapshot_compression == "zstd-page":
                from .snapshot_compression import compression_manifest
                manifest = compression_manifest(snapshot)
                if manifest.exists():
                    import json
                    compressed = json.loads(manifest.read_text(encoding="utf-8"))
                    metrics = compressed.get("metrics")
                    expansion_bytes = (
                        metrics.get("decompression_allocated_bytes")
                        if isinstance(metrics, dict) else None
                    )
                    if type(expansion_bytes) is not int or expansion_bytes < 0:
                        raise ValueError(f"missing decompression_allocated_bytes in {manifest}")
                    if not controller.reserve_expansion(self, context["request_id"], expansion_bytes):
                        return {"status": "skipped", "reason": "expansion_budget",
                                "expansion_requested_bytes": expansion_bytes}
            decompression_cpu_started = time.thread_time()
            if self.snapshot_compression == "zstd-page":
                from .snapshot_compression import decompress_snapshot
                decompression = decompress_snapshot(
                    snapshot,
                    binary=self.snapshot_compression_binary,
                    retain_for_reuse=self.snapshot_mechanism == "incremental-cow",
                )
                if decompression and decompression.get("reuse_manifest_path"):
                    self._compression_reuse_manifest = str(
                        decompression["reuse_manifest_path"]
                    )
            expansion_wall = time.monotonic() - decompression_wall_started
            expansion_cpu = time.thread_time() - decompression_cpu_started
            base = {
                "snapshot_generation": self._generation,
                "snapshot_tier": self._snapshot_tier.value,
                "snapshot_path": str(snapshot),
                "expansion_performed": decompression is not None,
                "expansion_wall_seconds": expansion_wall,
                "expansion_thread_cpu_seconds": expansion_cpu,
                "expansion_metrics": decompression,
            }
            if cancel.is_set():
                return {
                    **base,
                    "status": "cancelled",
                    "reason": "demand_restore_after_expansion",
                    "prepare_service_seconds": time.monotonic() - started_mono,
                }
            if controller.cache is not None:
                self._cache_snapshot = snapshot
            prefetch = controller.prefetch_snapshot(snapshot, self.role, cancel, vm=self)
            return {
                **base,
                **prefetch,
                "status": "cancelled" if prefetch["cancelled_for_demand"] else prefetch.get("status", "ok"),
                "reason": (
                    "demand_restore_during_prefetch"
                    if prefetch["cancelled_for_demand"] else prefetch.get("reason", "prepared")
                ),
                "prepare_service_seconds": time.monotonic() - started_mono,
            }

    def _promote_cold_snapshot_if_fit(self) -> None:
        """Move a complete COLD lineage to WARM only when free space fits it.

        Promotion is deliberately non-evicting: restore must not displace a
        different WARM snapshot. The ordinary restore path runs afterward and
        pins/retains the newly committed WARM generation.
        """
        if self.restore_promotion != "if_fit":
            return
        with self._lock:
            if (
                self._state is not SandboxState.SWAPPED
                or self._snapshot_tier is not SnapshotTier.COLD
                or self._snapshot_key is None
            ):
                return
            key = self._snapshot_key
            before = self._state
            started_wall, started_mono = time.time(), time.monotonic()
            stage_seconds: dict[str, float] = _StageSeconds()
            host_memory_before = self._observe_physical()
            if (
                self.snapshot_pool is None
                or self.snapshot_reservation_bytes is None
                or not self.warm_snapshot_root
                or not self.cold_snapshot_root
                or self.sandbox_id is None
            ):
                self._record(
                    "promote", before, before, started_wall, started_mono,
                    status="skipped", host_memory_before=host_memory_before,
                    tier_from=SnapshotTier.COLD.value,
                    tier_to=SnapshotTier.COLD.value,
                    snapshot_generation=key.generation,
                    snapshot_metrics={
                        "outcome": "skipped",
                        "reason": "warm_promotion_not_configured",
                    },
                )
                return

            source = self._replica_memory_path or (
                f"{self.cold_snapshot_root.rstrip('/')}/{self.sandbox_id}/"
                f"{self.role}-g{key.generation}.mem"
            )
            destination = (
                f"{self.warm_snapshot_root.rstrip('/')}/{self.sandbox_id}/"
                f"{self.role}-g{key.generation}.mem"
            )
            from .snapshot import read_snapshot_metadata
            with self._measure_stage(stage_seconds, "snapshot_promotion_metadata_s"):
                source_metrics = read_snapshot_metadata(
                    source,
                    require_lineage=self.snapshot_mechanism == "incremental-cow",
                )
            # COLD generations may contain a complete multi-generation lineage.
            # Promotion moves its post-decompression representation, which can
            # exceed both one new delta and the allocation recorded before a
            # reused compressed parent was decoded.
            promotion_reservation_bytes = self._promotion_reservation_bytes(
                source_metrics
            )
            try:
                with self._measure_stage(stage_seconds, "snapshot_promotion_reserve_s"):
                    self.snapshot_pool.reserve_without_spill(
                        key, promotion_reservation_bytes,
                    )
            except WarmCapacityError:
                self._record(
                    "promote", before, before, started_wall, started_mono,
                    status="skipped", host_memory_before=host_memory_before,
                    stage_seconds=stage_seconds,
                    tier_from=SnapshotTier.COLD.value,
                    tier_to=SnapshotTier.COLD.value,
                    snapshot_generation=key.generation,
                    snapshot_metrics={
                        "outcome": "skipped",
                        "reason": "insufficient_free_warm_capacity",
                        "reservation_bytes": promotion_reservation_bytes,
                    },
                )
                return
            relocated = False
            committed = False
            promotion_metrics: dict[str, Any] = {
                "outcome": "promoted",
                "source_path": source,
                "reservation_bytes": promotion_reservation_bytes,
            }
            try:
                if self.snapshot_compression == "zstd-page":
                    from .snapshot_compression import decompress_snapshot
                    with self._measure_stage(stage_seconds, "snapshot_promotion_decompress_s"):
                        decompression = decompress_snapshot(
                            source, binary=self.snapshot_compression_binary,
                        )
                    promotion_metrics["decompression"] = decompression
                    if decompression and decompression.get("reuse_manifest_path"):
                        self._compression_reuse_manifest = str(
                            decompression["reuse_manifest_path"]
                        )
                with self._transfer("promote", stage_seconds), self._measure_stage(
                    stage_seconds, "api_promote_s",
                ):
                    relocation = self.client.relocate_snapshot(
                        self.sandbox, tier=SnapshotTier.WARM.value,
                        memory_snapshot_path=destination,
                        generation=key.generation,
                        **({"storage_domain": self.storage_domain} if self.storage_domain else {}),
                    )
                relocated = True
                with self._measure_stage(stage_seconds, "snapshot_promotion_metadata_s"):
                    native_metrics = read_snapshot_metadata(
                        destination,
                        require_lineage=self.snapshot_mechanism == "incremental-cow",
                    )
                promoted = self._annotate_snapshot_lineage(
                    native_metrics, key=key, parent=self._snapshot_parent_key,
                    tier=SnapshotTier.WARM,
                )
                promotion_metrics.update({
                    "relocation": dict(relocation),
                    "snapshot": promoted,
                })
                self.snapshot_pool.commit(
                    key, path=destination,
                    logical_bytes=int(promoted["logical_bytes"]),
                    allocated_bytes=int(promoted["allocated_bytes"]),
                    transferred_bytes=(
                        int(promoted["transferred_bytes"])
                        if promoted.get("transferred_bytes") is not None else None
                    ),
                    spiller=self._spill_to_cold,
                    template_id=self.template,
                    shared_base_identity=promoted.get("external_base_identity"),
                    shared_base_allocated_bytes=int(
                        promoted.get("external_base_allocated_bytes") or 0
                    ),
                    private_delta_bytes=int(
                        promoted.get("private_delta_bytes")
                        or promoted["allocated_bytes"]
                    ),
                    dependency_count=int(promoted.get("dependency_count") or 0),
                    expected_reuse_probability=self.snapshot_reuse_probability,
                    retention_value_seconds=self._retention_value_seconds(
                        int(promoted["logical_bytes"])
                    ),
                    next_use_monotonic_s=self._snapshot_next_use_monotonic_s,
                    next_use_expires_at=self._snapshot_next_use_expires_at,
                    next_use_revision=self._snapshot_next_use_revision,
                    **self._pool_allocation_fields(promoted),
                    **self._pool_lineage_fields(promoted),
                )
                committed = True
                self._warm_paths.add(destination)
                self._replica_memory_path = destination
                self._snapshot_tier = SnapshotTier.WARM
                self._tier = SnapshotTier.WARM
                self.snapshot_pool.update_next_use(
                    key, self._snapshot_next_use_monotonic_s,
                    self._snapshot_next_use_revision,
                    expires_at=self._snapshot_next_use_expires_at,
                )
                self._record(
                    "promote", before, before, started_wall, started_mono,
                    host_memory_before=host_memory_before,
                    stage_seconds=stage_seconds,
                    tier_from=SnapshotTier.COLD.value,
                    tier_to=SnapshotTier.WARM.value,
                    snapshot_generation=key.generation,
                    snapshot_path=destination,
                    snapshot_metrics=promotion_metrics,
                )
            except Exception as exc:
                if not committed:
                    self.snapshot_pool.abort(key)
                if relocated and not committed:
                    # The native relocation may already be authoritative. Do
                    # not pretend the old COLD identity is still restorable.
                    self._state = SandboxState.UNKNOWN
                self._record(
                    "promote", before, self._state, started_wall, started_mono,
                    status="error", error_type=type(exc).__name__,
                    host_memory_before=host_memory_before,
                    stage_seconds=stage_seconds,
                    tier_from=SnapshotTier.COLD.value,
                    tier_to=SnapshotTier.WARM.value,
                    snapshot_generation=key.generation,
                    snapshot_path=destination,
                    snapshot_metrics={**promotion_metrics, "outcome": "failed"},
                )
                raise

    def restore(self, *, tool_profile_key=None) -> float:
        stage_seconds: dict[str, float] = _StageSeconds()
        preparation_start = None
        if self.managed_snapshot_store is not None:
            if hasattr(self.managed_snapshot_store, 'wait_lineage'):
                self.managed_snapshot_store.wait_lineage(
                    (self.ownership.session_id, self.role), cancel_if_queued=True,
                )
            self.managed_snapshot_store.check()
            if hasattr(self.managed_snapshot_store, 'tracker'):
                preparation_start = time.time(), time.monotonic()
                with self._measure_stage(stage_seconds, 'prefetch_plan_s'):
                    self.managed_snapshot_store.prefetch(
                        self, self.snapshot_hot_prefetch_bytes, tool_profile_key)
        self._promote_cold_snapshot_if_fit()
        with self._snapshot_access():
            if self.sandbox_id is None or self._state is not SandboxState.SWAPPED:
                raise LifecycleError("CubeSandbox is not swapped out")
            before = self._state
            started_wall, started_mono = preparation_start or (time.time(), time.monotonic())
            restore_snapshot_metrics = None
            storage_observations: dict[str, Any] = {}
            with self._measure_stage(stage_seconds, "physical_observation_before_s"):
                host_memory_before = self._observe_physical()
            resume_attempted = False
            try:
                expansion_reserved = False
                if (self.snapshot_compression == "zstd-page"
                        and self._snapshot_tier is SnapshotTier.WARM
                        and self._snapshot_key is not None
                        and self.snapshot_pool is not None
                        and self.snapshot_storage == "tiered"
                        and self.cold_snapshot_root):
                    manifest = self.snapshot_pool.manifest(self._snapshot_key)
                    if not manifest.expanded and manifest.expansion_allocated_bytes > 0:
                        try:
                            with self._measure_stage(stage_seconds, "snapshot_expansion_reserve_s"):
                                self.snapshot_pool.reserve_expansion_for_restore(
                                    self._snapshot_key,
                                    manifest.expansion_allocated_bytes
                                    + manifest.owned_materialization_headroom_bytes,
                                    timeout_s=0,
                                )
                            expansion_reserved = True
                        except WarmCapacityError as exc:
                            # Live lazy restores can retain every other WARM
                            # generation. Move this still-paused generation to
                            # COLD instead of failing its command after 120s.
                            # Native relocation decodes there without requiring
                            # extra WARM space; retire the charge only on success.
                            with self._measure_stage(stage_seconds, "snapshot_restore_spill_s"):
                                # Relocation already materializes raw COLD
                                # layers. Demand restore uses them immediately.
                                self._spill_to_cold(manifest, compress_cold=False)
                                self.snapshot_pool.remove(self._snapshot_key, consume_pinned=True)
                            storage_observations["warm_expansion_fallback"] = {
                                "reason": str(exc), "tier": SnapshotTier.COLD.value,
                            }
                self._state = SandboxState.RESTORING
                if self.prepare_cgroup is not None:
                    with self._measure_stage(stage_seconds, "prepare_cgroup_s"):
                        self.prepare_cgroup()
                if self.snapshot_compression == "zstd-page" and self._snapshot_key is not None:
                    from .snapshot import read_snapshot_metadata
                    from .snapshot_compression import decompress_snapshot
                    snapshot_root = (
                        self.warm_snapshot_root if self._snapshot_tier is SnapshotTier.WARM
                        else self.cold_snapshot_root
                    )
                    if not snapshot_root:
                        raise RuntimeError("compressed snapshot root is unavailable")
                    compressed_path = self._replica_memory_path or (
                        f"{snapshot_root.rstrip('/')}/{self.sandbox_id}/"
                        f"{self.role}-g{self._snapshot_key.generation}.mem"
                    )
                    pool_manifest = None
                    if (self._snapshot_tier is SnapshotTier.WARM
                            and self.snapshot_pool is not None):
                        pool_manifest = self.snapshot_pool.manifest(self._snapshot_key)
                    self._capture_storage(storage_observations, "before_expansion")
                    raw_metadata = None
                    decompression = None
                    reused_expanded = (
                        pool_manifest is not None and pool_manifest.expanded
                    )
                    if reused_expanded:
                        with self._measure_stage(
                            stage_seconds, "snapshot_expanded_validate_s",
                        ):
                            decompression_before = self._observe_physical()
                            raw_metadata = read_snapshot_metadata(
                                compressed_path,
                                require_lineage=self.snapshot_mechanism == "incremental-cow",
                            )
                            self.snapshot_pool.validate_expanded(
                                self._snapshot_key,
                                int(raw_metadata["allocated_bytes"]),
                            )
                            decompression_after = self._observe_physical()
                    else:
                        if (pool_manifest is not None
                                and pool_manifest.expansion_allocated_bytes > 0):
                            runtime_extra = (
                                pool_manifest.owned_materialization_headroom_bytes
                            )
                            if not expansion_reserved:
                                with self._measure_stage(
                                    stage_seconds, "snapshot_expansion_reserve_s",
                                ):
                                    self.snapshot_pool.reserve_expansion_for_restore(
                                        self._snapshot_key,
                                        pool_manifest.expansion_allocated_bytes
                                        + runtime_extra,
                                    )
                            self._capture_storage(
                                storage_observations, "after_expansion_reserve",
                            )
                        with self._measure_stage(stage_seconds, "snapshot_decompress_s"):
                            decompression_before = self._observe_physical()
                            decompression = decompress_snapshot(
                                compressed_path, binary=self.snapshot_compression_binary,
                                **({"retain_for_reuse": True} if (
                                    self.snapshot_mechanism == "incremental-cow"
                                    and self._snapshot_tier is SnapshotTier.COLD
                                ) else {}),
                            )
                            if (decompression is not None
                                    and decompression.get("reuse_manifest_path")):
                                self._compression_reuse_manifest = str(
                                    decompression["reuse_manifest_path"]
                                )
                            decompression_after = self._observe_physical()
                        self._capture_storage(
                            storage_observations, "after_decompress",
                        )
                        if (pool_manifest is not None
                                and pool_manifest.expansion_allocated_bytes > 0):
                            raw_metadata = read_snapshot_metadata(
                                compressed_path,
                                require_lineage=self.snapshot_mechanism == "incremental-cow",
                            )
                            with self._measure_stage(
                                stage_seconds, "snapshot_expansion_commit_s",
                            ):
                                self._finish_pool_expansion(
                                    self._snapshot_key, raw_metadata,
                                )
                                self._capture_storage(
                                    storage_observations, "after_raw_accounting",
                                )
                    restore_snapshot_metrics = {
                        "decompression": decompression,
                        "decompression_host_memory_before": decompression_before,
                        "decompression_host_memory_after": decompression_after,
                        "raw_snapshot_metadata": raw_metadata,
                        "reused_expanded_snapshot": reused_expanded,
                    }
                with self._transfer("restore", stage_seconds), self._measure_stage(stage_seconds, "api_restore_s"):
                    resume_attempted = True
                    self.sandbox = self.client.connect_sandbox(
                        self.sandbox_id,
                        snapshot_mechanism=self.snapshot_mechanism,
                        **({"storage_domain": self.storage_domain} if self.storage_domain else {}),
                        refresh_placement=self.prepare_cgroup,
                    )
                verified = None
                if self.verify_cgroup is not None:
                    with self._measure_stage(stage_seconds, "verify_cgroup_s"):
                        verified = self.verify_cgroup(self.sandbox_id)
                if self.managed_snapshot_store is not None:
                    if getattr(self.managed_snapshot_store, 'restore_fault_history', False):
                        with self._measure_stage(stage_seconds, "restore_fault_history_s"):
                            self.managed_snapshot_store.observe_restore_faults(self)
                    if hasattr(self.managed_snapshot_store, 'clear_prefetch'):
                        self.managed_snapshot_store.clear_prefetch(self)
                verified_cgroup = verified.get('cgroup') if isinstance(verified, Mapping) else None
                if self.numa_borrower is not None:
                    with self._measure_stage(stage_seconds, "pin_local_s"):
                        placement = (
                            verified if isinstance(verified, Mapping)
                            and isinstance(verified.get('actual_residency_bytes'), Mapping)
                            and isinstance(verified.get('actual_anon_residency_bytes'), Mapping)
                            else None
                        )
                        if verified_cgroup is None:
                            pin_observation = self.numa_borrower.pin_local(self.sandbox_id)
                        else:
                            pin_observation = self.numa_borrower.pin_local(
                                self.sandbox_id, verified_cgroup=verified_cgroup,
                                **({'verified_placement': placement} if placement else {}),
                            )
                        if isinstance(pin_observation, Mapping):
                            for name in ("vm_lock_wait_seconds", "discovery_seconds",
                                         "placement_service_seconds"):
                                stage_seconds[f"pin_local_{name}"] = pin_observation[name]
                if self._snapshot_key is not None and self._tier is SnapshotTier.WARM:
                    if self.snapshot_pool is None:
                        raise RuntimeError("WARM snapshot accounting disappeared before restore")
                    if self.lazy_restore:
                        self.snapshot_pool.retain_for_vm(self._snapshot_key)
                    else:
                        self._verify_warm_files_removed()
                        self.snapshot_pool.remove(self._snapshot_key, consume_pinned=True)
                    self._capture_storage(storage_observations, "after_runtime_retain")
                if not self.lazy_restore:
                    self._snapshot_key = None
                    self._snapshot_tier = None
                self._tier = SnapshotTier.LOCAL
                self._state = SandboxState.RUNNING
                if self.uses_tool_warm and self._tool_paused_at is not None:
                    with self.managed_snapshot_store.lock:
                        self.managed_snapshot_store.tool_gaps.append(started_mono - self._tool_paused_at)
                    self._tool_paused_at = None
                # Native success makes the target hardlinks authoritative. Drop
                # source names only now; target/successor inode references remain.
                self._release_peer_retired_warm_paths()
                if self.snapshot_page_controller is not None:
                    self.snapshot_page_controller.restored(self, verified_cgroup, self._replica_memory_path)
                from clawbox.experiments.memory import SandboxRSSSampler
                with self._measure_stage(stage_seconds, "restore_fault_observation_s"):
                    try:
                        # Verification already identifies this VM's current
                        # leaf. Avoid a host-wide /proc scan on every restore.
                        self._restore_fault_sampler = (
                            SandboxRSSSampler(self.sandbox_id,
                                cgroup=Path(verified_cgroup) if verified_cgroup is not None else None)
                            if Path("/proc").is_dir() else None
                        )
                    except OSError:
                        self._restore_fault_sampler = None
                if self.snapshot_page_profiler is not None:
                    if verified_cgroup is None:
                        raise RuntimeError(
                            "snapshot page profiling requires the verified VM cgroup"
                        )
                    if not self._replica_memory_path or self._snapshot_tier is None:
                        raise RuntimeError(
                            "snapshot page profiling requires a managed snapshot path and tier"
                        )
                    with self._measure_stage(
                        stage_seconds, "snapshot_page_profile_start_s"
                    ):
                        self._emit_snapshot_page_event(
                            self.snapshot_page_profiler.start(
                                cgroup=Path(verified_cgroup),
                                generation=self._generation,
                                tier=self._snapshot_tier.value,
                                snapshot_path=self._replica_memory_path,
                            )
                        )
                elapsed = self._record("restore", before, self._state,
                                    started_wall, started_mono,
                                    host_memory_before=host_memory_before,
                                    stage_seconds=stage_seconds,
                                    snapshot_metrics=restore_snapshot_metrics,
                                    storage_observations=storage_observations,
                                    tier_from=self._snapshot_tier.value if self._snapshot_tier else None,
                                    tier_to=SnapshotTier.LOCAL.value,
                                    snapshot_generation=self._generation)
                self._first_tool_restore = {
                    "restore_ready_monotonic_s": self._timings[-1].completed_monotonic_s,
                    "restore_ready_service_seconds": elapsed,
                    "snapshot_generation": self._generation,
                    "snapshot_tier": self._snapshot_tier.value if self._snapshot_tier else None,
                }
                return elapsed
            except Exception as exc:
                remote_state = None
                if resume_attempted:
                    try:
                        remote_state = self.client.get_sandbox_state(self.sandbox)
                    except Exception:
                        pass
                self._state = (before if not resume_attempted or remote_state == "paused"
                               else SandboxState.UNKNOWN)
                self._record(
                    "restore", before, self._state, started_wall, started_mono,
                    status="error", error_type=type(exc).__name__,
                    host_memory_before=host_memory_before,
                    stage_seconds=stage_seconds,
                    storage_observations=storage_observations,
                )
                raise

    def crash_rollback(self) -> float:
        """Explicitly return to the last globally committed snapshot.

        Unlike restore(), this operation is valid after the VMM checkpoint
        publisher has died and the local lifecycle may still report RUNNING or
        UNKNOWN. The CubeMaster crash-rollback transaction is authoritative and
        idempotent; only after it succeeds are failed-generation reservations
        released.
        """
        with self._snapshot_access():
            if self.sandbox_id is None or self._state is SandboxState.NEW:
                raise LifecycleError("CubeSandbox has not been created")
            if self._state is SandboxState.CLOSED:
                raise LifecycleError("CubeSandbox is closed")
            before = self._state
            self._state = SandboxState.RESTORING
            started_wall, started_mono = time.time(), time.monotonic()
            stage_seconds: dict[str, float] = _StageSeconds()
            host_memory_before = self._observe_physical()
            try:
                if self.prepare_cgroup is not None:
                    with self._measure_stage(stage_seconds, "prepare_cgroup_s"):
                        self.prepare_cgroup()
                with self._measure_stage(stage_seconds, "api_crash_rollback_s"):
                    self.sandbox = self.client.crash_rollback_sandbox(
                        self.sandbox_id,
                        snapshot_mechanism=self.snapshot_mechanism,
                        before_retry=self.prepare_cgroup,
                    )
                if self.verify_cgroup is not None:
                    with self._measure_stage(stage_seconds, "verify_cgroup_s"):
                        self.verify_cgroup(self.sandbox_id)
                released = []
                if self.snapshot_pool is not None:
                    for key in sorted(
                        self._pending_snapshot_keys,
                        key=lambda item: (item.session_id, item.role, item.generation),
                    ):
                        self.snapshot_pool.abort(key)
                        released.append(repr(key))
                self._pending_snapshot_keys.clear()
                # The rollback target is the last committed generation already
                # represented by _snapshot_key. A lazy-restored WARM generation
                # remains physically referenced by the recovered VM and must
                # stay charged until a successor commits or the VM is destroyed.
                self._tier = SnapshotTier.LOCAL
                self._state = SandboxState.RUNNING
                elapsed = self._record(
                    "crash_rollback", before, self._state,
                    started_wall, started_mono,
                    host_memory_before=host_memory_before,
                    stage_seconds=stage_seconds,
                    snapshot_metrics={"released_pending_snapshots": released},
                )
                self._first_tool_restore = {
                    "restore_ready_monotonic_s": self._timings[-1].completed_monotonic_s,
                    "restore_ready_service_seconds": elapsed,
                    "snapshot_generation": None,
                    "snapshot_tier": "last-committed",
                }
                return elapsed
            except Exception as exc:
                self._state = SandboxState.UNKNOWN
                self._record(
                    "crash_rollback", before, self._state,
                    started_wall, started_mono,
                    status="error", error_type=type(exc).__name__,
                    host_memory_before=host_memory_before,
                    stage_seconds=stage_seconds,
                )
                raise

    @contextmanager
    def _transfer(self, operation, stage_seconds=None):
        started = time.monotonic()
        cpu = time.thread_time_ns()
        acquired = False
        context = self.snapshot_pool.transfer(operation) if self.snapshot_pool is not None else nullcontext()
        try:
            with context:
                acquired = True
                if stage_seconds is not None:
                    ended = time.monotonic()
                    stage_seconds["transfer_slot_wait_s"] = ended - started
                    if isinstance(stage_seconds, _StageSeconds):
                        stage_seconds.spans.append({"stage": "transfer_slot_wait_s", "start_ns": int(started * 1e9), "end_ns": int(ended * 1e9), "thread_cpu_ns": time.thread_time_ns() - cpu, "status": "ok"})
                yield
        finally:
            if not acquired and stage_seconds is not None:
                stage_seconds["transfer_slot_wait_s"] = time.monotonic() - started

    def _verify_warm_files_removed(self):
        """Do not credit released capacity while an owned WARM file remains."""
        from pathlib import Path
        remaining = [str(file) for path in self._warm_paths
                     for file in (Path(path), Path(path+'.lineage.json'), Path(path+'.metrics.json'),
                                  Path(path+'.zstd-pages.json'),
                                  *Path(path+'.layers').glob('*'),
                                  *Path(path+'.zstd-pages').glob('*')) if file.exists()]
        if remaining:
            raise LifecycleError('WARM capacity retained: snapshot files remain after reclamation: '
                                 + ', '.join(remaining) + '; inspect Cube cleanup and retry')
        self._warm_paths.clear()

    def observe_borrow_candidate(self):
        """Keep checkpoint/cleanup from removing the VM during residency reads."""
        with self._lock:
            # Candidate lists are snapshots. A failed migration can quarantine
            # this VM after enumeration; it is no longer eligible, just as
            # when checkpoint or cleanup won the lock. Keep its reservation.
            if self._state in {SandboxState.SWAPPED, SandboxState.CLOSED, SandboxState.UNKNOWN}:
                return None
            if self._state is not SandboxState.RUNNING or self.sandbox_id is None:
                raise LifecycleError("only a running sandbox has borrow-candidate residency")
            if self.numa_borrower is None:
                raise LifecycleError("shared NUMA borrowing is not configured")
            return self.numa_borrower.observe_resident(self.sandbox_id)

    def borrow_shared(self):
        with self._lock:
            if self._state in {SandboxState.SWAPPED, SandboxState.CLOSED, SandboxState.UNKNOWN}:
                return None  # checkpoint, cleanup or quarantine won the lock
            if self._state is not SandboxState.RUNNING or self.sandbox_id is None:
                raise LifecycleError("only a running sandbox can borrow shared memory")
            if self.numa_borrower is None or self.configured_memory_bytes is None:
                raise LifecycleError("shared NUMA borrowing is not configured")
            return self.numa_borrower.borrow(
                self.sandbox_id, self.configured_memory_bytes,
            )

    def quarantine_incomplete_rebind(self) -> bool:
        """Exclude a VM whose kernel migration outcome cannot be verified.

        The borrow reservation remains owned by ``SandboxNumaBorrower`` until
        ordinary session cleanup destroys the VM and verifies that its shared
        pages are gone.  Marking the lifecycle UNKNOWN prevents admission and
        victim selection from using the VM in the meantime.
        """
        with self._lock:
            if self._state is SandboxState.CLOSED:
                return False
            if self._state is not SandboxState.RUNNING:
                return False
            self._state = SandboxState.UNKNOWN
            return True

    def return_local_memory(self):
        with self._lock:
            if self._state in {SandboxState.SWAPPED, SandboxState.CLOSED, SandboxState.UNKNOWN}:
                return None  # no verified live borrower; retain any reservation
            if self._state is not SandboxState.RUNNING or self.sandbox_id is None:
                raise LifecycleError("only a running sandbox can return LOCAL memory")
            if self.numa_borrower is None:
                raise LifecycleError("shared NUMA borrowing is not configured")
            return self.numa_borrower.return_local(self.sandbox_id)

    def ensure_network_allow_out(self, cidr: str) -> bool:
        """Allow one additional destination CIDR, updating a running VM.

        CubeSandbox treats an update as a replacement policy.  Keep the
        complete desired policy on this lifecycle object and send it only when
        the new CIDR is not already present.  This lets endpoint ports change
        freely while still allowing a Tool to move to a different
        deployment-owned endpoint host after restore.
        """
        value = str(cidr or "").strip()
        if not value:
            raise ValueError("network allowlist CIDR must not be empty")
        with self._lock:
            if value in self.network_allow_out:
                return False
            desired = [*self.network_allow_out, value]
            if self._state is SandboxState.RUNNING:
                before = self._state
                started_wall, started_mono = time.time(), time.monotonic()
                host_memory_before = self._observe_physical()
                try:
                    self.client.update_network(
                        self.sandbox, allow_internet_access=self.allow_internet_access,
                        network_allow_out=desired,
                        network_deny_out=self.network_deny_out,
                    )
                except Exception as exc:
                    self._record(
                        "network_update", before, before, started_wall, started_mono,
                        status="error", error_type=type(exc).__name__,
                        host_memory_before=host_memory_before,
                    )
                    raise
                self._record("network_update", before, self._state,
                             started_wall, started_mono,
                             host_memory_before=host_memory_before)
            self.network_allow_out = desired
            return True

    def close(self) -> float:
        with self._snapshot_access():
            if self._state is SandboxState.CLOSED:
                return 0.0
            self._stop_snapshot_page_profile("session_close")
            before = self._state
            self._state = SandboxState.DESTROYING
            started_wall, started_mono = time.time(), time.monotonic()
            host_memory_before = self._observe_physical()
            try:
                if self.sandbox_id is not None:
                    self.client.kill_sandbox(self.sandbox_id)
                    self._release_page_reclaim_files()
                    if self.numa_borrower is not None:
                        self.numa_borrower.release_destroyed(self.sandbox_id)
                if (self.managed_snapshot_store is not None
                        and hasattr(self.managed_snapshot_store, 'clear_prefetch')):
                    self.managed_snapshot_store.clear_prefetch(self)
                if self.snapshot_page_controller is not None:
                    self.snapshot_page_controller.release_vm(self)
                # A staged Tool may be bound locally while Master still owns its
                # source paused handle. After kill succeeds, every path tracked
                # in _warm_paths is now ClawBox-owned dead state. Cube does not
                # remove caller-supplied snapshot paths when a restored sandbox
                # is killed, so release both ordinary paths and peer aliases
                # before verifying and crediting WARM capacity.
                if self.warm_snapshot_root:
                    self._peer_retired_warm_paths.update(self._warm_paths)
                self._release_peer_retired_warm_paths()
                # Cube only knows its native snapshot files.  Compressed page
                # containers are owned by ClawBox and must be removed before
                # WARM capacity is credited as released.
                if self.snapshot_compression == "zstd-page":
                    from .snapshot_compression import remove_compressed_snapshot
                    for path in self._warm_paths:
                        remove_compressed_snapshot(path)
                    if (self._snapshot_key is not None
                            and self._snapshot_tier is SnapshotTier.COLD
                            and self.cold_snapshot_root and self.sandbox_id):
                        remove_compressed_snapshot(
                            self._replica_memory_path or (
                                f"{self.cold_snapshot_root.rstrip('/')}/{self.sandbox_id}/"
                                f"{self.role}-g{self._snapshot_key.generation}.mem"
                            )
                        )
                self._verify_warm_files_removed()
                if (self._snapshot_key is not None and
                        self._snapshot_tier is SnapshotTier.WARM and
                        self.snapshot_pool is not None):
                    self.snapshot_pool.remove(self._snapshot_key, consume_pinned=True)
                if self.snapshot_pool is not None:
                    for key in self._pending_snapshot_keys:
                        self.snapshot_pool.abort(key)
                    self._pending_snapshot_keys.clear()
                    self.snapshot_pool.refresh_managed_warm_layers()
                self._snapshot_key = None
                if self.managed_snapshot_store is not None:
                    if hasattr(self.managed_snapshot_store, 'tracker'):
                        self.managed_snapshot_store.tracker.cancel(self)
                    self.managed_snapshot_store.release_owner((self.ownership.session_id, self.role))
                self._compression_reuse_manifest = None
                self.sandbox = None
                self.sandbox_id = None
                self._state = SandboxState.CLOSED
                return self._record("destroy", before, self._state,
                                    started_wall, started_mono,
                                    host_memory_before=host_memory_before)
            except Exception as exc:
                self._state = before
                self._record(
                    "destroy", before, before, started_wall, started_mono,
                    status="error", error_type=type(exc).__name__,
                    host_memory_before=host_memory_before,
                )
                raise
