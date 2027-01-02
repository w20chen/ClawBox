from __future__ import annotations

from .control_timing import timed_lock, operation, span

import math
import time
import traceback
from collections import Counter, deque
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Condition, Event, Lock, Thread
from typing import Any, Protocol

from clawbox.integrations import response_forecast

from .spec import EvictionPolicy, PolicySpec, ReclamationPolicy, RestorePolicy
from .spec_types import SnapshotTier
from .admission import DemandLedger, AdmissionCancelled, admission_cancellation
from .snapshot_pool import WarmCapacityError
from .snapshot_timing import PreparationQueue, SnapshotCostModel

MIB = 1024 * 1024
VICTIM_SAMPLE_BATCH = 8
_MEMORY_BLOCKERS = frozenset({
    'configured_memory_budget', 'global_memory_budget', 'emergency_free_memory',
    'host_free_floor', 'sustained_memory_congestion', 'resident_capacity_budget',
})
_LOCAL_RESTORE_BLOCKERS = frozenset({'configured_memory_budget', 'emergency_free_memory'})


class Pausable(Protocol):
    @property
    def resident(self) -> bool: ...
    @property
    def checkpoint_local_anon_drop_bytes(self) -> int | None: ...
    def checkpoint_and_evict(self, *, tier: SnapshotTier | None = None) -> float | None: ...
    def set_snapshot_next_use(self, deadline: float | None, revision: int = 0, *, expires_at: float | None = None) -> None: ...


@dataclass(slots=True)
class ModelWait:
    started_monotonic_s: float
    gpu_native_phase: tuple | None = None
    gpu_forecast_phase: tuple | None = None
    gpu_response_estimate_s: float | None = None
    gpu_response_early_s: float | None = None
    gpu_response_observed_monotonic_s: float | None = None
    gpu_response_valid_for_s: float = 0.0
    forecast_sequence: int | None = None
    forecast_rate: float | None = None
    forecast_tokens: int | None = None
    gpu_prewarm_requested: bool = False
    gpu_prewarm_started: bool = False
    gpu_prewarm_complete: bool = False
    prewarm_started_at: float | None = None
    prewarm_ready_at: float | None = None
    gpu_signal_sequences: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class SessionState:
    session_id: str
    lifecycle: Pausable
    tool_active: bool = False
    eviction_eligible: bool = False
    eviction_in_progress: bool = False
    last_used: float = 0.0
    runtime_lifecycle: Pausable | None = None
    pair_before_pause: Callable[[], None] | None = None
    runtime_before_pause: Callable[[], None] | None = None
    model_waits: dict[str, ModelWait] = field(default_factory=dict)
    completed_model_waits: set[str] = field(default_factory=set)
    response_ready: bool = False
    migration_in_progress: bool = False
    peer_restore_waiter: Event | None = None
    shared_runtime: bool = False
    snapshot_next_use_revision: int = 0
    runtime_checkpoint_decision: dict | None = None
    runtime_saves: int = 0
    snapshot_victim_selection: dict | None = None
    checkpoint_failure: str | None = None
    restoring_role: str | None = None
    # Per-role (observation time, resident bytes) during lazy fault-in only.
    recent_restores: dict[str, tuple[float, int]] = field(default_factory=dict)

    def check_checkpoint(self) -> None:
        if self.checkpoint_failure:
            raise RuntimeError(self.checkpoint_failure)

    def checkpoint(self, vm: Pausable, tier: SnapshotTier | None) -> float | None:
        try:
            return vm.checkpoint_and_evict() if tier is None else vm.checkpoint_and_evict(tier=tier)
        except Exception as exc:
            # Only a native timeout still unresolved after lifecycle reconciliation
            # belongs to this victim. Never downgrade e.g. a pool commit failure.
            failure = getattr(vm, 'checkpoint_failure', None)
            if not failure:
                raise
            self.checkpoint_failure = f'{self.session_id}: {failure}'
            raise PressureCheckpointTimeout(self.checkpoint_failure) from exc


@dataclass(frozen=True, slots=True)
class ReclaimVictim:
    state: SessionState
    reader: object
    request_ids: tuple[str, ...]
    scope: str
    estimates: dict[str, int]
    checkpoint_s: float
    slack_s: float
    # Positive only for a batch intended to make room for a new session.
    release_s: float = 0.
    roundtrip_s: float = 0.
    # Ranking hint only. Runtime may stay resident after Tool leaves.
    runtime_local_bytes: float = 0.
    runtime_save_s: float = 0.
    rank_by_worker_time: bool = False
    gap_worker_seconds: float = 0.
    # Set only when the primary save is Runtime and Tool stays resident.
    selected_runtime: Pausable | None = None
    retained_tool_local_bytes: int = 0

    def overlaps(self, other: ReclaimVictim) -> bool:
        return max(self.checkpoint_s, other.checkpoint_s) < min(
            self.checkpoint_s + self.release_s, other.checkpoint_s + other.release_s)


@dataclass(frozen=True, slots=True)
class AdmissionRequest:
    session_id: str
    amount_bytes: int
    wait_class: str
    capacity_claim: bool
    total_bytes: int | None = None
    queued_monotonic_s: float = field(default_factory=time.monotonic)
    speculative: bool = False
    creation_gap_bytes: int | None = None
    demand_bypasses: int = 0


class _WaiterRequests(dict):
    """Waiter map that tracks queued create requests for unlocked prefetch."""

    def __init__(self):
        super().__init__()
        self.creation_count = 0

    def __setitem__(self, ticket, request):
        prior = self.get(ticket)
        if prior is not None and prior.wait_class == "create":
            self.creation_count -= 1
        super().__setitem__(ticket, request)
        if request.wait_class == "create":
            self.creation_count += 1

    def pop(self, ticket, *default):
        request = super().pop(ticket, *default)
        if request is not None and request.wait_class == "create":
            self.creation_count -= 1
        return request


class AdmissionTimeout(RuntimeError):
    pass


class PressureReclaimRejected(RuntimeError):
    """The claimed session cannot safely complete this pressure checkpoint."""


class PressureCheckpointTimeout(PressureReclaimRejected):
    """The victim must terminate without attempting to restore its failed VM."""


@contextmanager
def checkpoint_reservations(lifecycles, tier):
    """Admit the whole pair before pause; preserve configured tiered fallback."""
    lifecycles = [vm for vm in lifecycles if vm is not None]
    with ExitStack() as reservations:
        try:
            for vm in lifecycles:
                reserve = getattr(vm, "reserve_checkpoint", None)
                if reserve is not None:
                    reservations.enter_context(reserve(tier=tier))
        except WarmCapacityError:
            reservations.close()
            if tier is not None or not all(
                    getattr(vm, "snapshot_storage", None) == "tiered"
                    and getattr(vm, "cold_snapshot_root", None) for vm in lifecycles):
                raise
            tier = SnapshotTier.COLD
            for vm in lifecycles:
                reservations.enter_context(vm.reserve_checkpoint(tier=tier))
        yield tier


class PolicyEventExecutor:
    """Per-arm executor with a single-flight edge-triggered work path."""

    def __init__(self, *, workers: int = 4,
                 on_failure: Callable[[dict[str, object]], None] | None = None,
                 preparation_spec=None, preparation_emit=None) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, workers), thread_name_prefix="policy-event"
        )
        self._lock = Lock()
        self._coalesced: dict[object, dict[str, object]] = {}
        self._failures: list[BaseException] = []
        self._on_failure = on_failure
        self.submitted_count = 0
        self.coalesced_count = 0
        self.executed_count = 0
        self.preparation = (PreparationQueue(preparation_spec, emit=preparation_emit)
                            if preparation_spec is not None else None)

    def submit(self, operation: Callable[..., object], *args: object, **kwargs: object):
        # ThreadPoolExecutor.submit only enqueues work; callers are never
        # allowed to perform checkpoint/restore work in the gateway callback.
        return self._executor.submit(operation, *args, **kwargs)

    def submit_coalesced(
        self, key: object, operation: Callable[..., object],
        *args: object, **kwargs: object,
    ) -> Future:
        """Keep one running item and at most one trailing edge for ``key``."""
        with self._lock:
            self.submitted_count += 1
            state = self._coalesced.get(key)
            if state is not None:
                state.update(operation=operation, args=args, kwargs=kwargs, dirty=True)
                self.coalesced_count += 1
                return state["future"]  # type: ignore[return-value]
            state = {
                "operation": operation, "args": args, "kwargs": kwargs,
                "dirty": False, "future": None,
            }
            self._coalesced[key] = state
            future = self._executor.submit(self._run_coalesced, key)
            state["future"] = future
            return future

    def _run_coalesced(self, key: object) -> None:
        while True:
            with self._lock:
                state = self._coalesced[key]
                operation = state["operation"]
                args = state["args"]
                kwargs = state["kwargs"]
                state["dirty"] = False
                self.executed_count += 1
            try:
                operation(*args, **kwargs)  # type: ignore[operator]
            except BaseException as exc:
                failure = {
                    "operation": getattr(operation, "__qualname__", type(operation).__name__),
                    "key": self._diagnostic_key(key),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "traceback": "".join(traceback.format_exception(exc))[-16384:],
                }
                with self._lock:
                    self._failures.append(exc)
                if self._on_failure is not None:
                    try:
                        self._on_failure(failure)
                    except Exception:
                        # Diagnostics must not replace the original policy error.
                        pass
            with self._lock:
                state = self._coalesced[key]
                if state["dirty"]:
                    continue
                del self._coalesced[key]
                return

    @classmethod
    def _diagnostic_key(cls, key: object) -> object:
        if isinstance(key, tuple):
            return [cls._diagnostic_key(item) for item in key]
        if key is None or isinstance(key, (str, int, float, bool)):
            return key
        return type(key).__name__

    def check(self) -> None:
        if self.preparation is not None:
            self.preparation.check()
        with self._lock:
            failure = self._failures[0] if self._failures else None
        if failure is not None:
            raise RuntimeError("coalesced policy event failed") from failure

    def metrics(self) -> dict[str, int]:
        with self._lock:
            return {
                "submitted": self.submitted_count,
                "coalesced": self.coalesced_count,
                "executed": self.executed_count,
                "active_keys": len(self._coalesced),
                "failures": len(self._failures),
                **({'preparation': self.preparation.metrics()} if self.preparation else {}),
            }

    def close(self, *, wait: bool = True) -> None:
        if self.preparation is not None:
            self.preparation.close(wait=wait)
        self._executor.shutdown(wait=wait, cancel_futures=not wait)


class PolicyCoordinator:
    _PROGRESS_WAKE_BATCH = 8

    """Admission ledger and LRU view for one compute memory domain in an arm."""

    def __init__(self, policy: PolicySpec, *, budget_mib: int,
                 emergency_free_mib: int, operation_headroom_mib: int,
                 progress_budget_mib: int | None = None,
                 startup_headroom_mib: int = 0,
                 restore_growth_margin_mib: int | None = None,
                 os_managed_lifecycle: bool = False,
                 resident_capacity_accounting: bool = False,
                 demand_ledger: DemandLedger | None = None,
                 demand_scope: str = "local",
                 reclaim_cache: Callable[[], None] | None = None,
                 physical_sample: Callable[[], tuple[int, int]] | None = None,
                 on_pressure_pause: Callable[
                     [SessionState, float | None, float | None, str], None
                 ] | None = None,
                 ) -> None:
        self.policy = policy
        self.os_managed_lifecycle = os_managed_lifecycle
        self.resident_capacity_accounting = resident_capacity_accounting
        self._resident_capacity_claims: dict[str, int] = {}
        self.budget_bytes = budget_mib * MIB
        self.progress_budget_bytes = (
            progress_budget_mib * MIB
            if progress_budget_mib is not None else self.budget_bytes
        )
        if self.progress_budget_bytes < self.budget_bytes:
            raise ValueError("progress budget cannot be below the admission budget")
        self.emergency_free_bytes = emergency_free_mib * MIB
        self.operation_headroom_bytes = operation_headroom_mib * MIB
        self.operation_headroom_mib = operation_headroom_mib
        self.startup_headroom_bytes = (0 if resident_capacity_accounting else startup_headroom_mib * MIB)
        timing = policy.snapshot_timing
        self._return_growth_bytes = (
            (restore_growth_margin_mib or 0) * MIB
            if self.startup_headroom_bytes and policy.gpu_prewarm == 'eta'
            and timing and timing.prewarm_forecast == 'pressure' else 0)
        self._return_headroom_bytes = 0
        self._return_refresh_at = 0.
        self._ready_charges: dict[tuple, deque[int]] = {}
        self._ready_charge_quantile: dict[tuple, int] = {}
        self._runtime_release_samples: dict[tuple, deque] = {}
        self._runtime_release_mean: dict[tuple, tuple[float, float]] = {}
        self.reclaim_cache = reclaim_cache
        self._last_cache_reclaim = float("-inf")
        self._cache_reclaim_running = False
        self._cache_reclaim_error: Exception | None = None
        self.physical_sample = physical_sample or (lambda: (0, 1 << 62))
        self.on_pressure_pause = on_pressure_pause
        self.pressure_relief: Callable[[str, str], bool] | None = None
        self.checkpoint_capacity_skips = 0
        self.demand_scope = demand_scope
        self.demand = demand_ledger or DemandLedger(
            sample=self.physical_sample, capacity=self.progress_budget_bytes,
            free_floor=self.emergency_free_bytes)
        self._condition = self.demand.condition
        self._memory_samples = {}
        self._reclaim_cursor = Counter()

        # Incremental reservations cover memory not represented by the current
        # host sample yet (VM create/restore) or memory a Tool is predicted to
        # add. Lifetime capacity claims describe an already-resident footprint
        # and therefore must not be added to that same observed footprint.
        self._reservations: dict[str, int] = {}
        self._capacity_claims: dict[str, int] = {}
        self._waiters: deque[object] = deque()
        self._waiter_requests = _WaiterRequests()
        self._waiter_blockers: dict[object, tuple[str, ...]] = {}
        # Index only queued work. A forecast/poll must not walk the admission
        # queue, sample cgroups or acquire another lock to choose a quantile.
        self._prewarm_pressure_tickets: set[object] = set()
        self._waiter_events: dict[object, Event] = {}
        self.restore_pressure_event: Event | None = None
        self._progress_waiters: set[object] = set()
        self._sessions: dict[str, SessionState] = {}
        self.blocked_seconds = 0.0
        self.peak_commitment_bytes = 0
        self.pause_count = 0
        self.pause_service_seconds = 0.0
        self.resume_count = 0
        self.resume_service_seconds = 0.0
        self.admission_count = 0
        self.max_admission_queue_depth = 0
        self._admission_wait_samples: list[float] = []
        self._lifecycle_wait_samples: dict[str, list[float]] = {
            "create": [], "restore": [],
        }
        self.safety_intervention_count = 0
        self.safety_interventions_by_reason: dict[str, int] = {}
        self._new_session_admission_blocked = False
        self._paused_for_creation: str | None = None
        self._target_creation = (policy.reuse_paused_capacity and not policy.runtime_snapshot
                                 and policy.eviction is EvictionPolicy.GPU_AWARE_PRESSURE)
        self._gpu_updates_lock = Lock()
        self._gpu_updates: list[tuple[Future, Callable]] = []
        self._gpu_last_queued_log_monotonic_s = float("-inf")
        self._gpu_queued_logs_suppressed = 0
        self._gpu_signal_counts: Counter[str] = Counter()
        self._gpu_policy_log_count = 0
        self._gpu_policy_log_suppressed_total = 0
        self._gpu_pressure_recheck_count = 0
        self._gpu_progress_notification_count = 0
        self.snapshot_costs = SnapshotCostModel(policy.snapshot_timing) if policy.snapshot_timing else None
        self._restore_cost_keys: dict[tuple[str, str], tuple] = {}

    def snapshot_cost_key(self, session_id: str, role: str, *, tier=None,
                          next_save: bool = False) -> tuple:
        state = self._sessions[session_id]
        vm = state.lifecycle if role == 'tool' else state.runtime_lifecycle
        tier = tier or getattr(vm, '_snapshot_tier', None) or getattr(vm, 'default_snapshot_tier', None)
        cohort = getattr(vm, 'template', '')
        if getattr(vm, 'uses_encoded_storage', False):
            # Incremental saves after lazy restore must also process a prior
            # lineage. Pool sparse templates within the same generation class.
            # A completed save and its restore both price the published generation.
            generation = getattr(vm, '_generation', 0)
            cohort = ('incremental', generation > 1 or (next_save and generation == 1))
        return (role, cohort, getattr(vm, 'configured_memory_bytes', 0),
                getattr(vm, 'snapshot_compression', 'none'), getattr(tier, 'value', tier) or 'cold')

    def observe_restore_cost(self, session_id, role, key, service_seconds, queue_seconds,
                             *, promoted_at=None, restored_charge_bytes=None, total_seconds=None):
        if self.snapshot_costs is not None:
            self.snapshot_costs.observe(key, 'restore', service_seconds, total_seconds=total_seconds)
            self.snapshot_costs.observe(key, 'queue', queue_seconds)
            with self._condition:
                self._restore_cost_keys[session_id, role] = key, promoted_at
                if self._return_growth_bytes and session_id in self._sessions:
                    self._sessions[session_id].recent_restores[role] = (
                        time.monotonic(), restored_charge_bytes or 0)
                    self._return_refresh_at = 0.

    def _observe_ready_charge(self, session_id: str, role: str) -> None:
        """One read per ready VM, never on the admission or GPU signal path."""
        state = self._sessions.get(session_id)
        if state is None:
            return
        vm = state.lifecycle if role == 'tool' else state.runtime_lifecycle
        sample = getattr(vm, 'charge_sample', None)
        if sample is None or not vm.resident:
            return
        charge = sample()
        timing = self.policy.snapshot_timing
        bucket = (role, vm.configured_memory_bytes)
        with self._condition:
            if self._sessions.get(session_id) is not state or not vm.resident:
                return
            window = self._ready_charges.setdefault(bucket, deque(maxlen=timing.sample_window))
            window.append(charge)
            self._ready_charge_quantile[bucket] = sorted(window)[math.ceil(len(window)*timing.quantile)-1]
            state.recent_restores[role] = (time.monotonic(), charge)
            self._return_refresh_at = 0.

    def observe_restore_ready(self, session_id, role, seconds, *, total_seconds=None,
                              speculative=False, ready_at=None):
        if self.snapshot_costs is not None:
            with self._condition:
                pending = self._restore_cost_keys.pop((session_id, role), None)
            if pending is not None:
                key, promoted_at = pending
                self.snapshot_costs.observe(key, 'ready', seconds)
                if self._return_growth_bytes:
                    self._observe_ready_charge(session_id, role)
                if role == 'runtime' and total_seconds is not None:
                    # Speculative admission may wait at HIGH until the model
                    # returns. Only the interval after ticket promotion is a
                    # sample of demand latency. Both clocks are monotonic.
                    if speculative:
                        self.snapshot_costs.observe(key, 'runtime_prewarm_total', total_seconds)
                        if (promoted_at is None or ready_at is None
                                or not 0 <= ready_at - promoted_at <= total_seconds):
                            return
                        total_seconds = ready_at - promoted_at
                    self.snapshot_costs.observe(key, 'runtime_total', total_seconds)

    def runtime_restore_forecast(self, session_id: str, *, speculative=False) -> dict | None:
        """Remaining Runtime queue, restore and post-restore readiness at publication."""
        with self._condition:
            state = self._sessions.get(session_id)
            if self.snapshot_costs is None or state is None or state.runtime_lifecycle is None:
                return None
            if state.runtime_lifecycle.resident:
                return None
            key = self.snapshot_cost_key(session_id, 'runtime')
            estimates = {op: self.snapshot_costs.estimate(key, op)
                         for op in ('queue', 'restore', 'ready')}
            contended = any(request.wait_class == 'restore' and (speculative or not request.speculative)
                            for request in self._waiter_requests.values())
            eta, samples = self.snapshot_costs.runtime_eta(
                key, contended=contended, speculative=speculative)
            if not samples and not speculative and self.snapshot_costs.runtime_eta(
                    key, contended=False, speculative=True)[1]:
                # A first demand can follow a long series of preparations.
                # Their queue includes waiting for the model, not just memory.
                estimates['queue'] = (self.policy.snapshot_timing.initial_queue_seconds, 0)
            budget = sum(value[0] for value in estimates.values())
            return {'remaining_s': budget if eta is None else eta,
                    'estimator': ('component_budget' if eta is None else
                                  'runtime_total_p75' if contended else 'runtime_total_p50'),
                    'runtime_total_samples': samples, 'component_budget_s': budget,
                    'speculative': speculative,
                    'restore_queued': contended,
                    'target': 'runtime.ready', 'role': 'runtime', 'tier': key[-1],
                    'seconds': {op: value[0] for op, value in estimates.items()},
                    'samples': {op: value[1] for op, value in estimates.items()}}

    def _snapshot_budget(self, state: SessionState, *, reclaim=False, creation=False) -> dict:
        config = self.policy.snapshot_timing
        if config is None:
            return {'lead_seconds': self.policy.gpu_prewarm_lead_seconds,
                    'reclaim_threshold_seconds': self.policy.gpu_reclaim_min_remaining_seconds}
        checkpoint = restore = queue = queue_medians = 0.
        estimates = []
        memory_mib = 0
        roles = [('tool', state.lifecycle)]
        if self.policy.runtime_snapshot and not state.shared_runtime and state.runtime_lifecycle is not None:
            roles.append(('runtime', state.runtime_lifecycle))
        for role, vm in roles:
            if not reclaim and vm.resident and not state.eviction_in_progress:
                continue
            key = self.snapshot_cost_key(state.session_id, role, next_save=reclaim and vm.resident)
            if reclaim:
                # Victim scans and storage deadlines only need the two totals.
                ck, resume, wait = self.snapshot_costs.reclaim_costs(key)
                checkpoint += ck
                restore += resume
                queue += wait
                continue
            values = {op: self.snapshot_costs.estimate(key, op)
                      for op in ('checkpoint', 'restore', 'ready')}
            queue_cost, samples, median = self.snapshot_costs.queue_estimate(key)
            values['queue'] = (queue_cost, samples)
            queue_medians += median
            checkpoint += values['checkpoint'][0]
            restore += values['restore'][0] + values['ready'][0]
            queue += values['queue'][0]
            memory_mib += math.ceil((getattr(vm, 'configured_memory_bytes', 0) or 0) / MIB)
            estimates.append({'role': role, 'tier': key[-1],
                              'seconds': {k: v[0] for k, v in values.items()},
                              'samples': {k: v[1] for k, v in values.items()}})
        lead = restore + queue + config.safety_margin_seconds
        result = {'lead_seconds': lead,
                  'reclaim_threshold_seconds': max(self.policy.gpu_reclaim_min_remaining_seconds,
                    # Only optional new starts must also cover the full
                    # preparation queue. Existing work still has to progress
                    # when that queue grows under memory pressure.
                    checkpoint + restore + config.safety_margin_seconds
                    + (queue if creation else 0.)
                    + config.minimum_released_seconds)}
        if not reclaim:
            result.update(checkpoint_seconds=checkpoint, restore_seconds=restore,
                          queue_seconds=queue, queue_median_sum_seconds=queue_medians,
                          margin_seconds=config.safety_margin_seconds,
                          reservation_mib=memory_mib, estimates=estimates)
        return result

    def prewarm_plan(self, session_id: str, wait_id: str) -> dict | None:
        """Read-only scheduling probe. Actual claims revalidate before restore."""
        # A resident pair can skip this poll. A concurrent eviction will be
        # seen on the next tick. Never authorize work from this unlocked hint.
        state = self._sessions.get(session_id)
        wait = state.model_waits.get(wait_id) if state else None
        if wait is None:
            # A cancellation can race a clock tick that already copied the
            # item. No need to contend for the shared admission lock.
            return None
        if (self.snapshot_costs is not None and not wait.gpu_prewarm_complete
                and not state.eviction_in_progress and state.lifecycle.resident
                and (not self.policy.runtime_snapshot or state.shared_runtime
                     or state.runtime_lifecycle is None or state.runtime_lifecycle.resident)):
            return None
        with self.demand.progress_lock:
            state = self._sessions.get(session_id)
            wait = state.model_waits.get(wait_id) if state is not None else None
            if wait is None or state.checkpoint_failure or state.tool_active or state.response_ready:
                return None
            now = time.monotonic()
            if self.policy.gpu_prewarm != 'eta' or self._gpu_response_remaining(wait, now) is None:
                return None
            budget = self._snapshot_budget(state)
            # Completed preparations keep their queue reservation until the
            # response consumes them; resident requests with no work do not.
            if (self.snapshot_costs is not None and not budget['estimates']
                    and not wait.gpu_prewarm_complete):
                return None
            admission_mode = (self.policy.snapshot_timing.admission_mode
                              if self.policy.snapshot_timing is not None else 'idle_only')
            remaining, quantile, reason = self._prewarm_forecast(wait, now, budget)
            # With a wide forecast, advance just the response relay. Reprice
            # the Tool independently on the next fresh preparation probe.
            split = False
            if (quantile == 'p25' and len(budget.get('estimates', ())) == 2
                    and self._gpu_response_remaining(wait, now) > budget['lead_seconds']):
                tool = budget['estimates'][0]['seconds']
                split = remaining > (tool['restore'] + tool['ready'] + tool['queue']
                                     + budget['margin_seconds'])
            return {**budget, 'remaining_seconds': remaining,
                    'early_runtime_only': split,
                    'forecast_sequence': wait.forecast_sequence,
                    'forecast_age_seconds': max(0., now - wait.gpu_response_observed_monotonic_s),
                    'forecast_rate_s_per_token': wait.forecast_rate,
                    'forecast_tokens_left': wait.forecast_tokens,
                    'forecast_median_s': wait.gpu_response_estimate_s,
                    'forecast_p25_s': wait.gpu_response_early_s,
                    'prewarm_quantile': quantile, 'prewarm_reason': reason,
                    'slack_seconds': remaining - budget['lead_seconds'],
                    'complete': wait.gpu_prewarm_complete,
                    'admission_mode': admission_mode,
                    'blocked': (bool(self._waiters) and admission_mode == 'idle_only')
                               or state.eviction_in_progress or state.migration_in_progress}

    def set_new_session_admission_blocked(self, blocked: bool) -> None:
        """Latch only new VM-pair admission; existing sessions must make progress."""
        with self._condition:
            self._new_session_admission_blocked = blocked
            if not blocked:
                self._paused_for_creation = None
            self._signal_admission_waiters_locked()
            self._condition.notify_all()

    def creation_watermark_blocked(self) -> bool:
        """Permit one ordinary capacity check after a successful pressure pause.

        Caller holds the admission condition. Never subtract estimated relief
        from the charge. A pending restore or response ends the opportunity.
        """
        if not self._new_session_admission_blocked or self.resident_capacity_accounting:
            return False
        victim = self._sessions.get(self._paused_for_creation)
        return (victim is None or victim.response_ready or not victim.model_waits
                or (victim.lifecycle.resident and (victim.runtime_lifecycle is None
                                                  or victim.runtime_lifecycle.resident))
                or any(w.session_id == victim.session_id and w.wait_class == 'restore'
                       and (not self._target_creation or not w.speculative)
                       for w in self._waiter_requests.values()))

    def register(self, session_id: str, lifecycle: Pausable) -> SessionState:
        with self._condition:
            self._sessions[session_id] = SessionState(session_id, lifecycle, last_used=time.monotonic())
            return self._sessions[session_id]

    def register_runtime(
        self, session_id: str, lifecycle: Pausable, *,
        before_pair_pause: Callable[[], None] | None = None,
        before_pause: Callable[[], None] | None = None,
    ) -> None:
        with self._condition:
            self._sessions[session_id].runtime_lifecycle = lifecycle
            self._sessions[session_id].pair_before_pause = before_pair_pause
            self._sessions[session_id].runtime_before_pause = before_pause

    def begin_model_wait(self, session_id: str, wait_id: str) -> None:
        now = time.monotonic()
        with self.demand.progress_lock:
            state = self._sessions[session_id]
            state.check_checkpoint()
            if wait_id in state.model_waits or wait_id in state.completed_model_waits:
                return
            # Concurrent model calls prove that single-thread quiescence cannot
            # authorize pausing this shared Runtime. Keep Tool reclamation.
            state.shared_runtime |= bool(state.model_waits)
            state.model_waits[wait_id] = ModelWait(now)
            state.response_ready = False
            state.eviction_eligible = True
            state.last_used = now
            state.snapshot_next_use_revision += 1
            revision = state.snapshot_next_use_revision
            self._condition.notify_all()
        self._publish_snapshot_next_use(state, None, revision)

    def protect_shared_runtime(self, session_id: str) -> bool:
        """An individual child's wait never establishes whole-Runtime idleness."""
        with self.demand.progress_lock:
            state = self._sessions[session_id]
            changed = not state.shared_runtime
            state.shared_runtime = True
            while state.eviction_in_progress or state.migration_in_progress:
                self._condition.wait()
            self._condition.notify_all()
            return changed

    def observe_gpu_signal(self, session_id: str, wait_id: str, event: dict) -> dict:
        """Use explicit, expiring current-response forecasts.

        The caller consumes the signal stream independently of Runtime residency.
        ``signal_age_seconds`` may include transport lag measured by that caller;
        Only response_forecast supplies a remaining response time.
        These estimates are heuristic scheduling inputs, not completion deadlines.
        """
        result = {"accepted": False, "should_prewarm": False}
        if not self.policy.consumes_gpu_signals:
            return {**result, "reason": "gpu_policy_disabled"}
        state = self._sessions.get(session_id)
        if state is None or state.checkpoint_failure or wait_id in state.completed_model_waits:
            return {**result, "reason": "request_not_waiting"}
        received = time.monotonic()

        def apply():
            state = self._sessions.get(session_id)
            wait = state.model_waits.get(wait_id) if state else None
            if wait is None:
                return {**result, "reason": "request_not_waiting"}, None
            if (event.get("session_id", session_id) != session_id
                    or event.get("request_id", wait_id) != wait_id):
                return {**result, "reason": "request_identity_mismatch"}, None
            phase, role = event.get("event"), event.get("role")
            if role not in {"A", "P", "D"}:
                return {**result, "reason": "unknown_engine_role"}, None
            # The transport supplies the feed sequence when available. A replayed
            # event must not renew an old estimate or repeat a prewarm action.
            engine = str(event.get("engine_id", role))
            sequence = event.get("signal_sequence")
            if sequence is not None:
                if type(sequence) is not int or sequence < 0:
                    raise ValueError("GPU signal_sequence must be a nonnegative integer")
                if sequence <= wait.gpu_signal_sequences.get(engine, -1):
                    return {**result, "reason": "duplicate_or_stale_signal"}, None
                wait.gpu_signal_sequences[engine] = sequence
            now = time.monotonic()
            previous_remaining = self._gpu_response_remaining(wait, now)
            previously_protected = self._gpu_prewarm_protected(wait, now, state)
            previously_requested = wait.gpu_prewarm_requested
            # Native queue refreshes and response forecasts are independent
            # streams. Alternating message names do not mean the request changed
            # phase, and must not wake all admission waiters or recheck pressure.
            if phase == 'response_forecast':
                signature = (role, engine, event.get('phase'))
                phase_changed = wait.gpu_forecast_phase != signature
                wait.gpu_forecast_phase = signature
            else:
                signature = (role, engine, str(phase), event.get('layer'))
                phase_changed = wait.gpu_native_phase != signature
                wait.gpu_native_phase = signature
            if phase == "response_forecast":
                estimate, validity = event.get("remaining_s"), event.get("valid_for_s")
                age = event.get("signal_age_seconds", 0.)
                if type(age) not in (int, float) or not math.isfinite(age) or age < 0:
                    raise ValueError("GPU signal_age_seconds must be finite and nonnegative")
                valid = (
                    event.get("forecast_protocol") == response_forecast.PROTOCOL
                    and event.get("target") == "native_response_ready"
                    and event.get("source") == response_forecast.SOURCE
                    and event.get("output_length_source") == response_forecast.LENGTH_SOURCE
                    and event.get("phase") in {"queued", "decoding"}
                    and type(estimate) in (int, float) and math.isfinite(estimate) and estimate >= 0
                    and type(validity) in (int, float) and math.isfinite(validity) and validity > 0
                )
                wait.gpu_response_estimate_s = float(estimate) if valid else None
                wait.forecast_sequence = sequence
                wait.forecast_rate = event.get('rate_s_per_token')
                wait.forecast_tokens = event.get('estimated_tokens_left')
                early = event.get('remaining_p25_s')
                wait.gpu_response_early_s = (float(early) if valid and type(early) in (float, int)
                    and 0 <= early <= estimate else None)
                wait.gpu_response_observed_monotonic_s = received - age
                wait.gpu_response_valid_for_s = min(validity, self.policy.gpu_signal_max_age_seconds) if valid else 0.
            elif phase_changed and phase in {"queued", "prefill_start", "first_token", "finish"}:
                # A native boundary invalidates the previous phase's ETA. A
                # queue-rank refresh is not a boundary: keep the current forecast
                # with its original timestamp and expiry. Clearing it on every
                # refresh makes the following forecast spuriously reclaimable.
                wait.gpu_response_estimate_s = None
            remaining = self._gpu_response_remaining(wait, now)
            budget = self._snapshot_budget(state)
            preparation, quantile, reason = self._prewarm_forecast(wait, now, budget)
            due = (self.policy.gpu_prewarm == "eta" and preparation is not None
                   and (self.snapshot_costs is None or bool(budget['estimates']))
                   and preparation <= budget['lead_seconds'])
            wait.gpu_prewarm_requested = due
            result["should_prewarm"] = due and not wait.gpu_prewarm_complete
            result["prewarm_trigger"] = "response_forecast" if due else None
            reclaim_budget = None
            if (getattr(state.lifecycle, 'uses_tool_warm', False)
                    or getattr(state.lifecycle, 'uses_encoded_storage', False)):
                # Protection from eviction does not erase the storage deadline.
                # Storage and reclaim must price the same pair for this signal.
                times = [self._gpu_response_remaining(w, now) for w in state.model_waits.values()]
                pair_remaining = None
                if times and None not in times:
                    reclaim_budget = self._snapshot_budget(state, reclaim=True)
                    pair_remaining = max(0., min(times) - reclaim_budget['lead_seconds'])
            else:
                pair_remaining = self._pair_response_remaining(state, now)
            next_use_deadline = now + pair_remaining if pair_remaining is not None else None
            expires_at = min(
                (w.gpu_response_observed_monotonic_s + w.gpu_response_valid_for_s
                 for w in state.model_waits.values()), default=now,
            ) if pair_remaining is not None else None
            state.snapshot_next_use_revision += 1
            next_use_revision = state.snapshot_next_use_revision
            threshold = self.policy.gpu_reclaim_min_remaining_seconds
            if self.policy.snapshot_cost_aware_reclaim:
                if reclaim_budget is None:
                    reclaim_budget = self._snapshot_budget(state, reclaim=True)
                threshold = reclaim_budget['reclaim_threshold_seconds']
            previously_reclaimable = (not previously_protected and previous_remaining is not None
                                     and previous_remaining >= threshold)
            protected = self._gpu_prewarm_protected(wait, now, state)
            reclaimable = (not protected and remaining is not None
                           and remaining >= threshold)
            eligibility_changed = previously_reclaimable != reclaimable
            protection_changed = previously_protected != protected
            # A forecast changes reclaim eligibility only for GPU-aware
            # reclamation. ETA preparation with wait-aware reclaim must not
            # add token-driven eviction sweeps to the normal pressure path.
            should_recheck_pressure = (
                self.policy.eviction is EvictionPolicy.GPU_AWARE_PRESSURE
                and phase == "response_forecast" and eligibility_changed and reclaimable)
            frequent = phase in {"queued", "response_forecast"}
            should_log = (not frequent or phase_changed or eligibility_changed or protection_changed
                          or due or now - self._gpu_last_queued_log_monotonic_s >= 1.)
            suppressed = 0
            if should_log:
                suppressed = self._gpu_queued_logs_suppressed
                self._gpu_queued_logs_suppressed = 0
                self._gpu_last_queued_log_monotonic_s = now
            else:
                self._gpu_queued_logs_suppressed += 1
            self._gpu_signal_counts[str(phase)] += 1
            self._gpu_policy_log_count += int(should_log)
            self._gpu_policy_log_suppressed_total += int(not should_log)
            self._gpu_pressure_recheck_count += int(should_recheck_pressure)
            # Native/forecast phase names are diagnostic state, not available
            # memory. Wake accounting only when the usable decision changes.
            # A missing or expired ETA cannot supply a new reclaim candidate.
            if (eligibility_changed or protection_changed
                    or previously_requested != wait.gpu_prewarm_requested):
                self._gpu_progress_notification_count += 1
                self._condition.notify_all()
            response = {**result, "accepted": True, "phase": phase,
                        "phase_changed": phase_changed,
                        "should_recheck_pressure": should_recheck_pressure,
                        "should_log": should_log,
                        "queued_observations_suppressed": suppressed,
                        "estimated_response_remaining_seconds": remaining,
                        "preparation_remaining_seconds": preparation,
                        "prewarm_quantile": quantile, "prewarm_reason": reason,
                        "prewarm_requested": wait.gpu_prewarm_requested,
                        **({'snapshot_budget': budget, 'reclaim_threshold_seconds': threshold}
                           if self.snapshot_costs is not None else {})}
            return response, (state, next_use_deadline, next_use_revision, expires_at)

        # Share a single admission-lock handoff among callbacks already waiting.
        # No batching timer. Each session's caller publishes its own metadata
        # outside the global lock before consuming its next signal.
        future = Future()
        with self._gpu_updates_lock:
            leader = not self._gpu_updates
            self._gpu_updates.append((future, apply))
        if leader:
            with self.demand.progress_lock:
                with self._gpu_updates_lock:
                    batch, self._gpu_updates = self._gpu_updates, []
                for pending, update in batch:
                    try:
                        pending.set_result(update())
                    except Exception as exc:
                        pending.set_exception(exc)
        response, publication = future.result()
        if publication is not None:
            self._publish_snapshot_next_use(*publication)
        return response

    def gpu_signal_metrics(self) -> dict[str, Any]:
        """Return aggregate acceptance/logging counts, including the final tail."""
        with self._condition:
            return {
                "accepted_by_phase": dict(self._gpu_signal_counts),
                "accepted_total": sum(self._gpu_signal_counts.values()),
                "policy_log_records": self._gpu_policy_log_count,
                "policy_log_records_suppressed": self._gpu_policy_log_suppressed_total,
                "queued_suppressed_since_last_record": self._gpu_queued_logs_suppressed,
                "pressure_rechecks": self._gpu_pressure_recheck_count,
                "progress_notifications": self._gpu_progress_notification_count,
            }

    def wait_for_gpu_prewarm(self, session_id: str, wait_id: str, *, claim: bool = False) -> bool:
        """Revalidate ETA after checkpoint waits and immediately before restore."""
        with self.demand.progress_lock:
            while True:
                state = self._sessions.get(session_id)
                wait = state.model_waits.get(wait_id) if state else None
                if wait is None or state.checkpoint_failure or state.tool_active or wait.gpu_prewarm_complete:
                    return False
                budget = self._snapshot_budget(state)
                remaining, _, _ = self._prewarm_forecast(wait, time.monotonic(), budget)
                if self.snapshot_costs is not None and not budget['estimates']:
                    return False
                lead = budget['lead_seconds']
                if ((not wait.gpu_prewarm_requested and self.snapshot_costs is None) or remaining is None
                        or remaining > lead):
                    return False
                if self.snapshot_costs is not None and (
                        state.response_ready or (self._waiters
                            and self.policy.snapshot_timing.admission_mode == 'idle_only')):
                    return False
                if not state.eviction_in_progress and not state.migration_in_progress:
                    if claim:
                        wait.gpu_prewarm_started = True
                        if wait.prewarm_started_at is None:
                            wait.prewarm_started_at = time.monotonic()
                    return True
                if claim:
                    return False
                self._condition.wait(timeout=.1)

    def complete_gpu_prewarm(self, session_id: str, wait_id: str) -> None:
        with self.demand.progress_lock:
            state = self._sessions.get(session_id)
            wait = state.model_waits.get(wait_id) if state else None
            if wait is not None:
                wait.gpu_prewarm_complete = True
                wait.prewarm_ready_at = time.monotonic()

    def _gpu_response_remaining(self, state: ModelWait, now: float) -> float | None:
        if state.gpu_response_estimate_s is None or state.gpu_response_observed_monotonic_s is None:
            return None
        age = max(0.0, now - state.gpu_response_observed_monotonic_s)
        if age >= state.gpu_response_valid_for_s:
            return None
        return max(0.0, state.gpu_response_estimate_s - age)

    def _prewarm_forecast(
        self, wait: ModelWait, now: float, budget: dict,
    ) -> tuple[float | None, str | None, str]:
        """Select only the restore deadline. Never change eviction or storage scoring."""
        if self.policy.gpu_prewarm != 'eta':
            return None, None, 'disabled'
        remaining = self._gpu_response_remaining(wait, now)
        if remaining is None:
            return None, None, 'unavailable'
        timing = self.policy.snapshot_timing
        if not timing or timing.prewarm_forecast == 'median':
            return remaining, 'median', 'fixed'
        if wait.gpu_response_early_s is None:
            return remaining, 'median', 'p25_unavailable'
        reason = 'fixed'
        if timing.prewarm_forecast == 'pressure':
            if not budget['estimates']:
                return remaining, 'median', 'resident'
            # Memory pressure calls for keeping released RAM available. It
            # does not establish that a restore needs an earlier deadline.
            # Advance only when measured admission waiting dominates service;
            # otherwise the normal lead already covers queue and readiness.
            if budget['queue_median_sum_seconds'] > budget['restore_seconds']:
                return self._early_remaining(wait, now), 'p25', 'queue_dominates'
            if self._new_session_admission_blocked:
                reason = 'high_watermark'
            elif self._prewarm_pressure_tickets:
                reason = 'admission_pressure'
            else:
                reason = 'no_pressure'
            return remaining, 'median', reason
        return self._early_remaining(wait, now), 'p25', reason

    @staticmethod
    def _early_remaining(wait: ModelWait, now: float) -> float:
        age = max(0., now - wait.gpu_response_observed_monotonic_s)
        return max(0., wait.gpu_response_early_s - age)

    def _pair_response_remaining(self, state: SessionState, now: float) -> float | None:
        values = []
        for wait in state.model_waits.values():
            remaining = self._gpu_response_remaining(wait, now)
            if remaining is None or self._gpu_prewarm_protected(wait, now, state):
                return None
            values.append(remaining)
        return min(values) if values else None

    def _gpu_prewarm_protected(self, wait: ModelWait, now: float, state: SessionState | None = None) -> bool:
        # All forecast variants use the same median for resident protection.
        if wait.gpu_prewarm_started:
            return True
        if self.policy.gpu_prewarm != "eta":
            return False
        remaining = self._gpu_response_remaining(wait, now)
        if remaining is None:
            return False
        timing = self.policy.snapshot_timing
        if state is None or timing is None:
            return remaining <= self.policy.gpu_prewarm_lead_seconds
        # Resident pairs have no restore or queue component. Avoid allocating
        # a detailed budget for each one on every victim scan.
        if (not state.eviction_in_progress and state.lifecycle.resident
                and (not self.policy.runtime_snapshot or state.shared_runtime
                     or state.runtime_lifecycle is None or state.runtime_lifecycle.resident)):
            return remaining <= timing.safety_margin_seconds
        return remaining <= self._snapshot_budget(state)['lead_seconds']

    @staticmethod
    def _snapshot_wait_outcome(wait: ModelWait, now: float) -> dict:
        with span('model_response.snapshot_outcome'):
            # Preparation can finish while the response is waiting for the
            # admission lock. Only count overlap up to actual receipt.
            started = wait.prewarm_started_at is not None and wait.prewarm_started_at <= now
            ready = wait.prewarm_ready_at is not None and wait.prewarm_ready_at <= now
            predicted = (wait.gpu_response_observed_monotonic_s + wait.gpu_response_estimate_s
                         if wait.gpu_response_estimate_s is not None
                         and wait.gpu_response_observed_monotonic_s <= now else None)
            return {'prewarm_started': started,
                    'prewarm_ready_before_response': ready,
                    'ready_lead_seconds': now - wait.prewarm_ready_at if ready else None,
                    'preparation_overlap_seconds': max(0., min(now, wait.prewarm_ready_at or now) - wait.prewarm_started_at)
                        if started else 0.,
                    'last_forecast_error_seconds': now - predicted if predicted is not None else None,
                    'forecast_information': response_forecast.SOURCE}

    def _publish_snapshot_next_use(
        self, state: SessionState, deadline: float | None, revision: int,
        expires_at: float | None = None,
    ) -> None:
        if not self.policy.snapshot_next_use_residency:
            return
        state.lifecycle.set_snapshot_next_use(deadline, revision, expires_at=expires_at)
        if state.runtime_lifecycle is not None and not state.shared_runtime:
            state.runtime_lifecycle.set_snapshot_next_use(deadline, revision, expires_at=expires_at)

    def complete_model_wait(self, session_id: str, wait_id: str, *, response_at: float | None = None) -> dict:
        with self.demand.progress_lock:
            state = self._sessions[session_id]
            wait = state.model_waits.pop(wait_id, None)
            if wait is None:
                return {}
            state.completed_model_waits.add(wait_id)
            state.response_ready = True
            # Authority stays here until the destination's native restore
            # finishes. Its speculative admission may already be queued.
            if state.peer_restore_waiter is not None:
                state.peer_restore_waiter.set()
            # An ETA restore can already own the lifecycle lock. Wake its
            # admission ticket before waiting for that same restore to finish.
            if self.restore_headroom('restore', False):
                for ticket, request in self._waiter_requests.items():
                    if request.speculative and request.session_id == session_id:
                        self._waiter_events[ticket].set()
            state.eviction_eligible = False
            state.snapshot_next_use_revision += 1
            revision = state.snapshot_next_use_revision
            # Admission may already have atomically claimed this waiting pair.
            # Let that checkpoint finish before the gateway publishes its
            # response; the response callback can then restore Runtime first.
            while state.eviction_in_progress:
                self._condition.wait()
            state.check_checkpoint()
            self._condition.notify_all()
        self._publish_snapshot_next_use(state, None, revision)
        # The detached wait can no longer be mutated by a forecast or restore.
        return self._snapshot_wait_outcome(wait, response_at) if response_at is not None else {}

    def unregister(self, session_id: str) -> None:
        with self._condition:
            self._sessions.pop(session_id, None)
            self._return_refresh_at = 0.
            self._memory_samples.pop(session_id, None)
            for key in list(self._restore_cost_keys):
                if key[0] == session_id:
                    self._restore_cost_keys.pop(key)
            for key in list(self.demand.claims):
                if key[0] == session_id:
                    self.demand.release(key)
            self._reservations.pop(session_id, None)
            self._capacity_claims.pop(session_id, None)
            self._resident_capacity_claims.pop(session_id, None)
            self.demand.reclaiming.pop((self.demand_scope, session_id), None)
            self._signal_admission_waiters_locked()
            self._condition.notify_all()

    def claim_migration(self, session_id: str) -> SessionState:
        """Fence a fully paused pair without dropping its wait or demand state."""
        with self._condition:
            state = self._sessions[session_id]
            if (state.tool_active or state.eviction_in_progress
                    or state.migration_in_progress or state.runtime_lifecycle is None):
                raise RuntimeError(f"session is not idle for migration: {session_id}")
            for vm in (state.lifecycle, state.runtime_lifecycle):
                # Read the transition marker without acquiring lifecycle locks
                # under the shared admission condition.
                marker = getattr(vm, '_state', None)
                if getattr(marker, 'value', marker) != 'swapped':
                    raise RuntimeError(f"migration requires both roles SWAPPED: {session_id}")
            if any(request.session_id == session_id
                   for request in self._waiter_requests.values()):
                raise RuntimeError(f"session has pending admission: {session_id}")
            if any(key[0] == session_id and key[1] in {'tool_admission', 'create', 'restore'}
                   for key in self.demand.claims):
                raise RuntimeError(f"session has an active admission claim: {session_id}")
            state.migration_in_progress = True
            return state

    def release_migration(self, session_id: str) -> None:
        with self._condition:
            state = self._sessions.get(session_id)
            if state is not None:
                state.migration_in_progress = False
            self._condition.notify_all()

    def handoff(self, session_id: str, target: 'PolicyCoordinator', *,
                memory_samples: dict | None = None) -> SessionState:
        """Move the existing state and scoped claims under their common lock.

        The caller owns the migration fence and has confirmed native restore.
        In particular this is not unregister/register: wait IDs, response-ready
        state, and claims belonging to another scope are preserved.
        """
        if self.demand is not target.demand:
            raise ValueError('session handoff requires one shared DemandLedger')
        with self._condition:
            state = self._sessions[session_id]
            if not state.migration_in_progress:
                raise RuntimeError('session handoff requires migration ownership')
            if target is self:
                return state
            if session_id in target._sessions:
                raise RuntimeError(f'duplicate target session: {session_id}')
            if any(r.session_id == session_id for r in self._waiter_requests.values()):
                raise RuntimeError('cannot hand off a pending admission waiter')
            samples = (memory_samples if memory_samples is not None
                       else self._memory_samples.get(session_id, {}))
            for key, claim in self.demand.claims.items():
                if key[0] != session_id or claim.scope != self.demand_scope:
                    continue
                self.demand._adjust_pending_upper_bound(claim.scope, 0, -claim.local_amount)
                target.demand._adjust_pending_upper_bound(target.demand_scope, 0, claim.local_amount)
                claim.scope = target.demand_scope
                claim.sample = samples.get(key[1])
                # Preserve the global baseline. Local history belongs to the
                # old NUMA node; the paused target starts with no local charge.
                claim.baseline = (claim.baseline[0], 0)
            for name in ('_reservations', '_capacity_claims', '_resident_capacity_claims'):
                source_values, target_values = getattr(self, name), getattr(target, name)
                if session_id in source_values:
                    target_values[session_id] = target_values.get(session_id, 0) + source_values.pop(session_id)
            self._memory_samples.pop(session_id, None)
            target._memory_samples[session_id] = samples
            target._sessions[session_id] = self._sessions.pop(session_id)
            self._return_refresh_at = target._return_refresh_at = 0.
            self._signal_admission_waiters_locked()
            target._signal_admission_waiters_locked()
            self._condition.notify_all()
            return state

    def set_tool_active(self, session_id: str, active: bool) -> None:
        with timed_lock(self.demand.progress_lock, 'admission.set_tool_active'):
            state = self._sessions[session_id]
            # Victim selection claims a session before dropping the coordinator
            # lock for the blocking Cube checkpoint.  A new Tool operation (or
            # final validation) must wait for that already-committed eviction,
            # then restore through the normal managed path.
            while active and (state.eviction_in_progress or state.migration_in_progress):
                self._condition.wait()
            if active:
                state.check_checkpoint()
            state.tool_active = active
            state.eviction_eligible = not active
            state.last_used = time.monotonic()
            self._condition.notify_all()

    def set_tool_active_if_registered(self, session_id: str, active: bool) -> bool:
        """Update a late cleanup callback without reviving a closed session."""
        with self._condition:
            state = self._sessions.get(session_id)
            if state is None:
                return False
            while active and (state.eviction_in_progress or state.migration_in_progress):
                self._condition.wait()
            state.tool_active = active
            state.eviction_eligible = not active
            state.last_used = time.monotonic()
            self._condition.notify_all()
            return True

    def claim_memory_return(self, session_id: str) -> bool:
        """Atomically keep Tool admission and an idle NUMA return apart."""
        with self._condition:
            state = self._sessions.get(session_id)
            if (
                state is None
                or state.tool_active
                or state.eviction_in_progress
                or state.migration_in_progress
                or (session_id, "tool_admission") in self.demand.claims
            ):
                return False
            state.eviction_in_progress = True
            return True

    def release_memory_return(self, session_id: str) -> None:
        with self._condition:
            state = self._sessions.get(session_id)
            if state is not None:
                state.eviction_in_progress = False
            self._condition.notify_all()

    @operation('admission.small_bypass')
    def begin_unaccounted_tool(
        self, session_id: str, *, already_active: bool = False,
    ) -> float:
        """Protect a configured tiny Tool without adding a demand claim."""
        started = time.monotonic()
        if already_active:
            return 0.0
        with timed_lock(self.demand.progress_lock, 'admission.begin_condition'):
            state = self._sessions[session_id]
            while state.eviction_in_progress or state.migration_in_progress:
                with span('admission.eviction_wait'):
                    self._condition.wait()
            state.check_checkpoint()
            state.tool_active = True
            state.eviction_eligible = False
            state.last_used = time.monotonic()
            self._condition.notify_all()
        return time.monotonic() - started

    @operation('admission.begin')
    def begin_tool_admission(self, session_id: str, amount_mib: int,
                             timeout_s: float, *, total_mib: int | None = None,
                             already_active: bool = False) -> float:
        """Reserve Tool growth after the caller has chosen its allocation tier.

        The caller marks the session active before restore and routing.  Keep
        that protection while ``acquire`` waits so another admission cannot
        select this resident Tool as a victim.
        """
        observations = (
            self._admission_snapshot(
                amount_mib * MIB,
                (amount_mib if total_mib is None else total_mib) * MIB,
                existing_progress=True,
            )
            if amount_mib or (total_mib is not None and total_mib != 0)
            else (None, None, None)
        )
        if already_active:
            try:
                return self.acquire(
                    session_id, amount_mib, timeout_s, total_mib=total_mib,
                    progress_entrance=True, _observations=observations,
                )
            except Exception:
                self.set_tool_active(session_id, False)
                raise
        # For an already-resident Tool below LOW, victim selection cannot be
        # needed before this admission.  Mark it active and enqueue/commit its
        # growth while retaining one recursive acquisition of the shared
        # condition, eliminating a scheduling gap and a second lock convoy.
        with timed_lock(self.demand.progress_lock, 'admission.begin_condition'):
            state = self._sessions[session_id]
            while state.eviction_in_progress or state.migration_in_progress:
                with span('admission.eviction_wait'):
                    self._condition.wait()
            state.check_checkpoint()
            with span('admission.active_update'):
                state.tool_active = True
                state.eviction_eligible = False
                state.last_used = time.monotonic()
                self._condition.notify_all()
            try:
                return self.acquire(
                    session_id, amount_mib, timeout_s, total_mib=total_mib,
                    progress_entrance=True, _observations=observations,
                )
            except Exception:
                state.tool_active = False
                state.eviction_eligible = True
                state.last_used = time.monotonic()
                self._condition.notify_all()
                raise

    def tool_active(self, session_id: str) -> bool:
        with self._condition:
            return self._sessions[session_id].tool_active

    def set_eviction_eligible(self, session_id: str, eligible: bool) -> None:
        with self._condition:
            state = self._sessions[session_id]
            state.eviction_eligible = eligible
            state.last_used = time.monotonic()

    def register_memory(self, session_id, *, tool, lifecycle):
        """Readers return total and home-node charges for stable VM leaves."""
        with self._condition:
            self._memory_samples[session_id] = {'tool_admission': tool,
                                               'create': lifecycle, 'restore': lifecycle}
            # Placement may reserve the pair before the session registers its
            # empty, stable leaves. Bind that existing claim without reserving
            # again; observed creation growth then reduces pending demand.
            claim = self.demand.claims.get((session_id, 'create'))
            if claim is not None:
                claim.sample = lifecycle
                claim.baseline = lifecycle()

    def bind_tool_memory(self, session_id):
        started = time.monotonic()
        cpu_started = time.thread_time()
        timing = {'sample_seconds': 0.0, 'lookup_lock_wait_seconds': 0.0,
                  'lookup_lock_hold_seconds': 0.0,
                  'publish_lock_wait_seconds': 0.0,
                  'publish_lock_hold_seconds': 0.0}
        def finished(status):
            return {**timing, 'status': status,
                    'service_seconds': time.monotonic() - started,
                    'thread_cpu_seconds': time.thread_time() - cpu_started}
        key = (session_id, 'tool_admission')
        # These are speculative object lookups only.  CPython dictionary reads
        # retain strong references, and the publish section below revalidates
        # both claim identity and its unbound state under the policy condition.
        # Taking the domain-wide condition here added a second lock convoy to
        # every Tool request at 1280+ concurrency without protecting a write.
        lookup_started = time.monotonic()
        claim = self.demand.claims.get(key)
        sample = self._memory_samples.get(session_id, {}).get('tool_admission')
        already_bound = claim is not None and claim.sample is not None
        timing['lookup_snapshot_seconds'] = time.monotonic() - lookup_started
        if claim is None or sample is None or already_bound:
            return finished('no_claim' if claim is None else
                            'no_sampler' if sample is None else 'already_bound')
        # Kernel NUMA accounting can block. Keep the nominal reservation
        # charged while reading, so other sessions can still make progress.
        sample_started = time.monotonic()
        baseline = sample()
        publish_started = time.monotonic()
        timing['sample_seconds'] = publish_started - sample_started
        status = 'claim_changed'
        # Publish baseline before sampler.  An exact-demand reader that races
        # between those assignments still sees an unbound claim and charges its
        # full nominal reservation.  Once sampler is visible, baseline is
        # already complete.  Removed/replaced claims fail the identity check;
        # exact readers also compare their frozen identity/fields and fall back
        # to the nominal bound when either changed.  No shared-condition write
        # is needed, and waiters already poll while nominal charge is retained.
        if self.demand.claims.get(key) is claim and claim.sample is None:
            claim.baseline = baseline
            claim.sample = sample
            status = 'bound'
        timing['publish_snapshot_seconds'] = time.monotonic() - publish_started
        return finished(status)

    def pressure(self, additional_bytes: int = 0) -> bool:
        physical, global_sample, pending = self._admission_snapshot(
            additional_bytes, additional_bytes,
            existing_progress=False,
        )
        with self._condition:
            return bool(self._pressure_reasons(
                additional_bytes, physical_observation=physical,
                global_observation=global_sample,
                pending_observation=pending,
            ))

    def _admission_observations(
        self,
    ) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
        if self.resident_capacity_accounting:
            return None, None
        with span('admission.physical_sample'):
            physical = self.demand.sample_concurrently(
                ('physical', self.demand_scope), self.physical_sample,
            )
        with span('admission.global_sample'):
            global_sample = self.demand.sample_concurrently(
                ('global', None), self.demand.sample,
            )
        return physical, global_sample

    def _local_budget(self, existing_progress: bool, restore_headroom: bool) -> int:
        # Crossing HIGH must never unlock more Tool capacity. Allow a single
        # progress claim when no reservation can finish and release capacity.
        if restore_headroom or (existing_progress and (
                self.policy.defer_tool_reclaim or not self._reservations)):
            return self.progress_budget_bytes
        return self.budget_bytes

    def _pending_observation_needed(
        self, additional_bytes: int, total_bytes: int, *,
        existing_progress: bool, restore_headroom: bool = False,
        physical_observation: tuple[int, int],
        global_observation: tuple[int, int],
    ) -> bool:
        """Return an unlocked prefetch hint; the later locked check is final."""
        used = physical_observation[0]
        effective_budget = self._local_budget(existing_progress, restore_headroom)
        base_local = (
            used + additional_bytes
            + self.operation_headroom_bytes
        )
        base_global = (
            global_observation[0] + self.demand.margin
            + total_bytes + self.operation_headroom_bytes
        )
        base_rejects = (
            (base_local > effective_budget
             and not (existing_progress and additional_bytes == 0))
            or base_global > self.demand.capacity
        )
        if base_rejects:
            # Existing pending claims are nonnegative; exact reads cannot make
            # this request fit when resident/base demand already rejects it.
            # A queued creation can have a different charge, though, and the
            # FIFO/progress selector must not start its own repeated scan after
            # the lock is entered. Prefetch once whenever queue selection may
            # need the same claim observation.
            return bool(
                self.demand.claims and self._waiter_requests.creation_count
            )
        local_charge_upper = (
            used
            + self.demand.pending_upper_bound(self.demand_scope)
            + additional_bytes
            + self.operation_headroom_bytes
        )
        global_charge_upper = (
            global_observation[0] + self.demand.pending_upper_bound()
            + self.demand.margin + total_bytes + self.operation_headroom_bytes
        )
        return (
            local_charge_upper > effective_budget
            or global_charge_upper > self.demand.capacity
        )

    def _admission_snapshot(
        self, additional_bytes: int, total_bytes: int, *,
        existing_progress: bool, restore_headroom: bool = False,
    ) -> tuple[tuple[int, int] | None, tuple[int, int] | None, dict | None]:
        physical, global_sample = self._admission_observations()
        if physical is None or global_sample is None:
            return physical, global_sample, None
        # Queue-head selection also evaluates an older creation, whose charge
        # can exceed this Tool request. Carry one shared exact observation into
        # the lock whenever such a mixed queue exists so selection never starts
        # repeated sample/reacquire cycles under contention.
        queued_creation = bool(
            not restore_headroom and self.demand.claims
            and self._waiter_requests.creation_count
        )
        needs_exact = queued_creation or self._pending_observation_needed(
            additional_bytes, total_bytes,
            existing_progress=existing_progress, restore_headroom=restore_headroom,
            physical_observation=physical,
            global_observation=global_sample,
        )
        if not needs_exact:
            return physical, global_sample, None
        pending = self.demand.pending_observation(progress=existing_progress or restore_headroom)
        physical, global_sample = self._admission_observations()
        return physical, global_sample, pending

    def _physical_sample_locked(self) -> tuple[int, int]:
        with span('admission.physical_sample'):
            return self.demand.sample_without_condition(
                ('physical', self.demand_scope), self.physical_sample,
            )

    def _global_sample_locked(self) -> tuple[int, int]:
        with span('admission.global_sample'):
            return self.demand.sample_without_condition(
                ('global', None), self.demand.sample,
            )

    def projected_local_commitment(self, additional_mib: int = 0) -> int:
        """Return LOCAL usage plus still-unmaterialized LOCAL reservations."""
        with self._condition:
            _, pending = self.demand.pending_breakdown_without_condition(self.demand_scope)
            used, _available = self._physical_sample_locked()
            return (
                max(used, sum(self._capacity_claims.values()))
                + pending
                + additional_mib * MIB
                + self.operation_headroom_bytes
            )

    @operation('admission.routing_commitment')
    def local_commitment_exceeds(self, additional_mib: int, limit_bytes: int) -> bool:
        """Avoid per-claim reads when even the nominal upper bound fits."""
        with span('admission.physical_sample'):
            physical = self.demand.sample_concurrently(
                ('physical', self.demand_scope), self.physical_sample,
            )
        with self.demand.progress_lock:
            used, _available = physical
            upper = (max(used, sum(self._capacity_claims.values()))
                     + self.demand.pending_upper_bound(self.demand_scope)
                     + additional_mib*MIB + self.operation_headroom_bytes)
            if upper <= limit_bytes:
                self.demand.pending_upper_bound_fast_path_count += 1
                return False
        pending_observation = self.demand.pending_observation(progress=True)
        with span('admission.physical_sample'):
            physical = self.demand.sample_concurrently(
                ('physical', self.demand_scope), self.physical_sample,
            )
        with self.demand.progress_lock:
            _, pending = self.demand.pending_from_observation_locked(
                self.demand_scope, pending_observation,
            )
            used, _available = physical
            return (
                max(used, sum(self._capacity_claims.values()))
                + pending + additional_mib * MIB
                + self.operation_headroom_bytes
            ) > limit_bytes

    def restore_headroom(self, wait_class: str, speculative: bool) -> bool:
        timing = self.policy.snapshot_timing
        return (wait_class == 'restore' and not speculative
                and timing is not None and timing.demand_restore_headroom)

    def _return_working_set(self, role, vm) -> int:
        """Use the last saved footprint, bounded by recent ready VMs plus margin."""
        configured = getattr(vm, 'configured_memory_bytes', None)
        saved = getattr(vm, 'checkpoint_charge_bytes', None)
        recent = self._ready_charge_quantile.get((role, configured))
        bound = self._return_growth_bytes + (recent or 0)
        target = min(saved, bound) if saved and recent is not None else saved or bound
        return min(target, configured) if configured else target

    def _return_headroom_locked(self) -> int:
        """Estimate only still-unfunded returns. Never read cgroups here."""
        now = time.monotonic()
        if now < self._return_refresh_at:
            return self._return_headroom_bytes
        timing = self.policy.snapshot_timing
        limit = timing.prewarm_memory_budget_mib * MIB
        growth = 0.
        settle = timing.initial_restore_seconds + timing.safety_margin_seconds
        for state in self._sessions.values():
            tool = state.lifecycle
            runtime = state.runtime_lifecycle if self.policy.runtime_snapshot and not state.shared_runtime else None
            if tool.resident and (runtime is None or runtime.resident) and not state.recent_restores:
                continue
            swapped = 0
            horizon = 0.
            for role, vm in (('tool', tool), ('runtime', runtime)):
                if vm is None or role == state.restoring_role:
                    continue  # The restore claim already covers this role.
                if vm.resident:
                    sample = state.recent_restores.get(role)
                    if sample is None:
                        continue
                    observed, charge = sample
                    weight = 1. - (now - observed) / settle
                    if weight <= 0:
                        state.recent_restores.pop(role)
                    else:
                        residual = weight * (self._return_working_set(role, vm) - charge)
                        if role == 'tool':
                            # A small Tool claim only covers part of fault-in.
                            claim = self.demand.claims.get((state.session_id, 'tool_admission'))
                            if claim is not None:
                                residual -= min(claim.local_amount, claim.amount)
                        growth += max(0, residual)
                elif getattr(vm, '_state', 'swapped') == 'swapped':
                    # NEW, CREATING and CHECKPOINTING are not freed working sets.
                    swapped += self._return_working_set(role, vm)
                    horizon += sum(self.snapshot_costs.reclaim_costs(
                        self.snapshot_cost_key(state.session_id, role)))
            if not swapped:
                continue
            # Concurrent calls share the same VM. A missing forecast or a
            # response already delivered implies an immediately possible return.
            eta = math.inf
            for wait in state.model_waits.values() if not state.response_ready else ():
                remaining = self._gpu_response_remaining(wait, now)
                if remaining is not None:
                    eta = min(eta, self._early_remaining(wait, now)
                              if wait.gpu_response_early_s is not None else remaining)
            # Fund all returns due within one measured replacement cycle.
            # A second cycle gives time to reclaim again. Do not hold a
            # fraction of every distant return throughout a long model queue.
            horizon = max(horizon, timing.poll_interval_seconds)
            if eta == math.inf or eta <= horizon:
                growth += swapped
            elif eta < 2 * horizon:
                growth += swapped * (2 - eta / horizon)
            if growth >= limit:
                break
        self._return_headroom_bytes = min(limit, math.ceil(growth))
        self._return_refresh_at = now + timing.poll_interval_seconds
        return self._return_headroom_bytes

    def creation_headroom(self, session_id: str) -> tuple[int, int]:
        """Fixed and dynamic margins shared by NUMA ranking and final admission."""
        fixed = self.startup_headroom_bytes
        if fixed and not self._startup_headroom_needed(session_id):
            fixed = 0
        return fixed, self._return_headroom_locked() if self._return_growth_bytes else 0

    def _request_charges(self, request: AdmissionRequest) -> tuple[int, int]:
        extra = sum(self.creation_headroom(request.session_id)) if request.wait_class == 'create' else 0
        total = request.amount_bytes if request.total_bytes is None else request.total_bytes
        return request.amount_bytes + extra, total + extra

    def _queued_pressure_locked(self, request, physical, global_sample, pending, info=None):
        local, total = self._request_charges(request)
        return self._pressure_reasons(
            local, total_bytes=total, capacity_claim=request.capacity_claim,
            existing_progress=request.wait_class == 'tool_admission',
            restore_headroom=self.restore_headroom(request.wait_class, request.speculative),
            physical_observation=physical, global_observation=global_sample,
            pending_observation=pending, admission_info=info,
        )

    @staticmethod
    def _global_pressure(reasons):
        return not {'global_memory_budget', 'host_free_floor',
                    'sustained_memory_congestion'}.isdisjoint(reasons)

    def blocked_demand_pressure(self) -> str | None:
        """Identify which budget the next runnable admission needs to relieve."""
        physical, global_sample, pending = self._admission_snapshot(
            0, 0, existing_progress=True,
        )
        with self._condition:
            head = self._admission_head_locked(physical, global_sample, pending)
            if head is None:
                # No operation is waiting. Model events may still reclaim at
                # HIGH or at the emergency floor, without pricing a fictitious VM.
                if physical is None:
                    return None
                if global_sample[1] < self.demand.free_floor:
                    return 'global'
                if physical[0] >= self.budget_bytes or physical[1] < self.emergency_free_bytes:
                    return 'local'
                return None
            reasons = self._queued_pressure_locked(
                self._waiter_requests[head], physical, global_sample, pending)
            if self._global_pressure(reasons):
                return 'global'
            return 'local' if reasons else None

    def blocked_creation(self, info: dict, *, low_bytes: int | None = None,
                         requester: str = '') -> str | None:
        """Measure the actual head's shortage, including outstanding commitments.

        Ordinary creation never borrows the demand-restore reserve. Revalidate
        after unlocked sampling: a placement ticket can time out in 200 ms.
        """
        if (not self._waiter_requests.creation_count or self._target_creation
                or not self.policy.snapshot_cost_aware_reclaim):
            return None
        sampled = self._admission_snapshot(0, 0, existing_progress=False)
        with self._condition:
            ticket = self._admission_head_locked(*sampled)
            req = self._waiter_requests.get(ticket)
            if requester and (req is None or req.session_id != requester):
                # A progress request can bypass creation during sampling.
                # Avoid falling through to an unrestricted synchronous save
                # on behalf of the displaced creation ticket.
                if any(r.session_id == requester and r.wait_class == 'create'
                       for r in self._waiter_requests.values()):
                    info['displaced'] = True
                return None
            if req is None or req.wait_class != 'create':
                return None
            info['ticket'] = ticket
            state = {}
            self._queued_pressure_locked(req, *sampled, info=state)
            if (self._waiter_requests.get(ticket) is not req
                    or 'checked_charge_bytes' not in state):
                return None
            local = max(state['checked_charge_bytes'] - state['effective_budget_bytes'],
                        state['emergency_free_bytes'] - state['local_available_bytes'])
            # Once HIGH is latched, fitting the ordinary budget alone is not
            # sufficient. The controller clears the latch at the actual LOW.
            if low_bytes is not None and self.creation_watermark_blocked():
                local = max(local, state['local_used_bytes'] - low_bytes)
            # Relieving a local deficit also helps the global ledger. Never
            # add the two deficits or count another node's RAM as local.
            gap = local if local > 0 else state['global_deficit_bytes']
            if gap <= 0:
                return None
            info.update(gap_bytes=gap, scope='local' if local > 0 else 'global')
            return req.session_id

    def resource_feedback(self) -> dict:
        """Read the existing LOCAL admission ledger; never add a second queue."""
        physical, global_sample, pending = self._admission_snapshot(
            0, 0, existing_progress=True,
        )
        if physical is None:
            physical = self.physical_sample()
        with self._condition:
            if not self._waiters:
                return {'memory_blocked': False, 'scope': self.demand_scope, 'waiters': 0}
            used, available = physical
            head = self._admission_head_locked(physical, global_sample, pending)
            if head is None:
                return {'memory_blocked': False, 'scope': self.demand_scope,
                        'waiters': len(self._waiters), 'reasons': ['execution_already_inflight'],
                        'local_used_bytes': used, 'local_available_bytes': available,
                        'deficit_bytes': 0}
            request = self._waiter_requests[head]
            info = {}
            reasons = self._queued_pressure_locked(request, physical, global_sample, pending, info)
            memory_reasons = set(reasons) - {'execution_already_inflight'}
            deficit = (info['checked_charge_bytes'] - info['effective_budget_bytes']
                       if 'configured_memory_budget' in reasons else 0)
            return {'memory_blocked': bool(memory_reasons), 'scope': self.demand_scope,
                    'waiters': len(self._waiters), 'reasons': list(reasons),
                    'local_used_bytes': used, 'local_available_bytes': available,
                    'deficit_bytes': deficit}

    @operation('admission.memory_check')
    def _pressure_reasons(self, additional_bytes: int = 0, *,
                          capacity_claim: bool = False,
                          existing_progress: bool = False,
                          restore_headroom: bool = False,
                          admission_info: dict | None = None,
                          total_bytes: int | None = None,
                          first_budget_blocker_only: bool = False,
                          physical_observation: tuple[int, int] | None = None,
                          global_observation: tuple[int, int] | None = None,
                          pending_observation: dict | None = None) -> tuple[str, ...]:
        if self.resident_capacity_accounting:
            # Static overcommit uses nominal charges for the entire VM lifetime.
            # RSS, pending physical growth, free-memory floors and congestion
            # are observations, not admission conditions for this baseline.
            return (("resident_capacity_budget",)
                    if sum(self._resident_capacity_claims.values()) + additional_bytes > self.budget_bytes
                    else ())
        used, available = (
            physical_observation
            if physical_observation is not None else self._physical_sample_locked()
        )
        capacity = sum(self._capacity_claims.values())
        if capacity_claim:
            capacity += additional_bytes
        effective_budget = self._local_budget(existing_progress, restore_headroom)
        global_used, global_available = (
            global_observation
            if global_observation is not None else self._global_sample_locked()
        )
        global_additional = additional_bytes if total_bytes is None else total_bytes
        if first_budget_blocker_only:
            # Queue-head selection only needs to know whether creation fits.
            # When resident usage alone rules it out, reading every existing
            # claim cannot make it feasible: pending growth is nonnegative.
            # Keep the full reason evaluation for actual admission decisions.
            self.demand.check()
            base_local = (max(used, capacity)
                          + (0 if capacity_claim else additional_bytes)
                          + self.operation_headroom_bytes)
            if (base_local > effective_budget
                    and not (existing_progress and additional_bytes == 0)):
                return ('configured_memory_budget',)
            if (global_used + self.demand.margin + global_additional
                    + self.operation_headroom_bytes > self.demand.capacity):
                return ('global_memory_budget',)
        local_upper = self.demand.pending_upper_bound(self.demand_scope)
        global_upper = self.demand.pending_upper_bound()
        local_charge_upper = (
            max(used, capacity)
            + local_upper
            + (0 if capacity_claim else additional_bytes)
            + self.operation_headroom_bytes
        )
        global_charge_upper = (
            global_used + global_upper + self.demand.margin
            + global_additional + self.operation_headroom_bytes
        )
        # The nominal reservations are an upper bound on unmaterialized demand.
        # If that conservative bound fits both the local policy budget and the
        # shared physical budget, per-claim cgroup reads cannot change the
        # decision. Avoid serializing O(active claims) filesystem reads under
        # the global admission lock in this common, low-pressure case.
        upper_bound_fits = (local_charge_upper <= effective_budget
                            and global_charge_upper <= self.demand.capacity)
        if upper_bound_fits:
            incremental = local_upper
            global_pending = global_upper
            self.demand.pending_upper_bound_fast_path_count += 1
        else:
            if pending_observation is None:
                global_pending, incremental = (
                    self.demand.pending_breakdown_without_condition(self.demand_scope)
                )
            else:
                global_pending, incremental = (
                    self.demand.pending_from_observation_locked(
                        self.demand_scope, pending_observation,
                    )
                )
            # Exact cgroup reads deliberately release the admission condition.
            # Refresh every mutable aggregate used by the decision after it is
            # reacquired; new claims were reconciled at their nominal amount.
            if pending_observation is None:
                used, available = self._physical_sample_locked()
            capacity = sum(self._capacity_claims.values())
            if capacity_claim:
                capacity += additional_bytes
            if pending_observation is None:
                global_used, global_available = self._global_sample_locked()
            effective_budget = self._local_budget(existing_progress, restore_headroom)
        if not capacity_claim:
            incremental += additional_bytes
        charged = max(used, capacity) + incremental + self.operation_headroom_bytes
        reasons = []
        if admission_info is not None:
            admission_info.update(local_used_bytes=used, local_available_bytes=available,
                                  emergency_free_bytes=self.emergency_free_bytes,
                                  global_deficit_bytes=max(
                                      0, self.demand.free_floor - global_available,
                                      global_used + global_pending + self.demand.margin
                                      + global_additional + self.operation_headroom_bytes
                                      - self.demand.capacity),
                                  checked_charge_bytes=charged,
                                  checked_request_bytes=additional_bytes,
                                  pending_upper_bound=upper_bound_fits,
                                  operation_headroom_bytes=self.operation_headroom_bytes,
                                  ordinary_budget_bytes=self.budget_bytes,
                                  effective_budget_bytes=effective_budget)
        if charged > effective_budget and not (existing_progress and additional_bytes == 0):
            reasons.append("configured_memory_budget")
        if available < self.emergency_free_bytes:
            reasons.append("emergency_free_memory")
        reasons.extend(self.demand.reasons(
            additional_bytes if total_bytes is None else total_bytes,
            self.operation_headroom_bytes, pending=global_pending,
            sampled=(global_used, global_available)))
        return tuple(dict.fromkeys(reasons))

    def _startup_headroom_needed(self, session_id: str) -> bool:
        """A first VM pair cannot starve work because no older pair can run."""
        for other_id, state in self._sessions.items():
            if other_id == session_id or not state.lifecycle.resident:
                continue
            if state.runtime_lifecycle is None or state.runtime_lifecycle.resident:
                return True
        return False

    def _restore_position(self, queued):
        """Keep restore FIFO and leave one waiting Tool between restores."""
        timing = self.policy.snapshot_timing
        if not timing or not timing.interleave_restores:
            return len(queued)
        position = len(queued)
        for i, ticket in enumerate(queued):
            request = self._waiter_requests[ticket]
            if request.wait_class == 'restore':
                position = len(queued)
            elif (position == len(queued) and request.wait_class == 'tool_admission'
                  and ticket in self._progress_waiters):
                position = i + 1
        return position

    def _with_prospective_restore(self, queued, ticket):
        position = self._restore_position(queued)
        return (*queued[:position], ticket, *queued[position:])

    @operation('admission.queue_head')
    def _admission_head_locked(
        self, physical_observation: tuple[int, int] | None = None,
        global_observation: tuple[int, int] | None = None,
        pending_observation: dict | None = None,
        *, prospective: tuple[object, AdmissionRequest] | None = None,
    ):
        """Use FIFO when creation fits; let progress bypass blocked creation."""
        while True:
            # The exact pending-demand path in _pressure_reasons deliberately
            # releases this condition while it reads cgroups.  A waiter can
            # finish or time out during that interval, so never resume a live
            # deque iterator or return a ticket selected before the release.
            snapshot = tuple(self._waiters)
            first = None
            retry = False
            for ticket in (self._with_prospective_restore(snapshot, prospective[0])
                           if prospective else snapshot):
                request = (prospective[1] if prospective and ticket is prospective[0]
                           else self._waiter_requests.get(ticket))
                if request is None:
                    retry = True
                    break
                if (request.session_id, request.wait_class) in self.demand.claims \
                        and request.wait_class != "tool_admission":
                    continue  # Same-VM polling must not stall unrelated VMs.
                if first is None:
                    first = ticket
                if ticket in self._progress_waiters or (prospective and ticket is prospective[0]):
                    oldest = (prospective[1] if prospective and first is prospective[0]
                              else self._waiter_requests.get(first))
                    if oldest is None:
                        retry = True
                        break
                    # A speculative restore blocked at the ordinary limit
                    # must not strand actual work allowed to use the reserve.
                    if (request.speculative and self.restore_headroom('restore', False)
                            and 'configured_memory_budget' in self._waiter_blockers.get(ticket, ())):
                        for other in snapshot:
                            candidate = self._waiter_requests[other]
                            if (other in self._progress_waiters and not candidate.speculative
                                    and (candidate.wait_class == 'tool_admission' or
                                         (candidate.session_id, candidate.wait_class) not in self.demand.claims)):
                                return other
                    if first is not ticket and oldest.wait_class == 'create':
                        local, total = self._request_charges(oldest)
                        blocked = self.creation_watermark_blocked()
                        creation_fits = not blocked and not self._pressure_reasons(
                            local, total_bytes=total,
                            capacity_claim=oldest.capacity_claim,
                            first_budget_blocker_only=True,
                            physical_observation=physical_observation,
                            global_observation=global_observation,
                            pending_observation=pending_observation,
                        )
                        if tuple(self._waiters) != snapshot:
                            retry = True
                            break
                        if creation_fits:
                            return first
                    return ticket
            if retry:
                continue
            return first

    @operation('admission.queue_prefix')
    def _feasible_progress_prefix_locked(
        self, ticket: object, head: object | None,
        *, prospective: tuple[object, AdmissionRequest] | None = None,
    ) -> tuple[int, int] | None:
        """Return the LOCAL/global charge for a batchable Tool prefix.

        A later existing-session Tool request may reserve before the first
        request's thread is scheduled only when the conservative charge for
        every runnable Tool request ahead of it also fits.  The caller still
        commits just its own claim under the shared condition, so limits stay
        atomic while an abundant-capacity queue drains without a notify-all
        convoy.  Creation and same-session successors keep their existing FIFO
        behavior.
        """
        if head is None or (ticket not in self._progress_waiters
                            and not (prospective and ticket is prospective[0])):
            return None
        head_request = self._waiter_requests[head]
        target = prospective[1] if prospective else self._waiter_requests[ticket]
        if head_request.wait_class == 'restore':
            # One smaller demand may try its own budget behind a confirmed
            # blocked restore. Preserve the head's place and bound overtaking.
            if (head_request.speculative or head_request.demand_bypasses >= 2
                    or not self.restore_headroom(target.wait_class, target.speculative)
                    or 'configured_memory_budget' not in self._waiter_blockers.get(head, ())
                    or target.amount_bytes >= head_request.amount_bytes):
                return None
            queued = (self._with_prospective_restore(tuple(self._waiters), ticket)
                      if prospective else self._waiters)
            progress = 0
            for other in queued:
                if other is ticket:
                    return self._request_charges(target) if progress < self._PROGRESS_WAKE_BATCH else None
                if other not in self._progress_waiters:
                    continue
                request = self._waiter_requests[other]
                if (request.session_id, request.wait_class) in self.demand.claims:
                    continue
                progress += 1
                if (progress >= self._PROGRESS_WAKE_BATCH or
                        (request.wait_class == 'restore' and not request.speculative
                         and request.amount_bytes < head_request.amount_bytes)):
                    return None
            return None
        if head_request.wait_class != "tool_admission":
            return None
        # A Tool waiting at HIGH owns no bytes. Let the first real restore
        # compete for the reserve without charging that queued Tool against
        # HARD. The Tool keeps its ticket and still drives pressure relief.
        independent = (self.restore_headroom(target.wait_class, target.speculative)
                       and 'configured_memory_budget' in self._waiter_blockers.get(head, ()))
        local_bytes = 0
        total_bytes = 0
        progress_count = 0
        for queued in (self._with_prospective_restore(tuple(self._waiters), prospective[0])
                       if prospective else self._waiters):
            request = (prospective[1] if prospective and queued is prospective[0]
                       else self._waiter_requests[queued])
            if (request.session_id, request.wait_class) in self.demand.claims \
                    and request.wait_class != "tool_admission":
                continue
            if queued not in self._progress_waiters and not (prospective and queued is prospective[0]):
                continue
            if independent:
                if queued is ticket:
                    return self._request_charges(request)
                if request.wait_class == 'restore' and not request.speculative:
                    return None
                continue
            progress_count += 1
            if progress_count > self._PROGRESS_WAKE_BATCH:
                return None
            local_bytes += request.amount_bytes
            total_bytes += (
                request.amount_bytes
                if request.total_bytes is None else request.total_bytes
            )
            if queued is ticket:
                return local_bytes, total_bytes
        return None

    def idle_restore_fits(self, session_id: str, amount_mib: int, checks: dict) -> bool:
        """Share a speculative capacity hint only within one idle dispatch pass."""
        key = (self, amount_mib)
        if checks.get(key) is False:
            # A negative hint cannot grant memory. Skip locking for the
            # remaining requests of this size until the next poll.
            return False
        with self._condition:
            if self._waiters or (session_id, 'restore') in self.demand.claims:
                return False
            if key not in checks:
                checks[key] = not self._pressure_reasons(
                    amount_mib * MIB, first_budget_blocker_only=True)
            # Sampling may have released the condition. Admission itself will
            # check live capacity again before committing any memory.
            return checks[key] and not self._waiters and (session_id, 'restore') not in self.demand.claims

    def _reserve_predecessor_locked(self, ticket, target):
        """Let the oldest demand pass creation or prewarming at most twice per head.

        This only selects a candidate. The caller still checks both live budgets,
        including all committed claims, and revalidates after unlocked sampling.
        """
        if (not self.restore_headroom(target.wait_class, target.speculative)
                or self.progress_budget_bytes <= self.budget_bytes
                or (target.session_id, 'restore') in self.demand.claims):
            return None
        first = None
        for other in self._waiters:
            if other is ticket:
                break
            prior = self._waiter_requests[other]
            if (prior.wait_class != 'tool_admission'
                    and (prior.session_id, prior.wait_class) in self.demand.claims):
                continue
            if prior.wait_class == 'restore' and not prior.speculative:
                return None
            if first is None:
                if prior.wait_class != 'create' and not prior.speculative:
                    return None
                first = other
            if prior.demand_bypasses >= 2:
                return None
        return first

    def restore_queue_observation(self, session_id: str, amount_mib: int, *,
                                  speculative: bool = True) -> dict:
        """Observe the existing admission rules for a restore submitted now.

        The prospective ticket is private to these reads: it is never inserted
        into the live queue, signalled, or granted a memory claim.
        """
        ticket = object()
        prospective = (ticket, AdmissionRequest(session_id, amount_mib * 1024 * 1024,
                                                 'restore', False, speculative=speculative))
        with self._condition:
            while True:
                queued = tuple(self._waiters)
                reserve = self._reserve_predecessor_locked(*prospective)
                head = ticket if reserve is not None else self._admission_head_locked(prospective=prospective)
                inflight = (session_id, 'restore') in self.demand.claims
                prefix = (None if head is ticket or inflight else
                          self._feasible_progress_prefix_locked(ticket, head, prospective=prospective))
                if inflight:
                    reasons = ('execution_already_inflight',)
                elif head is not ticket and prefix is None:
                    reasons = ('fifo_predecessor',)
                else:
                    local, total = prefix if prefix is not None else self._request_charges(prospective[1])
                    reasons = self._pressure_reasons(
                        local, total_bytes=total, first_budget_blocker_only=True,
                        restore_headroom=self.restore_headroom('restore', speculative))
                # Pressure observations can release the shared condition. Do
                # not report a prefix selected before a queue membership change.
                if queued != tuple(self._waiters):
                    continue
                return {'blocked': bool(reasons), 'reasons': list(reasons),
                        'queued_requests': len(queued),
                        'progress_prefix_local_bytes': prefix[0] if prefix is not None else None,
                        'progress_prefix_total_bytes': prefix[1] if prefix is not None else None}

    def _signal_admission_waiters_locked(self) -> None:
        """Wake one FIFO head and a bounded feasible-progress batch."""
        first = True
        progress = 0
        wake_restore = self.restore_headroom('restore', False)
        for ticket in self._waiters:
            request = self._waiter_requests.get(ticket)
            event = self._waiter_events.get(ticket)
            if request is None or event is None:
                continue
            if ((request.session_id, request.wait_class) in self.demand.claims
                    and request.wait_class != "tool_admission"):
                continue
            if first:
                event.set()
                first = False
            if ticket in self._progress_waiters:
                progress += 1
                demand = wake_restore and request.wait_class == 'restore' and not request.speculative
                if demand:
                    wake_restore = False
                if demand or progress <= self._PROGRESS_WAKE_BATCH:
                    event.set()

    @operation('admission.reservation')
    def acquire(self, session_id: str, amount_mib: int, timeout_s: float | None, *,
                wait_class: str = "tool_admission",
                capacity_claim: bool = False, total_mib: int | None = None,
                blocked_head_timeout_s: float | None = None,
                progress_entrance: bool = False,
                speculative: bool = False, admission_info: dict | None = None,
                migration_source: PolicyCoordinator | None = None,
                _observations: tuple[
                    tuple[int, int] | None, tuple[int, int] | None, dict | None,
                ] | None = None) -> float:
        started = time.monotonic()
        cancelled = admission_cancellation()
        if cancelled is not None and cancelled():
            raise AdmissionCancelled(f"preparation stopped before admission for {session_id}")
        existing_progress = wait_class == 'tool_admission'
        track_pressure = (self.policy.gpu_prewarm == 'eta'
                          and self.policy.snapshot_timing is not None
                          and self.policy.snapshot_timing.prewarm_forecast == 'pressure')
        if self._target_creation and wait_class == 'create' and admission_info is None:
            admission_info = {}
        restore_headroom = self.restore_headroom(wait_class, speculative)
        amount = amount_mib * MIB
        total = (amount_mib if total_mib is None else total_mib) * MIB
        if self.os_managed_lifecycle and wait_class == "create":
            # No configured-capacity or measured-budget admission in the OS
            # deployment. The explicit host emergency floor remains a guard.
            if amount or total:
                raise ValueError("OS-managed creation must not reserve configured memory")
            if self.physical_sample()[1] < self.emergency_free_bytes:
                raise AdmissionTimeout("host emergency free-memory floor reached; reduce concurrency or free host memory")
            return 0.0
        entrance = self.demand.progress_lock if progress_entrance or restore_headroom else self._condition
        if amount == 0 and total == 0 and wait_class not in {"create", "restore"}:
            elapsed = time.monotonic() - started
            with timed_lock(entrance, 'admission.reservation_condition'):
                self._record_wait_locked(wait_class, elapsed)
            return elapsed
        physical_observation, global_observation, pending_observation = (
            self._admission_snapshot(
                amount, total,
                existing_progress=existing_progress, restore_headroom=restore_headroom,
            ) if _observations is None else _observations
        )
        deadline = None if timeout_s is None else started + timeout_s
        blocked_head_since = None
        ticket = object()
        timing = admission_info if wait_class == 'restore' else None
        if timing is not None:
            sampled = time.monotonic()
            sleeps = Counter()
            timing.update(started_monotonic_s=started, sample_s=sampled-started,
                          pressure_relief_s=0., pressure_attempts=0)
        with timed_lock(entrance, 'admission.reservation_condition'):
            incoming = None
            if speculative and migration_source is not None:
                if self.demand is not migration_source.demand or wait_class != 'restore':
                    raise ValueError('peer admission requires a shared restore ledger')
                incoming = migration_source._sessions[session_id]
                if not incoming.migration_in_progress or incoming.peer_restore_waiter is not None:
                    raise RuntimeError('peer admission requires exclusive migration ownership')
            if timing is not None:
                timing['queued_monotonic_s'] = time.monotonic()
                timing['lock_s'] = timing['queued_monotonic_s'] - sampled
            if wait_class == 'restore':
                self._waiters.insert(self._restore_position(self._waiters), ticket)
            else:
                self._waiters.append(ticket)
            self._waiter_requests[ticket] = AdmissionRequest(
                session_id=session_id,
                amount_bytes=amount,
                wait_class=wait_class,
                capacity_claim=capacity_claim,
                total_bytes=total, speculative=speculative,
            )
            self._waiter_events[ticket] = Event()
            if incoming is not None:
                incoming.peer_restore_waiter = self._waiter_events[ticket]
            if track_pressure and wait_class == 'restore':
                self._prewarm_pressure_tickets.add(ticket)
            if wait_class != "create" and not capacity_claim:
                self._progress_waiters.add(ticket)
            if restore_headroom and self.restore_pressure_event is not None:
                # A demand restore can be behind a memory-blocked Tool. The
                # controller revalidates physical pressure without moving its
                # FIFO ticket or reserving estimated victim memory.
                self.restore_pressure_event.set()
            recorded_safety_reasons: set[str] = set()
            if wait_class == "tool_admission":
                self.max_admission_queue_depth = max(
                    self.max_admission_queue_depth,
                    sum(r.wait_class == 'tool_admission'
                        for r in self._waiter_requests.values()),
                )
            try:
                while True:
                    if cancelled is not None and cancelled():
                        raise AdmissionCancelled(f"preparation stopped during admission for {session_id}")
                    if self._cache_reclaim_error is not None:
                        raise RuntimeError("LOCAL cache reclamation failed") from self._cache_reclaim_error
                    # Once the response is waiting for this pair, reuse the
                    # same ticket as demand. Recheck all limits before commit.
                    if speculative and self.restore_headroom(wait_class, False):
                        state = incoming if incoming is not None else self._sessions.get(session_id)
                        if state is not None and state.response_ready:
                            speculative = False
                            restore_headroom = True
                            self._waiter_requests[ticket] = replace(
                                self._waiter_requests[ticket], speculative=False)
                            if self.restore_pressure_event is not None:
                                # Promotion can follow an already recorded local
                                # blocker, or wait behind a blocked Tool. Neither
                                # path necessarily emits the first-block wakeup.
                                # Recheck pressure for this new demand without
                                # moving its ticket or crediting future release.
                                self.restore_pressure_event.set()
                            if admission_info is not None:
                                admission_info.update(speculative=False, promoted_on_response=True,
                                                      promoted_monotonic_s=time.monotonic())
                    # Existing sessions must be able to finish and free memory
                    # while a new VM pair is waiting for capacity.
                    reserve = self._reserve_predecessor_locked(
                        ticket, self._waiter_requests[ticket]) if restore_headroom else None
                    head = reserve if reserve is not None else self._admission_head_locked(
                        physical_observation, global_observation,
                        pending_observation,
                    )
                    at_head = head is ticket
                    same_session_inflight = (
                        session_id, wait_class
                    ) in self.demand.claims and wait_class != "tool_admission"
                    progress_prefix = (
                        None
                        if at_head or same_session_inflight
                        else self._feasible_progress_prefix_locked(ticket, head)
                    )
                    can_attempt = at_head or reserve is not None or progress_prefix is not None
                    checked_amount, checked_total = (amount, total)
                    if progress_prefix is not None:
                        checked_amount, checked_total = progress_prefix
                    elif at_head and wait_class == 'create':
                        checked_amount, checked_total = self._request_charges(self._waiter_requests[ticket])
                    safety_reasons = self._pressure_reasons(
                        checked_amount, total_bytes=checked_total,
                        capacity_claim=capacity_claim,
                        existing_progress=existing_progress, restore_headroom=restore_headroom,
                        # A later prefix that cannot fit even with zero pending
                        # growth must wait for predecessors. Scanning every VM
                        # cannot admit it and stalls the queue head's checks.
                        first_budget_blocker_only=(progress_prefix is not None),
                        admission_info=admission_info,
                        physical_observation=physical_observation,
                        global_observation=global_observation,
                        pending_observation=pending_observation,
                    ) if can_attempt else ()
                    if same_session_inflight:
                        safety_reasons = (*safety_reasons, 'execution_already_inflight')
                    if (
                        at_head and wait_class == "create"
                        and self.creation_watermark_blocked()
                    ):
                        safety_reasons = (*safety_reasons, "local_high_hysteresis")
                    bypass = (progress_prefix is not None and head in self._waiter_requests
                              and self._waiter_requests[head].wait_class == 'restore')
                    if can_attempt and not safety_reasons:
                        if reserve is not None and self._reserve_predecessor_locked(
                                ticket, self._waiter_requests[ticket]) is not reserve:
                            physical_observation = global_observation = pending_observation = None
                            continue
                        # Sampling may have released the condition. Recheck
                        # eligibility and the same-session fence before commit.
                        if progress_prefix is not None and wait_class == 'restore' and (
                                head not in self._waiter_requests
                                or (session_id, wait_class) in self.demand.claims
                                or self._feasible_progress_prefix_locked(ticket, head) != progress_prefix):
                            physical_observation = global_observation = pending_observation = None
                            continue
                        break
                    if self._target_creation and wait_class == 'create' and at_head:
                        # Only a LOCAL deficit (or the HIGH latch) can be addressed
                        # by moving a Tool off this node. Never credit estimated
                        # release to admission; it will sample again after save.
                        gap = None
                        if set(safety_reasons) <= {'configured_memory_budget', 'local_high_hysteresis'}:
                            gap = max(0, admission_info['checked_charge_bytes'] - self.budget_bytes)
                        self._waiter_requests[ticket] = replace(
                            self._waiter_requests[ticket], creation_gap_bytes=gap)
                    self._waiter_blockers[ticket] = (
                        tuple(safety_reasons) if can_attempt else ('fifo_predecessor',)
                    )
                    if timing is not None and not can_attempt and head in self._waiter_requests:
                        prior = self._waiter_requests[head]
                        timing.update(predecessor=prior.session_id, predecessor_class=prior.wait_class,
                                      predecessor_bytes=prior.amount_bytes)
                    if track_pressure and wait_class != 'restore':
                        if not _MEMORY_BLOCKERS.isdisjoint(safety_reasons):
                            self._prewarm_pressure_tickets.add(ticket)
                        else:
                            self._prewarm_pressure_tickets.discard(ticket)
                    if (at_head and (existing_progress or wait_class == 'restore')
                            and self.restore_headroom('restore', False)
                            and 'configured_memory_budget' in safety_reasons
                            and 'configured_memory_budget' not in recorded_safety_reasons):
                        self._signal_admission_waiters_locked()
                    # Memory observations can switch the selected head between
                    # creation and existing-session progress. That head may
                    # already be sleeping behind this ticket after an earlier
                    # observation. Hand it the wakeup before sleeping ourselves;
                    # otherwise every waiter can wait for a FIFO predecessor
                    # even after all memory claims have been released.
                    if head is not ticket and head in self._waiter_events:
                        self._waiter_events[head].set()
                    # Placement may reconsider a memory-blocked node, but must
                    # retain its FIFO ticket while merely waiting behind work.
                    # Restarting every 200 ms otherwise starves all creations
                    # whenever the ordinary progress queue takes longer to drain.
                    blocked_oldest_create = (
                        wait_class == 'create' and not at_head
                        and self._waiters[0] is ticket
                    )  # Progress bypassed this oldest creation because it cannot fit.
                    if (at_head and safety_reasons) or blocked_oldest_create:
                        now = time.monotonic()
                        if blocked_head_since is None:
                            blocked_head_since = now
                        if (blocked_head_timeout_s is not None
                                and now - blocked_head_since >= blocked_head_timeout_s):
                            raise AdmissionTimeout(f"placement head remains blocked for {session_id}")
                    else:
                        blocked_head_since = None
                    # Admission stops at either a charge budget or the local
                    # free-memory floor, before kernel pressure necessarily
                    # reclaims clean file cache. Handle both local blockers.
                    # Request real, cgroup-scoped reclamation before evicting VMs.
                    if (at_head and not _LOCAL_RESTORE_BLOCKERS.isdisjoint(safety_reasons)
                            and self.reclaim_cache is not None
                            and not self._cache_reclaim_running
                            and time.monotonic() - self._last_cache_reclaim >= 2.0):
                        self._cache_reclaim_running = True
                        # memory.reclaim can remain in the kernel long after
                        # enough pages were freed. Never pin the admission head
                        # to syscall completion; actual usage is sampled below.
                        Thread(target=self._reclaim_cache, name="local-cache-reclaim",
                               daemon=True).start()
                    first_local_block = _LOCAL_RESTORE_BLOCKERS.isdisjoint(recorded_safety_reasons)
                    for reason in safety_reasons:
                        if reason not in recorded_safety_reasons:
                            recorded_safety_reasons.add(reason)
                            self.safety_intervention_count += 1
                            self.safety_interventions_by_reason[reason] = (
                                self.safety_interventions_by_reason.get(reason, 0) + 1
                            )
                    background_relief = (restore_headroom and can_attempt
                                         and self.restore_pressure_event is not None
                                         and bool(safety_reasons)
                                         and set(safety_reasons) <= _LOCAL_RESTORE_BLOCKERS)
                    if background_relief and first_local_block:
                        self.restore_pressure_event.set()
                    if (at_head and not background_relief and not self.resident_capacity_accounting
                            and 'execution_already_inflight' not in safety_reasons):
                        # begin_tool_admission may still own the outer active
                        # mark. A borrow or checkpoint must not serialize every
                        # completion behind its I/O. Keep the FIFO ticket and
                        # Tool protection, and restore depth and priority.
                        lock_state = self._condition._release_save()
                        try:
                            if timing is not None:
                                relief_start = time.monotonic()
                                timing['pressure_attempts'] += 1
                            relieved = self.relieve_pressure(
                                context=(
                                    "global_reclaim" if self._global_pressure(safety_reasons) else
                                    "active_progress"
                                    if wait_class == "tool_admission"
                                    else "idle_reclaim"
                                ),
                                exclude=session_id,
                            )
                            if timing is not None:
                                timing['pressure_relief_s'] += time.monotonic() - relief_start
                        finally:
                            self._condition._acquire_restore(lock_state)
                        if relieved:
                            physical_observation = None
                            global_observation = None
                            pending_observation = None
                            continue
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        raise AdmissionTimeout(f"memory admission timed out for {session_id}")
                    # FIFO followers sleep on their own event until queue
                    # progress selects a bounded batch. Only a request that can
                    # currently attempt admission polls external memory. This
                    # avoids waking hundreds of followers every 200 ms.
                    wait_seconds = (
                        min(0.2, remaining) if remaining is not None else 0.2
                    ) if can_attempt or cancelled is not None else remaining
                    event = self._waiter_events[ticket]
                    event.clear()
                    lock_state = self._condition._release_save()
                    try:
                        with span(
                            'admission.condition_wait',
                            reasons=list(self._waiter_blockers[ticket]),
                            wait_class=wait_class,
                        ):
                            if timing is not None:
                                sleep_start = time.monotonic()
                            event.wait(wait_seconds)
                            if timing is not None:
                                sleeps[self._waiter_blockers[ticket][0]] += time.monotonic() - sleep_start
                        # Refresh once while still outside admission, then
                        # carry the observation through the atomic recheck.
                        if timing is not None:
                            sample_start = time.monotonic()
                        (
                            physical_observation,
                            global_observation,
                            pending_observation,
                        ) = self._admission_snapshot(
                            amount, total,
                            existing_progress=existing_progress, restore_headroom=restore_headroom,
                        )
                        if timing is not None:
                            sampled = time.monotonic()
                            timing['sample_s'] += sampled - sample_start
                    finally:
                        self._condition._acquire_restore(lock_state)
                        if timing is not None:
                            timing['lock_s'] += time.monotonic() - sampled
                if cancelled is not None and cancelled():
                    raise AdmissionCancelled(f"preparation stopped before memory commit for {session_id}")
                with span('admission.commit', wait_class=wait_class):
                    if timing is not None:
                        timing.update(granted_monotonic_s=time.monotonic(), sleep_s_by_reason=dict(sleeps))
                    if reserve is not None or bypass:
                        prior = self._waiter_requests[head]
                        self._waiter_requests[head] = replace(prior, demand_bypasses=prior.demand_bypasses + 1)
                        if admission_info is not None:
                            admission_info['bypassed_class'] = prior.wait_class
                            if prior.wait_class == 'restore':
                                admission_info['bypassed_restore_bytes'] = prior.amount_bytes
                    if wait_class == 'create' and self._paused_for_creation is not None:
                        if admission_info is not None:
                            admission_info['after_pause_session'] = self._paused_for_creation
                        self._paused_for_creation = None
                    elif wait_class == 'restore' and self._paused_for_creation == session_id:
                        self._paused_for_creation = None
                    self._waiters.remove(ticket)
                    self._waiter_requests.pop(ticket, None)
                    self._waiter_blockers.pop(ticket, None)
                    if track_pressure:
                        self._prewarm_pressure_tickets.discard(ticket)
                    self._waiter_events.pop(ticket, None)
                    self._progress_waiters.discard(ticket)
                    claim_key = (session_id, wait_class)
                    if wait_class == "tool_admission" and claim_key in self.demand.claims:
                        self.demand.extend(
                            claim_key, amount=total, local_amount=amount,
                        )
                    else:
                        self.demand.add(claim_key, scope=self.demand_scope,
                            amount=total, local_amount=amount,
                            sample=(self._memory_samples.get(session_id, {}).get(wait_class)
                                    if wait_class != 'tool_admission' else None))
                    if wait_class == 'tool_admission' and self._return_growth_bytes:
                        state = self._sessions.get(session_id)
                        if state is not None and 'tool' in state.recent_restores:
                            self._return_refresh_at = 0.
                    if wait_class == 'restore' and self._return_growth_bytes:
                        state = self._sessions.get(session_id)
                        if state is not None:
                            state.restoring_role = (admission_info or {}).get('role', 'tool')
                        self._return_refresh_at = 0.
                    if self.resident_capacity_accounting and wait_class == "create":
                        self._resident_capacity_claims[session_id] = amount
                    ledger = self._capacity_claims if capacity_claim else self._reservations
                    if amount:
                        ledger[session_id] = ledger.get(session_id, 0) + amount
                    self.peak_commitment_bytes = max(
                        self.peak_commitment_bytes,
                        sum(self._capacity_claims.values()) + sum(self._reservations.values()),
                    )
                    self._signal_admission_waiters_locked()
                    self._condition.notify_all()
                    if (restore_headroom and self.restore_pressure_event is not None
                            and admission_info is not None
                            and admission_info.get('checked_charge_bytes', 0) > self.budget_bytes):
                        self.restore_pressure_event.set()
            except Exception:
                if ticket in self._waiters:
                    self._waiters.remove(ticket)
                self._waiter_requests.pop(ticket, None)
                self._waiter_blockers.pop(ticket, None)
                if track_pressure:
                    self._prewarm_pressure_tickets.discard(ticket)
                self._waiter_events.pop(ticket, None)
                self._progress_waiters.discard(ticket)
                self._signal_admission_waiters_locked()
                self._condition.notify_all()
                waited = time.monotonic() - started
                self._record_wait_locked(wait_class, waited)
                raise
            finally:
                if incoming is not None:
                    incoming.peer_restore_waiter = None
            # Still holding the commit lock. Do not queue again just to record
            # the wait while an admitted VM is holding an unused reservation.
            waited = time.monotonic() - started
            self._record_wait_locked(wait_class, waited)
        return waited

    def _reclaim_cache(self) -> None:
        try:
            self.reclaim_cache()
        except Exception as exc:
            with self._condition:
                self._cache_reclaim_error = exc
        finally:
            with self._condition:
                self._cache_reclaim_running = False
                self._last_cache_reclaim = time.monotonic()
                self._condition.notify_all()

    def _record_wait_locked(self, wait_class: str, waited: float) -> None:
        if wait_class == "tool_admission":
            self.blocked_seconds += waited
            self.admission_count += 1
            self._admission_wait_samples.append(waited)
            return
        if wait_class not in self._lifecycle_wait_samples:
            raise ValueError(f"unknown reservation wait class {wait_class!r}")
        self._lifecycle_wait_samples[wait_class].append(waited)

    def queue_snapshot(self, *, blocking: bool = True) -> dict | None:
        """Separate requests, unique tasks and resident VMs without kernel reads.

        Blockers are the reasons observed on each waiter's last admission check;
        they are not a new pressure decision made by the reporting thread.
        """
        if not self._condition.acquire(blocking=blocking):
            return None
        try:
            now = time.monotonic()
            requests = tuple(self._waiter_requests.items())
            by_class = Counter(r.wait_class for _, r in requests)
            task_ids = {r.session_id for _, r in requests}
            tool_ids = {r.session_id for _, r in requests if r.wait_class == 'tool_admission'}
            states = tuple(self._sessions[sid] for sid in task_ids if sid in self._sessions)
            session_states = tuple(self._sessions.values())
            blockers = Counter(reason for ticket, _ in requests
                               for reason in self._waiter_blockers.get(ticket, ('not_checked',)))
            result = {
                'admission_queue_depth': len(requests),
                'admission_queue_depth_by_class': dict(by_class),
                'admission_queue_tasks': len(task_ids),
                'tool_admission_queue_tasks': len(tool_ids),
                'admission_queue_oldest_seconds': max(
                    (now-r.queued_monotonic_s for _, r in requests), default=0.),
                'admission_queue_last_blockers': dict(blockers),
                'last_create_return_headroom_bytes': self._return_headroom_bytes,
                'registered_sessions': len(session_states),
                'model_waiting_sessions': sum(
                    bool(state.model_waits) and not state.response_ready
                    for state in session_states
                ),
                'tool_active_sessions': sum(
                    state.tool_active for state in session_states
                ),
                'eviction_in_progress_sessions': sum(
                    state.eviction_in_progress for state in session_states
                ),
            }
        finally:
            self._condition.release()
        # Lifecycle properties must never be evaluated with the admission lock.
        result['admission_queue_resident_vms'] = sum(
            int(s.lifecycle.resident) + int(s.runtime_lifecycle is not None
                                           and s.runtime_lifecycle.resident)
            for s in states)
        return result

    def admission_metrics(self) -> dict[str, float | int | None]:
        """Return immutable aggregate metrics for the FIFO admission ledger."""
        with self._condition:
            samples = sorted(self._admission_wait_samples)
            max_queue_depth = self.max_admission_queue_depth
            lifecycle_samples = {
                key: tuple(values) for key, values in self._lifecycle_wait_samples.items()
            }

        def quantile(q: float) -> float | None:
            if not samples:
                return None
            position = (len(samples) - 1) * q
            lower = int(position)
            upper = min(lower + 1, len(samples) - 1)
            return samples[lower] + (samples[upper] - samples[lower]) * (
                position - lower
            )

        count = len(samples)
        total = sum(samples)
        return {
            "discipline": "feasible_fifo_progress_with_aggregate_per_vm_tool_claims",
            "admission_count": count,
            "max_queue_depth": max_queue_depth,
            "wait_total_seconds": total,
            "wait_mean_seconds": total / count if count else None,
            "wait_p50_seconds": quantile(0.50),
            "wait_p95_seconds": quantile(0.95),
            "wait_max_seconds": max(samples) if samples else None,
            "safety_intervention_count": self.safety_intervention_count,
            "safety_interventions_by_reason": dict(
                self.safety_interventions_by_reason
            ),
            "demand_pending_upper_bound_fast_path_count": (
                self.demand.pending_upper_bound_fast_path_count
            ),
            "demand_pending_exact_count": self.demand.pending_exact_count,
            "shared_sample_leader_count": self.demand.shared_sample_leader_count,
            "shared_sample_follower_count": self.demand.shared_sample_follower_count,
            "lifecycle_create_reservation_wait_seconds": sum(
                lifecycle_samples["create"]
            ),
            "lifecycle_restore_reservation_wait_seconds": sum(
                lifecycle_samples["restore"]
            ),
        }

    def release(self, session_id: str, amount_mib: int, *, wait_class='tool_admission',
                total_mib: int | None = None) -> None:
        total = amount_mib if total_mib is None else total_mib
        if wait_class == 'tool_admission' and amount_mib == 0 and total == 0:
            # ``acquire`` deliberately bypasses both reservation ledgers for a
            # zero-growth prediction.  Completion must mirror that fast path;
            # there is no demand claim to release.
            return
        with timed_lock(self.demand.progress_lock, 'admission.release'):
            self._release_from(self._reservations, session_id, amount_mib)
            key = (session_id, wait_class)
            if wait_class == 'tool_admission':
                self.demand.release_amount(
                    key,
                    amount=total * MIB,
                    local_amount=amount_mib * MIB,
                )
                if self._return_growth_bytes:
                    state = self._sessions.get(session_id)
                    if state is not None and 'tool' in state.recent_restores:
                        self._return_refresh_at = 0.
            else:
                self.demand.release(key)
                if wait_class == 'restore' and self._return_growth_bytes:
                    state = self._sessions.get(session_id)
                    if state is not None and state.restoring_role is not None:
                        # Cover the handoff until the worker publishes its
                        # post-restore charge. A failed restore remains swapped.
                        state.recent_restores[state.restoring_role] = (time.monotonic(), 0)
                        state.restoring_role = None
                    self._return_refresh_at = 0.
            self._signal_admission_waiters_locked()

    def release_resident_capacity(self, session_id: str) -> None:
        with self._condition:
            self._resident_capacity_claims.pop(session_id, None)
            self._signal_admission_waiters_locked()
            self._condition.notify_all()

    def acquire_capacity(self, session_id: str, amount_mib: int,
                         timeout_s: float) -> float:
        return self.acquire(
            session_id, amount_mib, timeout_s,
            wait_class="tool_admission", capacity_claim=True,
        )

    def release_capacity(self, session_id: str, amount_mib: int) -> None:
        self._release_from(self._capacity_claims, session_id, amount_mib)

    def _release_from(self, ledger: dict[str, int], session_id: str,
                      amount_mib: int) -> None:
        amount = amount_mib * MIB
        with self._condition:
            current = ledger.get(session_id, 0)
            if amount > current:
                raise RuntimeError(f"reservation underflow for {session_id}")
            if amount == current:
                ledger.pop(session_id, None)
            else:
                ledger[session_id] = current - amount
            self._signal_admission_waiters_locked()
            self._condition.notify_all()

    def victim_for_restore(self, session_id: str) -> SessionState | None:
        with self._condition:
            return self._claim_victim_locked(exclude=session_id)

    def blocked_restore(self, info: dict | None = None) -> str | None:
        """Revalidate live LOCAL pressure before starting a background transfer."""
        with self.demand.progress_lock:
            ticket = next((t for t in self._waiters
                           if self._waiter_requests[t].wait_class == 'restore'
                           and not self._waiter_requests[t].speculative
                           and (self._waiter_requests[t].session_id, 'restore')
                               not in self.demand.claims), None)
            if ticket is None:
                return None
            request = self._waiter_requests[ticket]
        local, total = self._request_charges(request)
        sampled = self._admission_snapshot(local, total, existing_progress=False, restore_headroom=True)
        with self.demand.progress_lock:
            if self._waiter_requests.get(ticket) is not request:
                return None
            observation = {}
            reasons = self._queued_pressure_locked(request, *sampled, info=observation)
            if self._waiter_requests.get(ticket) is not request:
                return None
            if info is not None:
                info.update(observation)
            # A restore can be behind a Tool blocked on the same free-memory
            # floor. Reclaim the measured LOCAL deficit without changing FIFO
            # order or crediting a victim until physical memory is released.
            # Global pressure still follows the separate global controller.
            if reasons and set(reasons) <= _LOCAL_RESTORE_BLOCKERS:
                if info is not None:
                    info['ticket'] = ticket
                    info['gap_bytes'] = max(
                        0,
                        observation['checked_charge_bytes'] - observation['effective_budget_bytes'],
                        observation['emergency_free_bytes'] - observation['local_available_bytes'],
                    )
                return request.session_id
            self._waiter_events[ticket].set()
            return None

    def memory_released(self) -> None:
        """Wake budget waiters to remeasure. Never credit estimated victim bytes."""
        with self.demand.progress_lock:
            # Tool may now be swapped while its Runtime is still checkpointing.
            self._return_refresh_at = 0.
            self._signal_admission_waiters_locked()

    def release_victim(self, victim: SessionState) -> None:
        with self._condition:
            self._return_refresh_at = 0.
            self.demand.reclaiming.pop((self.demand_scope, victim.session_id), None)
            victim.eviction_in_progress = False
            victim.eviction_eligible = False
            self._signal_admission_waiters_locked()
            self._condition.notify_all()

    def watermark_reclaim_candidate(self) -> dict[str, object] | None:
        """Describe the current safe victim without claiming or pausing it.

        The controller uses this only for a cost estimate.  The subsequent
        atomic claim revalidates eligibility, so a concurrent Tool admission
        can still remove the candidate safely.
        """
        with self._condition:
            victim = self._select_victim_locked(exclude="")
            if victim is None:
                return None
            lifecycles = [victim.lifecycle]
            if (
                self.policy.runtime_snapshot and not victim.shared_runtime
                and victim.runtime_lifecycle is not None
                and victim.runtime_lifecycle.resident
                and bool(victim.model_waits)
                and not victim.response_ready
            ):
                lifecycles.append(victim.runtime_lifecycle)
            configured = sum(
                int(getattr(lifecycle, "configured_memory_bytes", 0) or 0)
                for lifecycle in lifecycles
            )
            reservation = sum(
                int(getattr(lifecycle, "snapshot_reservation_bytes", 0) or 0)
                for lifecycle in lifecycles
            )
            return {
                "session_id": victim.session_id,
                "configured_bytes": configured,
                "snapshot_reservation_bytes": reservation,
                "vm_count": len(lifecycles),
            }

    def relieve_pressure(self, *, context: str, exclude: str = "") -> bool:
        """Use the arm's context-first selector without losing requester identity."""
        if self.pressure_relief is not None:
            return self.pressure_relief(context, exclude)
        try:
            return self.evict_one_for_watermark(
                exclude=exclude, reason="memory_admission" if exclude else "model_wait",
                scope='global' if context == 'global_reclaim' else 'local',
            )
        except PressureCheckpointTimeout:
            return False

    def _claim_for_demand(self, exclude: str) -> SessionState | None:
        """Price a blocked creation using home-node bytes, not configured VM size."""
        with self._condition:
            if not exclude:
                # Background HIGH and forecast callbacks have no waiting ticket.
                # Keep the physical emergency path even when no creation waits.
                used, free = self._physical_sample_locked()
                if used >= self.progress_budget_bytes or free < self.emergency_free_bytes:
                    return self._claim_victim_locked(exclude=exclude)
                return None
            ticket = next((t for t in self._waiters
                           if self._waiter_requests[t].session_id == exclude), None)
            if ticket is None:
                return None
            request = self._waiter_requests[ticket]
            if request.speculative:
                return None
            if request.wait_class != 'create':
                return self._claim_victim_locked(exclude=exclude)
            gap = request.creation_gap_bytes
            if gap is None:
                return None
            readers = {s.session_id: self._memory_samples.get(s.session_id, {}).get('tool_admission')
                       for _, s in self._gpu_candidates_locked(self._idle_candidates_locked(exclude))}
        # NUMA accounting can block. Revalidate the wait, eligibility and the
        # prediction under the condition after reading the cgroups.
        local = {sid: sample()[1] for sid, sample in readers.items() if sample is not None}
        with self._condition:
            if self._waiter_requests.get(ticket) is not request or not local:
                return None
            choices = [(local[s.session_id], slack, s)
                       for slack, s in self._gpu_candidates_locked(self._idle_candidates_locked(exclude))
                       if local.get(s.session_id, 0) > 0
                       and self._memory_samples.get(s.session_id, {}).get('tool_admission') is readers[s.session_id]]
            available = sum(size for size, _, _ in choices)
            if not choices or available < gap:
                return None
            # Prefer a single sufficient VM with the most time to spare.
            # Otherwise release the largest first and remeasure on the next pass.
            size, slack, victim = max(choices, key=lambda x: (min(gap, x[0]), x[1], x[0]))
            now = time.monotonic()
            victim.snapshot_victim_selection = dict(
                order='creation_gap', claimed_monotonic_s=now, requester=exclude,
                gap_bytes=gap, local_bytes=size, eligible_bytes=available,
                slack_seconds=slack, request_ids=list(victim.model_waits))
            victim.eviction_in_progress = True
            return victim

    def _pending_reclaim_locked(self, scope: str) -> int:
        return sum(estimate[scope] for (domain, _), estimate in self.demand.reclaiming.items()
                   if scope != 'local' or domain == self.demand_scope)

    def reclaim_pending(self, scope: str, gap: int = 0) -> bool:
        """Suppress duplicate work only. Admission always samples real usage."""
        with self._condition:
            return self._pending_reclaim_locked(scope) >= max(1, gap)

    def _record_runtime_release(self, vm, repeated, released, service):
        """Learn local Runtime relief per creation decision, including skips."""
        if released is None:
            return
        key = (getattr(vm, 'configured_memory_bytes', None), repeated)
        samples = self._runtime_release_samples.get(key)
        if samples is None:
            samples = self._runtime_release_samples[key] = deque(
                maxlen=self.policy.snapshot_timing.sample_window)
        samples.append((max(0, released), service))
        self._runtime_release_mean[key] = (sum(b for b, _ in samples) / len(samples),
                                           sum(s for _, s in samples) / len(samples))

    def _creation_role(self, item: ReclaimVictim, remaining: int) -> ReclaimVictim:
        """Measure one shortlisted Runtime outside the admission condition."""
        state = item.state
        runtime = state.runtime_lifecycle
        reader = getattr(item.reader, 'runtime', None)
        tool = item.estimates['local']
        if (reader is None or runtime is None or state.shared_runtime or state.runtime_saves
                or self.policy.runtime_checkpoint != 'amortized'
                or not self.policy.snapshot_timing.runtime_respect_prewarm
                or item.runtime_local_bytes <= tool or not runtime.resident):
            return item
        borrower = getattr(runtime, 'numa_borrower', None)
        try:
            measured = reader.reclaim_bytes('local', getattr(borrower, 'shared_node', None))
        except (FileNotFoundError, KeyError):
            return item
        if measured is None or measured['local'] <= tool:
            return item
        with self._condition:
            if self._sessions.get(state.session_id) is not state or state.runtime_lifecycle is not runtime:
                return item
            key = self.snapshot_cost_key(state.session_id, 'runtime', next_save=True)
            save, resume, _ = self.snapshot_costs.reclaim_costs(key)
        # Both the time to free space and the whole round trip must buy
        # more useful bytes per second. Never credit forecast bytes.
        useful = min(remaining, measured['local'])
        if (useful * item.checkpoint_s <= tool * save
                or useful * item.roundtrip_s <= tool * (save + resume)):
            return item
        return replace(item, selected_runtime=runtime, retained_tool_local_bytes=tool,
                       estimates={**measured, 'warm': 0}, checkpoint_s=save, roundtrip_s=save + resume)

    def victim_plan(self, exclude: str, *, scope: str = 'local', gap: int = 0,
                    limit: int = 1, reservations=None,
                    creation: bool = False) -> list[ReclaimVictim] | None:
        """Choose measured GPU victims. None delegates to the original selector."""
        if self.policy.reclamation is ReclamationPolicy.RESIDENT:
            return []
        if self.policy.eviction is not EvictionPolicy.GPU_AWARE_PRESSURE:
            return None if scope != 'warm' else []
        reservations = reservations or {}
        with self._condition:
            pending = self._pending_reclaim_locked(scope)
            if pending >= max(1, gap):
                return []
            eligible = self._idle_candidates_locked(exclude)
            if scope == 'warm':
                eligible = [s for s in eligible if s.lifecycle.sandbox_id in reservations]
            if not eligible:
                return []
            # Rotate a bounded window so repeated pressure cannot keep sampling
            # the same shared-only Tools. No cgroup reads under the condition.
            width = max(VICTIM_SAMPLE_BATCH, limit)
            start = self._reclaim_cursor[scope] % len(eligible)
            readers = []
            rotated = eligible[start:] + eligible[:start]
            for slack, state in self._gpu_candidates_locked(rotated, creation=creation):
                reader = self._memory_samples.get(state.session_id, {}).get('tool_admission')
                if not hasattr(reader, 'reclaim_bytes'):
                    continue
                cost, restore, _ = (self.snapshot_costs.reclaim_costs(
                    self.snapshot_cost_key(state.session_id, 'tool', next_save=True))
                    if self.snapshot_costs is not None else (1., 0., 0.))
                release = 0.
                if creation:
                    # Slack already prices both roles and their queues.
                    release = slack + self.policy.snapshot_timing.minimum_released_seconds
                    if release <= 0:
                        continue
                extra = (0., 0.)
                runtime = state.runtime_lifecycle
                if (creation and scope == 'local' and self.policy.runtime_snapshot
                        and not state.shared_runtime and runtime is not None and runtime.resident):
                    extra = self._runtime_release_mean.get(
                        (getattr(runtime, 'configured_memory_bytes', None), state.runtime_saves > 0), extra)
                readers.append((state, reader, tuple(state.model_waits), cost, slack,
                                release, cost + restore, extra))
                if len(readers) == width:
                    self._reclaim_cursor[scope] = eligible.index(state) + 1
                    break

        candidates = []
        measured = False
        for state, reader, requests, cost, slack, release, roundtrip, extra in readers:
            vm = state.lifecycle
            borrower = getattr(vm, 'numa_borrower', None)
            try:
                estimates = reader.reclaim_bytes(scope, getattr(borrower, 'shared_node', None))
            except (FileNotFoundError, KeyError):
                measured = True  # Do not fall back to a disappearing VM.
                continue  # Concurrent teardown or handoff.
            if estimates is None:
                continue
            measured = True
            estimates['warm'] = reservations.get(getattr(vm, 'sandbox_id', None), 0)
            if estimates[scope] >= MIB:
                candidates.append(ReclaimVictim(state, reader, requests, scope, estimates,
                                                cost, slack, release, roundtrip, *extra))
        if not measured and scope != 'warm' and not creation:
            return None

        # Price the primary save only. A second save can still be cancelled.
        plan = []
        remaining = gap - pending
        while candidates and len(plan) < limit:
            # When even the largest Tool cannot free the required space, the
            # speed of successive saves matters more than a distant deadline.
            large_gap = (creation and scope == 'local'
                         and all(v.estimates[scope] < remaining for v in candidates)
                         and any(v.runtime_local_bytes for v in candidates))
            # A short release can end before enough other saves finish to
            # admit even one pair. Price the remaining gap at the fastest
            # observed candidate rate. This is worker time, not an ETA or
            # capacity credit. The actual grant still needs a fresh sample.
            gap_s = 0.
            if large_gap:
                gap_s = remaining * min(
                    (v.checkpoint_s + v.runtime_save_s) / (v.estimates[scope] + v.runtime_local_bytes)
                    for v in candidates)

            def score(item):
                value = item.estimates[scope]
                useful = min(remaining, value) if gap else value
                if large_gap:
                    useful = min(remaining, value + item.runtime_local_bytes)
                    seconds = item.checkpoint_s + item.runtime_save_s
                    horizon = max(gap_s, item.roundtrip_s + item.runtime_save_s)
                    duty = item.release_s / (item.release_s + horizon)
                    return useful * duty / max(seconds, 1e-6), value, item.slack_s
                if creation:
                    return useful * item.release_s / max(item.roundtrip_s, 1e-6), value, item.slack_s
                shared = item.estimates['shared_anon'] if scope == 'warm' else 0
                return useful / max(item.checkpoint_s, 1e-6), shared, item.slack_s
            best = max(candidates, key=score)
            primary = replace(best, rank_by_worker_time=True, gap_worker_seconds=gap_s) if large_gap else best
            chosen = self._creation_role(primary, remaining) if large_gap else best
            if chosen.selected_runtime is not None and not all(chosen.overlaps(v) for v in plan):
                # Only the original Tool interval was checked by the filter.
                chosen = primary
            plan.append(chosen)
            remaining -= chosen.estimates[scope]
            if remaining <= 0:
                break
            candidates.remove(best)
            if creation:
                # Never add two footprints that cannot coexist before prewarm.
                candidates = [other for other in candidates if chosen.overlaps(other)]
        return plan

    def _claim_measured_victim_locked(self, item: ReclaimVictim, exclude: str,
                                      gap: int, ticket: object | None):
        state = item.state
        sid = state.session_id
        pending = self._pending_reclaim_locked(item.scope)
        if (pending >= max(1, gap) or self._sessions.get(sid) is not state
                or tuple(state.model_waits) != item.request_ids
                or self._memory_samples.get(sid, {}).get('tool_admission') is not item.reader
                or (ticket is not None and ticket not in self._waiter_requests)):
            return None
        creation = item.release_s > 0.
        # A worker checked the actual pressure outside this lock. Reject a
        # replaced ticket or a new progress waiter before fencing the victim.
        if creation and (not self._waiters or self._waiters[0] is not ticket
                         or self._progress_waiters):
            return None
        if item.selected_runtime is not None and (
                state.runtime_lifecycle is not item.selected_runtime
                or not item.selected_runtime.resident or state.shared_runtime or state.runtime_saves
                or gap - pending <= item.retained_tool_local_bytes):
            return None
        eligible = self._idle_candidates_locked(exclude, states=(state,))
        fresh = next(self._gpu_candidates_locked(eligible, creation=creation), None)
        if fresh is None:
            return None
        state.eviction_in_progress = True
        self.demand.reclaiming[self.demand_scope, sid] = item.estimates
        state.snapshot_victim_selection = dict(
            order=('local_bytes_per_worker_second' if item.rank_by_worker_time else
                   'released_byte_seconds_per_cost' if creation else 'bytes_per_second'),
            expected_release_seconds=(fresh[0] + self.policy.snapshot_timing.minimum_released_seconds
                                      if creation else None), pressure_scope=item.scope,
            local_bytes=item.estimates['local'], estimated_bytes=item.estimates[item.scope],
            shared_anon_bytes=item.estimates['shared_anon'], in_flight_bytes=pending,
            gap_bytes=gap, checkpoint_seconds=item.checkpoint_s, slack_seconds=item.slack_s,
            expected_runtime_local_bytes=item.runtime_local_bytes,
            expected_runtime_save_seconds=item.runtime_save_s,
            gap_worker_seconds=item.gap_worker_seconds,
            primary_role='runtime' if item.selected_runtime is not None else 'tool',
            retained_tool_local_bytes=item.retained_tool_local_bytes,
            requester=exclude, claimed_monotonic_s=time.monotonic(),
            request_ids=list(item.request_ids))
        return state

    def evict_one_for_watermark(self, *, tier: SnapshotTier | None = None,
                                exclude: str = "", reason: str = "local_high_watermark",
                                candidate: ReclaimVictim | None = None, gap: int = 0,
                                ticket: object | None = None, scope: str = 'local',
                                reservations=None) -> bool:
        """Atomically claim one actual idle session, then checkpoint its configured scope."""
        # Only the explicit Cube capacity retry bypasses demand targeting.
        directed = self._target_creation and scope == 'local' and reason != 'cube_restore_capacity'
        if candidate is None and directed:
            victim = self._claim_for_demand(exclude)
        elif candidate is None and reason != 'cube_restore_capacity':
            plan = self.victim_plan(exclude, scope=scope, gap=gap, reservations=reservations)
            if plan == []:
                return False
            candidate = plan[0] if plan else None
        with self._condition:
            if candidate is not None:
                victim = self._claim_measured_victim_locked(candidate, exclude, gap, ticket)
            elif not directed:
                victim = self._claim_victim_locked(exclude=exclude)
            if victim is None:
                return False
            if exclude and reason == 'memory_admission':
                victim.snapshot_victim_selection = dict(victim.snapshot_victim_selection or {},
                    requester=exclude, claimed_monotonic_s=time.monotonic(),
                    request_ids=list(victim.model_waits))
            # Response delivery and Tool start remain fenced until release.
            # Optional Runtime revalidation may retain the resident Runtime;
            # it never publishes the response while Tool is checkpointing.
            runtime = (victim.runtime_lifecycle if self.policy.runtime_snapshot and not victim.shared_runtime
                       and bool(victim.model_waits) and not victim.response_ready
                       and victim.runtime_lifecycle is not None
                       and victim.runtime_lifecycle.resident else None)
        capacity_skipped = False
        reservations_ready = False
        runtime_only = candidate is not None and candidate.selected_runtime is not None
        paused = 0
        checkpoint_started = time.monotonic()
        victim.runtime_checkpoint_decision = None
        try:
            with checkpoint_reservations((None if runtime_only else victim.lifecycle, runtime), tier) as tier:
                reservations_ready = True
                # Validate and fence Runtime before checkpointing either half
                # of the pair.  If the waiting Agent has already exited, leave
                # Tool resident too and let the owning session clean itself up.
                if runtime is not None and victim.pair_before_pause is not None:
                    victim.pair_before_pause()
                tool_elapsed = None if runtime_only else victim.checkpoint(victim.lifecycle, tier)
                tool_checkpoint_cost = time.monotonic() - checkpoint_started
                if tool_elapsed is not None and runtime is not None:
                    # The Tool VM is already gone. Keep the pair fence until
                    # Runtime finishes, but unrelated demand can use the space.
                    with self._condition:
                        self.demand.reclaiming.pop((self.demand_scope, victim.session_id), None)
                    self.memory_released()
                runtime_elapsed = None
                runtime_candidate = runtime
                runtime_checkpoint_started = checkpoint_started if runtime_only else time.monotonic()
                if (runtime is not None
                        and self.policy.runtime_checkpoint != 'always'):
                    with self._condition:
                        decision = self._runtime_checkpoint_decision_locked(victim)
                        victim.runtime_checkpoint_decision = decision
                    if not decision['checkpoint']:
                        runtime = None
                if runtime is not None:
                    if victim.runtime_before_pause is not None:
                        victim.runtime_before_pause()
                    runtime_elapsed = victim.checkpoint(runtime, tier)
                runtime_cost = time.monotonic() - runtime_checkpoint_started
                if self.snapshot_costs is not None:
                    for role, elapsed, cost in (
                            ('tool', tool_elapsed, tool_checkpoint_cost),
                            ('runtime', runtime_elapsed, runtime_cost)):
                        if elapsed is not None:
                            key = self.snapshot_cost_key(victim.session_id, role)
                            self.snapshot_costs.observe(key, 'checkpoint', elapsed, total_seconds=cost)
            paused = sum(v is not None for v in (tool_elapsed, runtime_elapsed))
            # Read the lifecycle under its own lock, outside the admission
            # condition. Retaining an eligible Runtime is an observed zero.
            sample_runtime = (runtime_candidate is not None and paused > 0
                              and candidate is not None and candidate.release_s > 0
                              and candidate.scope == 'local')
            if sample_runtime:
                released = (runtime_candidate.checkpoint_local_anon_drop_bytes
                            if runtime_elapsed is not None else 0)
            with self._condition:
                if sample_runtime:
                    self._record_runtime_release(runtime_candidate, victim.runtime_saves > 0,
                                                 released, runtime_cost if runtime_elapsed is not None else 0.)
                if runtime_elapsed is not None:
                    victim.runtime_saves += 1
                self.pause_count += paused
                if (paused and self.policy.reuse_paused_capacity
                        and (self._new_session_admission_blocked
                             or (victim.snapshot_victim_selection or {}).get('order') == 'creation_gap')
                        and not victim.response_ready):
                    self._paused_for_creation = victim.session_id
                self.pause_service_seconds += sum(v for v in (tool_elapsed, runtime_elapsed) if v is not None)
            if paused and self.on_pressure_pause is not None:
                self.on_pressure_pause(victim, tool_elapsed, runtime_elapsed, reason)
            return bool(paused)
        except WarmCapacityError:
            if reservations_ready:
                # A post-pause accounting failure is not ordinary capacity
                # backpressure and must remain visible to the experiment.
                raise
            # Capacity exhaustion is ordinary backpressure, not an Agent or
            # arm failure. Pair reservations ensure neither VM paused for it.
            capacity_skipped = True
            self.checkpoint_capacity_skips += 1
            return False
        finally:
            with self._condition:
                self.release_victim(victim)
                if capacity_skipped:
                    victim.eviction_eligible = not victim.tool_active and not victim.response_ready

    def _runtime_checkpoint_decision_locked(self, state: SessionState) -> dict:
        """Recheck Runtime after the pair fence and any Tool checkpoint.

        Admission and the pair fence stay unchanged. Unknown/expired forecasts
        permit ordinary reclamation; congestion is not included in the cost gate.
        """
        decision = dict(policy=self.policy.runtime_checkpoint, checkpoint=True,
                        reason='response_pending', remaining_seconds=None,
                        threshold_seconds=None)
        if state.shared_runtime:
            return {**decision, 'checkpoint': False, 'reason': 'shared_runtime'}
        if state.response_ready or not state.model_waits:
            return {**decision, 'checkpoint': False, 'reason': 'response_already_ready'}
        if self.policy.runtime_checkpoint == 'amortized':
            now = time.monotonic()
            values = [self._gpu_response_remaining(w, now) for w in state.model_waits.values()]
            # A single imminent response is enough to need Runtime, even if
            # another concurrent request has no usable forecast.
            remaining = min((v for v in values if v is not None), default=None)
            key = self.snapshot_cost_key(state.session_id, 'runtime', next_save=True)
            cost = sum(self.snapshot_costs.estimate(key, op)[0]
                       for op in ('checkpoint', 'restore', 'ready'))
            config = self.policy.snapshot_timing
            threshold = cost + config.safety_margin_seconds + config.minimum_released_seconds
            if config.runtime_respect_prewarm:
                # Keep the full pair preparation margin even if Tool stays live.
                lead = self._snapshot_budget(state, reclaim=True)['lead_seconds']
                checkpoint = self.snapshot_costs.estimate(key, 'checkpoint')[0]
                threshold = checkpoint + lead + config.minimum_released_seconds
                decision.update(restore_lead_seconds=lead)
                if state.runtime_saves and config.prewarm_forecast == 'pressure':
                    # A repeatedly dirtied Runtime is expensive to freeze.
                    # Require one additional round trip of useful residency
                    # before the median return, with Tool already released.
                    # P25 is a congestion-dependent restore deadline, not a
                    # second eviction forecast that discards useful residency.
                    decision.update(previous_saves=state.runtime_saves,
                                    runtime_roundtrip_seconds=cost)
                    threshold += max(0., cost - config.minimum_released_seconds)
            decision.update(remaining_seconds=remaining, threshold_seconds=threshold)
            if remaining is None:
                decision['reason'] = 'forecast_unavailable'
                if config.runtime_respect_prewarm:
                    decision['checkpoint'] = False
            elif remaining <= threshold:
                decision.update(checkpoint=False, reason='insufficient_residency_window')
        return decision

    def materialize(self, session_id: str, amount_mib: int,
                    operation: Callable[[], float], timeout_s: float) -> tuple[float, float]:
        """Reserve a VM's configured footprint before its create call."""
        waited = self.acquire(
            session_id, amount_mib, timeout_s, wait_class="create",
        )
        try:
            return operation(), waited
        finally:
            self.release(session_id, amount_mib, wait_class='create')

    def restore(self, session_id: str, amount_mib: int,
                operation: Callable[[], float], timeout_s: float, *,
                speculative: bool = False, admission_info: dict | None = None,
                migration_source: PolicyCoordinator | None = None) -> tuple[float, float]:
        """Reserve a VM footprint, restore, and try one capacity recovery."""
        with span('restore.reservation'):
            waited = self.acquire(
                session_id, amount_mib, timeout_s, wait_class="restore",
                speculative=speculative, admission_info=admission_info,
                migration_source=migration_source,
            )
        try:
            try:
                with span('restore.service'):
                    elapsed = operation()
                self.resume_count += 1
                self.resume_service_seconds += elapsed
                return elapsed, waited
            except Exception as first:
                if getattr(first, "status_code", None) != 409:
                    raise
                if not self.evict_one_for_watermark(
                        exclude=session_id, reason="cube_restore_capacity"):
                    raise RuntimeError(
                        "CubeSandbox restore capacity rejection with no reclaimable idle VM pair; "
                        "free LOCAL/WARM capacity or reduce concurrency"
                    ) from first
                with span('restore.service'):
                    elapsed = operation()  # second rejection is deliberately final
                self.resume_count += 1
                self.resume_service_seconds += elapsed
                return elapsed, waited
        finally:
            self.release(session_id, amount_mib, wait_class='restore')

    def _idle_candidates_locked(self, exclude: str, *, states=None) -> list[SessionState]:
        if states is None:
            states = self._sessions.values()
        candidates = [state for state in states
                      if state.session_id != exclude and state.eviction_eligible
                      and not state.eviction_in_progress and not state.migration_in_progress
                      and not state.tool_active and state.lifecycle.resident
                      and not any(self._gpu_prewarm_protected(w, time.monotonic(), state)
                                  for w in state.model_waits.values())]
        if self.policy.eviction in {
                EvictionPolicy.WAIT_AWARE_PRESSURE, EvictionPolicy.GPU_AWARE_PRESSURE}:
            # A request remains idle until its actual response is generated.
            # GPU-aware selection additionally requires a fresh response forecast.
            candidates = [state for state in candidates
                          if bool(state.model_waits) and not state.response_ready]
        return candidates

    def _gpu_candidates_locked(self, candidates, *, creation=False):
        now = time.monotonic()
        for state in candidates:
            remaining = self._pair_response_remaining(state, now)
            if remaining is None or remaining <= 0:
                continue
            threshold = self.policy.gpu_reclaim_min_remaining_seconds
            if self.policy.snapshot_cost_aware_reclaim:
                budget = self._snapshot_budget(state, reclaim=True, creation=creation)
                threshold = budget['reclaim_threshold_seconds']
            if remaining >= threshold:
                yield remaining - threshold, state

    def _select_victim_locked(self, *, exclude: str) -> SessionState | None:
        if self.policy.reclamation is ReclamationPolicy.RESIDENT:
            return None
        candidates = self._idle_candidates_locked(exclude)
        if self.policy.eviction is EvictionPolicy.GPU_AWARE_PRESSURE:
            return max(self._gpu_candidates_locked(candidates), key=lambda item: (item[0], -item[1].last_used),
                       default=(None, None))[1]
        if self.policy.snapshot_victim_order == 'next_use':
            # Order the same safe candidate set; never withhold reclamation
            # because a signal is missing. No token-driven pressure sweeps.
            now = time.monotonic()
            ranked = [(self._pair_response_remaining(state, now), state)
                      for state in candidates]
            known = [(remaining, state) for remaining, state in ranked
                     if remaining is not None and remaining > 0]
            if known:
                return max(known, key=lambda item: (item[0], -item[1].last_used))[1]
        return min(candidates, key=lambda state: state.last_used, default=None)

    def _claim_victim_locked(self, *, exclude: str) -> SessionState | None:
        victim = self._select_victim_locked(exclude=exclude)
        if victim is not None:
            now = time.monotonic()
            victim.snapshot_victim_selection = ({
                'order': 'next_use', 'claimed_monotonic_s': now,
                'predicted_response_remaining_seconds': self._pair_response_remaining(victim, now),
                'request_ids': list(victim.model_waits),
            } if self.policy.snapshot_victim_order == 'next_use' else None)
            victim.eviction_in_progress = True
        return victim
