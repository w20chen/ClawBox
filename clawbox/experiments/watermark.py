"""LOCAL memory pressure, shared borrowing and idle VM reclaim."""
from __future__ import annotations

import time
from concurrent.futures import wait
from dataclasses import asdict
from threading import Event, Lock, RLock, Thread, local
from typing import Any, Literal, TYPE_CHECKING

from .control_timing import operation
from .numa_borrow import NumaBorrowUnavailable, NumaRebindIncomplete
from .policy import PressureCheckpointTimeout, PressureReclaimRejected, VICTIM_SAMPLE_BATCH
from .snapshot_pool import WarmCapacityError
from .spec import ReclamationPolicy

if TYPE_CHECKING:
    from clawbox.cube import CubeSandboxLifecycle
    from .measurements import EventWriter
    from .memory import NumaCgroupMemorySampler
    from .numa_borrow import SandboxNumaBorrower
    from .policy import PolicyCoordinator
    from .snapshot_pool import WarmSnapshotPool
    from .spec import ExperimentArm
    from .spec_types import SnapshotTier


class WatermarkController:
    """Enforce LOW/HIGH LOCAL hysteresis with shared-memory OOM protection."""

    def __init__(self, arm: ExperimentArm, coordinator: PolicyCoordinator,
                 sampler: NumaCgroupMemorySampler, borrower: SandboxNumaBorrower | None,
                 events: "EventWriter", *, shared_pool: WarmSnapshotPool | None = None,
                 node_id: str | None = None) -> None:
        self.arm = arm
        self.coordinator = coordinator
        self.sampler = sampler
        self.borrower = borrower
        self.shared_pool = shared_pool if shared_pool is not None else borrower.shared_pool
        self.node_id = node_id if node_id is not None else (borrower.node_id if borrower else None)
        self.events = events
        self.low = arm.resources.local_memory_low_watermark_mib * 1024 * 1024
        self.high = arm.resources.local_memory_high_watermark_mib * 1024 * 1024
        self.hard = arm.resources.local_memory_capacity_mib * 1024 * 1024
        self._lifecycles: dict[str, tuple[CubeSandboxLifecycle, CubeSandboxLifecycle]] = {}
        self._lock = RLock()
        self._borrow_lock = Lock()
        self._borrow_cursor = 0
        self.reclaim_executor = None
        self._reclaim_jobs = set()
        self._creation_scan = Lock()
        self._creation_jobs = set()
        self._creation_borrow = None
        self.placement_waiting: dict[str, tuple[str | None, int]] | None = None
        self._stop = Event()
        self._wake = Event()
        self._thread: Thread | None = None
        self._error: Exception | None = None
        self.high_crossings = 0
        self.high_overshoot_byte_seconds = 0.0
        self.hard_overshoot_byte_seconds = 0.0
        self.high_overshoot_seconds = 0.0
        self.hard_overshoot_seconds = 0.0
        self.peak_local_bytes = 0
        self.peak_admission_bytes = 0
        self.peak_shared_live_bytes = 0
        self.peak_combined_live_bytes = 0
        self.peak_shared_total_bytes = 0
        self.borrow_count = 0
        self.borrow_service_seconds = 0.0
        self.return_count = 0
        self.return_release_count = 0
        self.return_service_seconds = 0.0
        self.reclaim_rejection_count = 0
        self.checkpoint_timeout_count = 0
        self.low_route_fast_path_count = 0
        self._last_reactive_borrow_local_bytes: int | None = None
        self.memory_scheduling = getattr(arm.resources, 'memory_scheduling', 'static')
        self.borrow_cooldown = getattr(arm.resources, 'borrow_cooldown_seconds', 5.)
        self.return_cooldown = getattr(arm.resources, 'return_cooldown_seconds', 5.)
        self._last_borrow = float('-inf')
        self._last_return = float('-inf')
        self._borrow_result = local()

    def register(self, session_id: str, tool: CubeSandboxLifecycle,
                 runtime: CubeSandboxLifecycle) -> None:
        with self._lock:
            self._lifecycles[session_id] = (tool, runtime)

    def unregister(self, session_id: str) -> None:
        with self._lock:
            self._lifecycles.pop(session_id, None)

    def start(self) -> None:
        if self.memory_scheduling == 'joint' and self.coordinator.restore_headroom('restore', False):
            self.coordinator.restore_pressure_event = self._wake
        self._thread = Thread(target=self._run, name="memory-watermarks", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.coordinator.restore_pressure_event = None

    def drain_placement(self) -> None:
        """Finish sampler and Tool-initiated rebinds before bulk VM destruction."""
        if self._thread is not None:
            self._thread.join(timeout=30)
            if self._thread.is_alive():
                raise RuntimeError("memory watermark controller did not stop")
        if not self._borrow_lock.acquire(timeout=30):
            raise RuntimeError("shared memory borrow did not stop")
        self._borrow_lock.release()

    def stop(self) -> None:
        self.request_stop()
        self.drain_placement()
        with self._lock:
            jobs = tuple(self._reclaim_jobs)
        if jobs:
            wait(jobs)
            for job in jobs:
                self._reclaim_finished(job)
        if self._error is not None:
            raise RuntimeError(f"memory watermark controller failed: {self._error}") from self._error

    @operation('prepare.borrow')
    def _record_borrow(self, lifecycle: CubeSandboxLifecycle, *, reason: str) -> bool:
        # Rebinding a populated VM can spend seconds in the kernel.  A borrow
        # already in flight is pressure relief for this NUMA domain; making
        # every concurrent tool request queue behind the same mutex only moves
        # the admission queue into memory preparation and creates a long tail.
        # Let those callers return to the ordinary admission wait, which
        # rechecks capacity after the in-flight rebind publishes its relief.
        if not self._borrow_lock.acquire(blocking=False):
            self._borrow_result.rejection = 'borrow_in_progress'
            return False
        try:
            self._borrow_result.rejection = None
            if self._stop.is_set():
                self._borrow_result.rejection = 'controller_stopping'
                return False
            binding = getattr(lifecycle, '_session_binding', None)
            if binding is not None and binding.restore_domain.borrower is not self.borrower:
                self._borrow_result.rejection = 'session_changed_domain'
                return False
            if self.borrower is None or self.memory_scheduling in {'local_only', 'snapshot_only'}:
                self._borrow_result.rejection = 'borrowing_disabled'
                return False
            if (lifecycle.sandbox_id in set(self.borrower.borrowed())
                    and self.borrower.allocates_shared(lifecycle.sandbox_id)):
                return True
            if self.memory_scheduling == 'joint' and time.monotonic()-self._last_borrow < self.borrow_cooldown:
                self._borrow_result.rejection = 'borrow_cooldown'
                return False
            try:
                record = lifecycle.borrow_shared()
                if record is None:
                    self._borrow_result.rejection = 'lifecycle_not_resident'
                    return False
            except WarmCapacityError:
                self._borrow_result.rejection = 'shared_capacity_unavailable'
                return False
            except NumaRebindIncomplete as exc:
                self._borrow_result.rejection = 'borrow_rebind_incomplete'
                quarantined = lifecycle.quarantine_incomplete_rebind()
                self.events.write({
                    'event': 'shared_memory_borrow_rejected',
                    'role': lifecycle.role,
                    'reason': self._borrow_result.rejection,
                    'sandbox_id': lifecycle.sandbox_id,
                    'error': str(exc),
                    'quarantined': quarantined,
                    'reservation_retained': True,
                })
                return False
            except NumaBorrowUnavailable as exc:
                self._borrow_result.rejection = 'borrow_rebind_unavailable'
                self.events.write({
                    'event': 'shared_memory_borrow_rejected',
                    'role': lifecycle.role,
                    'reason': self._borrow_result.rejection,
                    'sandbox_id': lifecycle.sandbox_id,
                    'error': str(exc),
                })
                return False
            self.borrow_count += 1
            self._last_borrow = time.monotonic()
            self.borrow_service_seconds += record.service_seconds
            self._borrow_result.effect = asdict(record)
            if record.local_relief_bytes:
                self.coordinator.memory_released()
            self.events.write({
                "event": "shared_memory_borrowed",
                "role": lifecycle.role,
                "reason": reason,
                **asdict(record),
            })
            return True
        finally:
            self._borrow_lock.release()

    def _decision(self, action: str, reason: str, *,
                  context: Literal[
                      'active_progress', 'idle_reclaim', 'low_watermark_return', 'demand_restore',
                      'global_reclaim',
                  ],
                  attempted_actions: tuple[str, ...],
                  effect: dict[str, Any] | None = None):
        primary_action = {
            'active_progress': 'borrow',
            'demand_restore': 'reclaim',
            'global_reclaim': 'reclaim',
            'idle_reclaim': 'reclaim',
            'low_watermark_return': 'return',
        }[context]
        fallback_used = bool(
            attempted_actions
            and (
                attempted_actions[0] != primary_action
                or len(attempted_actions) > 1
            )
        )
        record = {'event': 'memory_scheduling_decision',
            'compute_node': self.node_id, 'action': action, 'reason': reason,
            'policy': self.memory_scheduling,
            'selection_policy': 'context-first', 'context': context,
            'primary_action': primary_action,
            'attempted_actions': list(attempted_actions),
            'fallback_used': fallback_used,
            'physical_effect': effect}
        if not getattr(self.events, 'compact_diagnostics', False):
            record['pool'] = self.shared_pool.snapshot()
        self.events.write(record)

    def _reclaim_one(self, *, reason: str,
                     tier: SnapshotTier | None = None,
                     exclude: str = "", **selection) -> bool:
        """Keep one timed-out Cube victim from killing the shared controller."""
        try:
            return self.coordinator.evict_one_for_watermark(
                tier=tier, exclude=exclude, reason=reason, **selection,
            )
        except Exception as exc:
            # Cube reports a server-side request timeout as ApiError(408).
            # The lifecycle has already reconciled the remote state and keeps
            # an ambiguous VM UNKNOWN; PolicyCoordinator also excludes the
            # claimed victim when it releases the claim.  This is therefore a
            # candidate failure, not a failure of this shared controller.
            native_timeout = isinstance(exc, PressureCheckpointTimeout)
            cause = exc.__cause__ if native_timeout else exc
            http_timeout = type(cause).__name__ == 'ApiError' and getattr(cause, 'status_code', None) == 408
            checkpoint_timeout = native_timeout or http_timeout
            if not checkpoint_timeout and not isinstance(
                    exc, PressureReclaimRejected):
                raise
            self.reclaim_rejection_count += 1
            if checkpoint_timeout:
                self.checkpoint_timeout_count += 1
            self.events.write({
                'event': 'memory_pressure_reclaim_rejected',
                'compute_node': self.node_id,
                'action': 'reclaim',
                'reason': reason,
                'rejection_reason': (
                    'cube_checkpoint_http_timeout' if http_timeout
                    else 'cube_checkpoint_native_timeout' if native_timeout
                    else 'pressure_candidate_unavailable'
                ),
                'status_code': getattr(cause, 'status_code', None),
                'error_type': type(cause).__name__,
                'error': str(exc),
                'controller_continues': True,
            })
            return False

    def set_reclaim_executor(self, executor):
        with self._lock:
            self.reclaim_executor = executor

    def _current_deficit(self, requester, deficit):
        current = {}
        if (not self._stop.is_set() and self.coordinator.blocked_restore(current) == requester
                and current['ticket'] is deficit['ticket']):
            return current
        return None

    def _reclaim_restore_gap(self, requester, reason, deficit):
        """Only the watermark thread batches work. Never queue a claimed VM."""
        if self._current_deficit(requester, deficit) is None:
            return False
        gap = deficit['gap_bytes']
        limit = self.shared_pool.snapshot_transfer_concurrency
        plan = self.coordinator.victim_plan(requester, gap=gap, limit=limit)
        if plan is None:
            return (self._current_deficit(requester, deficit) is not None
                    and self._reclaim_one(reason=reason, exclude=requester))
        if not plan:
            return False

        def pause(candidate):
            # A queued task may run after an earlier pause satisfied the ticket.
            current = self._current_deficit(requester, deficit)
            if current is None:
                return False
            return self._reclaim_one(reason=reason, exclude=requester, candidate=candidate,
                                     gap=current['gap_bytes'], ticket=deficit['ticket'])

        # Keep the watermark loop available for the next restore ticket.
        # Claims are taken inside each worker and are never counted as free RAM.
        with self._lock:
            executor = self.reclaim_executor
            if executor is not None:
                available = max(0, limit - len(self._reclaim_jobs))
                for item in plan[:available]:
                    job = executor.submit(pause, item)
                    self._reclaim_jobs.add(job)
                    job.add_done_callback(self._reclaim_finished)
                return bool(available)
        return pause(plan[0])

    def _reclaim_creation_gap(self, reason: str, exclude: str) -> str | None:
        """Overlap ordinary Tool saves only for a measured creation shortfall.

        None leaves pressure without a creation ticket on the normal path.
        No reservation or victim fence is held by queued jobs.
        """
        c = self.coordinator
        if self.reclaim_executor is None or c.snapshot_costs is None:
            return None
        # Two NUMA domains share the pool. Keep workers for demand restores.
        slots = self.shared_pool.snapshot_transfer_concurrency
        width = min(2, (slots - 2) // 2)
        if width < 2:
            return None
        deficit = {}
        requester = c.blocked_creation(deficit, low_bytes=self.low, requester=exclude)
        if requester is None:
            # The head may now fit. Never evict on a stale creation signal.
            return 'wait' if deficit else None
        if not self._creation_scan.acquire(blocking=False):
            return 'wait'
        try:
            if not c.snapshot_costs.parallel_reclaim_ok():
                width = 1
            with self._lock:
                available = width - len(self._creation_jobs)
                if available <= 0 or self._stop.is_set():
                    return 'wait'
            scope = deficit['scope']
            plan = c.victim_plan(requester, scope=scope, gap=deficit['gap_bytes'],
                                 limit=available, creation=True)
            if plan is None:
                return None

            def pause(candidate):
                current = {}
                if (self._stop.is_set() or c.blocked_creation(current, low_bytes=self.low) != requester
                        or current['ticket'] is not deficit['ticket'] or current['scope'] != scope):
                    return False
                return self._reclaim_one(reason=reason, exclude=requester,
                                         candidate=candidate, scope=scope,
                                         gap=current['gap_bytes'], ticket=current['ticket'])

            with self._lock:
                executor = self.reclaim_executor
                if self._stop.is_set() or executor is None:
                    return 'wait'
                if not plan:
                    return 'wait' if self._creation_jobs else 'unavailable'
                # At most one advisory scan for a fresh, undersized batch.
                # Never carry permission into an overlapping replacement batch.
                self._creation_borrow = None
                if (not self._creation_jobs and scope == 'local' and self.borrower is not None
                        and sum(v.estimates['local'] for v in plan) < deficit['gap_bytes']):
                    self._creation_borrow = (requester, deficit['ticket'], plan)
                for candidate in plan:
                    job = executor.submit(pause, candidate)
                    self._creation_jobs.add(job)
                    self._reclaim_jobs.add(job)
                    job.add_done_callback(self._reclaim_finished)
            return 'reclaim'
        finally:
            self._creation_scan.release()

    def _reclaim_finished(self, job):
        with self._lock:
            self._reclaim_jobs.discard(job)
            self._creation_jobs.discard(job)
            if not self._creation_jobs:
                self._creation_borrow = None
            if not job.cancelled():
                try:
                    job.result()
                except Exception as exc:
                    # Retain unexpected/accounting failures for the normal
                    # controller health check, including during shutdown.
                    self._error = self._error or exc
        self._wake.set()

    def _migration_available(self) -> bool:
        # Advisory only. The borrower rechecks under its per-VM lock.
        slot = self.shared_pool.rebind_lock
        if not slot.acquire(blocking=False):
            return False
        slot.release()
        return True

    def _borrow_during_creation(self, exclude: str) -> bool:
        """Overlap one rebind with actual, insufficient primary checkpoint claims."""
        batch = self._creation_borrow
        if batch is None or self.memory_scheduling != 'joint' or self._stop.is_set():
            return False
        requester, ticket, plan = batch
        if exclude and exclude != requester:
            return False
        c = self.coordinator

        def active():
            # Called under the admission condition. A queued future, a
            # completed save or an unrelated victim cannot authorize migration.
            return (not self._stop.is_set() and not c._progress_waiters
                    and c._waiters and c._waiters[0] is ticket
                    and all(c.demand.reclaiming.get((c.demand_scope, v.state.session_id))
                            is v.estimates for v in plan))

        with c._condition:
            if not active():
                return False
        with self._lock:
            if self._creation_borrow is not batch:
                return False
            self._creation_borrow = None
        if time.monotonic()-self._last_borrow < self.borrow_cooldown:
            return False
        target = self._next_borrow_candidate(exclude=requester, creation=True)
        if target is None:
            return False
        sid, vm = target
        if vm.configured_memory_bytes > self.shared_pool.borrow_headroom_bytes:
            return False
        # Reprice the very same request after unlocked NUMA reads. Estimates
        # suppress redundant work only. Admission still requires real relief.
        sampled = c._admission_snapshot(0, 0, existing_progress=False)
        with c._condition:
            req = c._waiter_requests.get(ticket)
            if (not active() or req is None or req.wait_class != 'create'
                    or req.session_id != requester):
                return False
            info = {}
            reasons = c._queued_pressure_locked(req, *sampled, info=info)
            if (reasons != ('configured_memory_budget',) or not active()
                    or c._waiter_requests.get(ticket) is not req
                    or info['checked_charge_bytes'] - info['effective_budget_bytes']
                    <= c._pending_reclaim_locked('local')):
                return False
            state = c._sessions.get(sid)
            if (state is None or (state.lifecycle is not vm and
                                  (state.runtime_lifecycle is not vm or state.shared_runtime))
                    or not vm.resident or state.restoring_role or state.checkpoint_failure
                    or not c._idle_candidates_locked(requester, states=(state,))
                    or not c.claim_memory_return(sid)):
                return False
        try:
            return self._record_borrow(vm, reason='creation_gap_during_checkpoint')
        finally:
            c.release_memory_return(sid)

    def _next_borrow_candidate(self, *, exclude: str = '', creation: bool = False
                               ) -> CubeSandboxLifecycle | tuple[str, CubeSandboxLifecycle] | None:
        if self.borrower is None or not self._migration_available():
            return None
        # Ranking reads every candidate's NUMA cgroup. Under pressure this can
        # consume seconds only to choose a VM that reserve_borrow must reject.
        # Include potentially reclaimable snapshot storage in this bound;
        # reservation reclaims it and rechecks capacity under the pool lock.
        headroom = self.shared_pool.borrow_headroom_bytes
        if not creation and self.shared_pool.managed_store_reclaim is not None:
            headroom = self.shared_pool.borrow_reclaim_headroom_bytes
        if headroom == 0:
            self._borrow_result.rejection = 'shared_capacity_unavailable'
            return None
        borrowed = set(self.borrower.borrowed())
        with self._lock:
            candidates = [
                (session_id, lifecycle) if creation else lifecycle
                for session_id, session in self._lifecycles.items() if session_id != exclude
                for lifecycle in session
                if lifecycle.resident
                and 0 < (lifecycle.configured_memory_bytes or 0) <= headroom
            ]
            if candidates:
                start = self._borrow_cursor % len(candidates)
                width = min(len(candidates), max(
                    VICTIM_SAMPLE_BATCH, self.shared_pool.snapshot_transfer_concurrency))
                candidates = [candidates[(start+i) % len(candidates)] for i in range(width)]
                self._borrow_cursor = start + width
        if not candidates:
            self._borrow_result.rejection = 'no_capacity_eligible_borrow_candidate'
        if creation:
            # Filter only the bounded rotating sample. Do not let a large,
            # active or already checkpointing VM mask another idle borrower.
            c = self.coordinator
            with c._condition:
                candidates = [(sid, vm) for sid, vm in candidates
                              if (state := c._sessions.get(sid)) is not None
                              and not state.restoring_role and not state.checkpoint_failure
                              and (vm is state.lifecycle or not state.shared_runtime)
                              and c._idle_candidates_locked(exclude, states=(state,))]
        ranked = []
        for item in candidates:
            candidate = item[1] if creation else item
            if self._stop.is_set():
                return None
            if (candidate.sandbox_id in borrowed
                    and self.borrower.allocates_shared(candidate.sandbox_id)):
                continue
            # A joint-policy scan is advisory. An in-flight VM operation
            # can outlast the entire scan or even wait on bulk teardown.
            observation = candidate.observe_borrow_candidate(wait=self.memory_scheduling != 'joint')
            if observation is not None:  # checkpoint/cleanup may have won the lifecycle lock
                if creation and not observation.local_bytes:
                    continue
                ranked.append((-observation.local_bytes, candidate.sandbox_id or "", item))
        return min(ranked, key=lambda item: item[:2])[2] if ranked else None

    @operation('prepare.joint_reclaim')
    def _joint_relieve_pressure(self, *,
                               preferred_borrow: CubeSandboxLifecycle | None = None,
                               defer_reclaim: bool = False,
                               context: Literal['active_progress', 'idle_reclaim', 'demand_restore',
                                                'global_reclaim'],
                               exclude: str = "",
                               deficit: dict | None = None,
                               reason: str) -> str:
        """Try each safe action once in the order required by its context."""
        if context not in {'active_progress', 'idle_reclaim', 'demand_restore', 'global_reclaim'}:
            raise ValueError(f"unknown pressure-relief context: {context}")
        self._borrow_result.rejection = None
        borrowing_enabled = (context != 'global_reclaim' and self.borrower is not None
                             and self.memory_scheduling not in {'local_only', 'snapshot_only'})
        # All domains share one physical migration slot. Avoid a full NUMA
        # candidate scan and a predictably rejected rebind while it is busy.
        borrow_available = (borrowing_enabled and not self._borrow_lock.locked()
                            and self._migration_available())
        if borrowing_enabled and not borrow_available:
            self._borrow_result.rejection = 'borrow_in_progress'
        # A borrow already in flight is the active request's primary relief.
        # Do not checkpoint an unrelated idle session while that action is
        # merely pending. The ordinary admission loop will recheck capacity.
        if context == 'active_progress' and borrowing_enabled and not borrow_available:
            self._decision(
                'wait', self._borrow_result.rejection or reason,
                context=context, attempted_actions=(),
            )
            return 'wait'

        order = (
            ('borrow', 'reclaim')
            if context == 'active_progress'
            else ('reclaim', 'borrow')
        )
        attempted: list[str] = []
        for action in order:
            if self._stop.is_set():
                self._decision('wait', 'controller_stopping', context=context,
                               attempted_actions=tuple(attempted))
                return 'wait'
            if action == 'reclaim':
                if defer_reclaim:
                    # Prediction is a routing hint. The normal Tool admission check
                    # below the routing call accounts for all outstanding claims.
                    self._decision('defer', 'tool_admission_recheck', context=context,
                                   attempted_actions=tuple(attempted))
                    return 'defer'
                attempted.append(action)
                if deficit is not None:
                    reclaimed = self._reclaim_restore_gap(exclude, reason, deficit)
                else:
                    creation = (self._reclaim_creation_gap(reason, exclude)
                                if context in ('idle_reclaim', 'global_reclaim') else None)
                    if creation == 'wait':
                        if (context == 'idle_reclaim' and borrow_available
                                and self._creation_borrow is not None
                                and self._borrow_during_creation(exclude)):
                            self._decision('borrow', 'creation_gap_during_checkpoint',
                                           context=context, attempted_actions=('reclaim', 'borrow'),
                                           effect=getattr(self._borrow_result, 'effect', None))
                            return 'borrow'
                        self._decision('wait', 'creation_recheck', context=context,
                                       attempted_actions=tuple(attempted))
                        return 'wait'
                    reclaimed = creation == 'reclaim'
                    if creation is None:
                        if context == 'global_reclaim':
                            reclaimed = self._reclaim_one(reason=reason, exclude=exclude, scope='global')
                        else:
                            reclaimed = self._reclaim_one(reason=reason, exclude=exclude)
                if reclaimed:
                    self._decision(
                        'reclaim', reason, context=context,
                        attempted_actions=tuple(attempted),
                    )
                    return 'reclaim'
                if self.coordinator.reclaim_pending(
                        'global' if context == 'global_reclaim' else 'local',
                        deficit['gap_bytes'] if deficit else 0):
                    self._decision('wait', 'reclaim_in_progress', context=context,
                                   attempted_actions=tuple(attempted))
                    return 'wait'
            if action == 'borrow':
                if not borrow_available:
                    continue
                if context == 'active_progress' and preferred_borrow is None:
                    continue
                attempted.append(action)
                if context == 'demand_restore':
                    if deficit is not None and self._current_deficit(exclude, deficit) is None:
                        break
                    candidate = self._next_borrow_candidate(exclude=exclude)
                    borrowed = candidate is not None and self._record_borrow(candidate, reason=reason)
                else:
                    borrowed = (
                        self._record_borrow(preferred_borrow, reason=reason)
                        if preferred_borrow is not None else self._borrow_one()
                    )
                if borrowed:
                    self._decision(
                        'borrow', reason, context=context,
                        attempted_actions=tuple(attempted),
                        effect=getattr(self._borrow_result, 'effect', None),
                    )
                    return 'borrow'
        # An unfunded live loan can be enabled by retiring a borrower even
        # when it has almost no LOCAL pages. Only act on a real blocked loan.
        if (not self._stop.is_set() and context in {'active_progress', 'demand_restore'}
                and self._borrow_result.rejection in {'shared_capacity_unavailable',
                                                    'no_capacity_eligible_borrow_candidate'}
                and (deficit is None or self._current_deficit(exclude, deficit) is not None)):
            reservations = self.shared_pool.borrow_reservations()
            if reservations:
                attempted.append('reclaim_warm')
                if self._reclaim_one(reason='borrow_capacity', exclude=exclude,
                                     scope='warm', reservations=reservations):
                    self._decision('reclaim', 'borrow_capacity', context=context,
                                   attempted_actions=tuple(attempted))
                    return 'reclaim'
        self._decision(
            'wait', self._borrow_result.rejection or reason,
            context=context, attempted_actions=tuple(attempted),
        )
        return 'wait'

    @operation('prepare.route')
    def route_progress_to_shared(self, lifecycle: CubeSandboxLifecycle,
                                 predicted_increment_mib: int, *,
                                 session_id: str) -> bool:
        """Borrow before an existing Tool's prediction would cross LOCAL HARD."""
        if self._stop.is_set() or self.borrower is None or self.memory_scheduling in {'local_only', 'snapshot_only'}:
            return False
        if (lifecycle.sandbox_id in set(self.borrower.borrowed())
                and self.borrower.allocates_shared(lifecycle.sandbox_id)):
            return True
        # The watermark thread samples this domain every configured interval
        # and ``peak_local_bytes`` never decreases.  While that observed peak
        # plus every nominal pending claim still fits below LOW, this request
        # cannot require a HIGH/HARD routing action.  Avoid taking the global
        # admission condition and rereading NUMA files for every Tool call in
        # that abundant-capacity interval.  Once the conservative upper bound
        # reaches LOW, retain the exact locked check below.
        if self.progress_fits_below_low(predicted_increment_mib):
            return False
        if not self.coordinator.local_commitment_exceeds(
                predicted_increment_mib,
                self.high if self.memory_scheduling == 'joint' else self.hard):
            return False
        if not getattr(lifecycle, 'resident', True):
            return False
        if self.memory_scheduling == 'joint':
            action = self._joint_relieve_pressure(
                preferred_borrow=lifecycle, context='active_progress',
                exclude=session_id, reason='predicted_local_high_guard',
                defer_reclaim=self.arm.policy.defer_tool_reclaim,
            )
            return action == 'borrow'
        # Lack of shared capacity means wait on LOCAL admission, not fabricate
        # shared headroom or invalidate an otherwise healthy execution.
        borrowed = self._record_borrow(lifecycle, reason=(
            'predicted_local_high_guard' if self.memory_scheduling == 'joint'
            else 'predicted_local_hard_guard'))
        return borrowed

    @operation('prepare.below_low')
    def progress_fits_below_low(self, predicted_increment_mib: int) -> bool:
        """Use sampled peak plus nominal claims for the no-pressure fast path."""
        demand = getattr(self.coordinator, 'demand', None)
        capacity_claims = getattr(self.coordinator, '_capacity_claims', None)
        if demand is not None and not capacity_claims:
            pending = demand.pending_upper_bound(
                getattr(self.coordinator, 'demand_scope', None),
            )
            predicted = predicted_increment_mib * 1024 * 1024
            headroom = int(getattr(
                self.coordinator, 'operation_headroom_bytes', 0,
            ))
            if max(self.peak_local_bytes, self.peak_admission_bytes) + pending + predicted + headroom <= self.low:
                self.low_route_fast_path_count += 1
                return True
        return False

    def _borrow_one(self) -> bool:
        candidate = self._next_borrow_candidate()
        return bool(candidate is not None and self._record_borrow(candidate, reason=(
            'local_high_or_blocked_demand' if self.memory_scheduling == 'joint'
            else 'observed_local_hard_guard')))

    def _return_room(self, local_used_bytes: int) -> int:
        """Leave room for one real creation, even between NUMA retries."""
        room = self.high - local_used_bytes
        if self.placement_waiting is None:
            return room
        c = self.coordinator
        with c._condition:
            # Prefer the actual local ticket. Placement keeps the original
            # request while its 200 ms admission ticket moves between nodes.
            waiting = self.placement_waiting
            if not waiting:
                return room
            request = (next(r for r in c._waiter_requests.values() if r.wait_class == 'create')
                       if c._waiter_requests.creation_count else None)
            if request is not None:
                sid, amount = request.session_id, request.amount_bytes
            else:
                for sid, (fixed, amount) in waiting.items():
                    if ((fixed is None or fixed == c.demand_scope)
                            and (sid, 'create') not in c.demand.claims):
                        break
                else:
                    return room
            # An optional return can defer on the nominal bound. Never sample
            # cgroups, grant a claim or credit expected relief on this path.
            spare = (c.budget_bytes - max(local_used_bytes, sum(c._capacity_claims.values()))
                     - c.demand.pending_upper_bound(c.demand_scope)
                     - c.operation_headroom_bytes - amount)
            if spare <= 0:
                return spare
            return min(room, spare - sum(c.creation_headroom(sid)))

    def _return_one(self, local_used_bytes: int) -> bool:
        """Return a VM only when observed shared pages fit the spare LOCAL space."""
        if self.borrower is None or self.memory_scheduling != 'joint':
            return False
        now = time.monotonic()
        if now - max(self._last_borrow, self._last_return) < self.return_cooldown:
            return False
        borrowed = set(self.borrower.borrowed())
        if not borrowed:
            return False
        room = self._return_room(local_used_bytes)
        if room <= 0:
            return False
        with self._lock:
            lifecycles = {
                lifecycle.sandbox_id: (session_id, lifecycle)
                for session_id, session in self._lifecycles.items()
                for lifecycle in session
                if lifecycle.resident and lifecycle.sandbox_id in borrowed
            }
        candidates = []
        for sandbox_id, (session_id, lifecycle) in lifecycles.items():
            if self._stop.is_set():
                return False
            # Observe through the lifecycle lock.  A session can finish and
            # remove its cgroup after the registry snapshot above; in that
            # case it is no longer a return candidate, not a controller-wide
            # failure.
            observation = lifecycle.observe_borrow_candidate(wait=False)
            if observation is None:
                continue
            # A residual shared page keeps the capacity reservation alive, but
            # a VM already rebound to LOCAL is not another return candidate.
            if observation.effective_mems != str(self.borrower.shared_node):
                continue
            if observation.shared_bytes <= room:
                candidates.append((observation.shared_bytes, sandbox_id,
                                   session_id, lifecycle, observation))
        if not candidates:
            return False
        # An arrival or new claim can consume spare space during the scan.
        room = self._return_room(local_used_bytes)
        record = None
        before = None
        lifecycle = None
        for shared, _sandbox_id, session_id, candidate, observation in sorted(candidates):
            if self._stop.is_set() or shared > room:
                return False
            binding = getattr(candidate, '_session_binding', None)
            if binding is not None and binding.restore_domain.borrower is not self.borrower:
                continue
            coordinate_tool = candidate.role == "tool"
            if coordinate_tool and not self.coordinator.claim_memory_return(session_id):
                continue
            try:
                try:
                    record = candidate.return_local_memory()
                except NumaRebindIncomplete as exc:
                    quarantined = candidate.quarantine_incomplete_rebind()
                    self.events.write({
                        'event': 'shared_memory_return_rejected',
                        'role': candidate.role,
                        'reason': 'return_rebind_incomplete',
                        'sandbox_id': candidate.sandbox_id,
                        'error': str(exc),
                        'quarantined': quarantined,
                        'reservation_retained': True,
                    })
                    record = None
            finally:
                if coordinate_tool:
                    self.coordinator.release_memory_return(session_id)
            if record is not None:
                lifecycle = candidate
                before = observation
                break
        if record is None or lifecycle is None or before is None:
            return False
        self.return_count += 1
        self.return_release_count += int(record.reservation_released)
        self.return_service_seconds += record.service_seconds
        self._last_return = time.monotonic()
        effect = asdict(record)
        effect['eligibility_observation'] = asdict(before)
        self.events.write({
            'event': 'shared_memory_returned', 'role': lifecycle.role,
            'reason': 'local_low_hysteresis', **asdict(record),
        })
        self._decision(
            'return', 'local_low_hysteresis', context='low_watermark_return',
            attempted_actions=('return',), effect=effect,
        )
        return True

    def _run(self) -> None:
        previous = time.monotonic()
        above_high = False
        try:
            while not self._stop.is_set():
                self._wake.wait(self.sampler.interval_s)
                self._wake.clear()
                if self._stop.is_set():
                    break
                now = time.monotonic()
                elapsed = max(0.0, now - previous)
                previous = now
                above_high = self._sample_once(elapsed, above_high)
        except Exception as exc:
            self._error = exc
            try:
                self.events.write({
                    'event': 'memory_watermark_controller_failed',
                    'compute_node': self.node_id,
                    'error_type': type(exc).__name__,
                    'error': str(exc),
                })
            except Exception:
                pass

    def _sample_once(self, elapsed: float, above_high: bool) -> bool:
        """Apply one deterministic watermark decision; split out for audit tests."""
        if self._error is not None:
            raise self._error
        local, shared, combined = self.sampler.tier_usage()
        charged_local = local
        local, local_free = self.sampler.pressure_usage(charged_local)
        accounted_excess = self.shared_pool.observe_shared_live(shared)
        if accounted_excess:
            try:
                spilled = self.shared_pool.spill_observed_excess()
            except WarmCapacityError as exc:
                self.events.write({
                    "event": "warm_resident_headroom_blocked",
                    "compute_node": self.node_id,
                    "accounted_excess_bytes": accounted_excess,
                    "shared_live_used_bytes": shared,
                    "error": str(exc),
                })
            else:
                self.events.write({
                    "event": "warm_resident_headroom_restored",
                    "compute_node": self.node_id,
                    "accounted_excess_bytes": accounted_excess,
                    "shared_live_used_bytes": shared,
                    "spilled_generations": len(spilled),
                    "spilled_allocated_bytes": sum(
                        item.allocated_bytes for item in spilled
                    ),
                })
        pool = self.shared_pool.snapshot()
        snapshot_claim = (int(pool["reserved_bytes"]) + int(pool["committed_bytes"])
                          + int(pool["managed_snapshot_bytes"]))
        # Current shared residency already includes its pre-run cache. Only
        # pre-existing WARM files lie outside this sample and the run ledger.
        # Try the existing asynchronous spill path before treating a measured
        # overage as irrecoverable.
        external_warm = int(pool["external_warm_bytes"])
        shared_total = shared + snapshot_claim + external_warm
        if pool.get('shared_accounting_basis') == 'whole_numa_physical':
            shared_total = int(pool['physical_shared_used_bytes'])
        self.peak_local_bytes = max(self.peak_local_bytes, charged_local)
        self.peak_admission_bytes = max(self.peak_admission_bytes, local)
        self.peak_shared_live_bytes = max(self.peak_shared_live_bytes, shared)
        self.peak_combined_live_bytes = max(self.peak_combined_live_bytes, combined)
        self.peak_shared_total_bytes = max(self.peak_shared_total_bytes, shared_total)
        shared_limit = int(pool.get('physical_shared_limit_bytes', pool['capacity_bytes']))
        if shared_total > shared_limit:
            raise RuntimeError(
                "shared NUMA physical capacity exceeded after spill: "
                f"live={shared} snapshot_claim={snapshot_claim} "
                f"external_warm={external_warm} "
                f"capacity={shared_limit}"
            )
        self.high_overshoot_byte_seconds += max(0, local - self.high) * elapsed
        self.hard_overshoot_byte_seconds += max(0, local - self.hard) * elapsed
        if local > self.high:
            self.high_overshoot_seconds += elapsed
        if local > self.hard:
            self.hard_overshoot_seconds += elapsed
        if local >= self.high and not above_high:
            above_high = True
            self.coordinator.set_new_session_admission_blocked(True)
            self.high_crossings += 1
            self.events.write({
                "event": "local_high_watermark_crossed", "compute_node": self.node_id,
                "local_used_bytes": charged_local, "shared_live_used_bytes": shared,
                "admission_used_bytes": local, "local_free_bytes": local_free,
                "combined_live_used_bytes": combined,
            })
        if local <= self.low and above_high:
            above_high = False
            self.coordinator.set_new_session_admission_blocked(False)
            self.events.write({
                "event": "local_low_watermark_reached", "compute_node": self.node_id,
                "local_used_bytes": charged_local, "shared_live_used_bytes": shared,
                "admission_used_bytes": local, "local_free_bytes": local_free,
            })
        if self.memory_scheduling == 'joint' and self._thread is not None:
            deficit = {}
            requester = self.coordinator.blocked_restore(deficit)
            if requester is not None:
                self._joint_relieve_pressure(context='demand_restore', exclude=requester,
                                             reason='restore_local_deficit', deficit=deficit)
                return above_high
        blocked_demand = (
            self.coordinator.blocked_demand_pressure()
            if self.memory_scheduling == 'joint' else False
        )
        if local <= self.low and not above_high and not blocked_demand:
            if self._return_one(local):
                return above_high
        joint_pressure = self.memory_scheduling == 'joint' and (
            above_high or blocked_demand)
        if joint_pressure:
            self._joint_relieve_pressure(reason=(
                'local_high_or_blocked_demand' if above_high
                else 'blocked_demand_below_high'
            ), context='global_reclaim' if blocked_demand == 'global' else 'idle_reclaim')
            return above_high
        if above_high and self.arm.policy.reclamation is ReclamationPolicy.SNAPSHOT_PAUSE:
            if self._joint_relieve_pressure(
                    reason="local_high_watermark", context='idle_reclaim') != "wait":
                return above_high
        if self.memory_scheduling in {'local_only', 'snapshot_only'}:
            return above_high
        if local >= self.hard:
            # cpuset rebinding redirects future faults but can leave existing
            # pages on LOCAL. Borrow again only
            # when LOCAL keeps growing, not every 200 ms while the same pages
            # remain charged on the original compute node.
            growth_step = 64 * 1024 * 1024
            if (self._last_reactive_borrow_local_bytes is None
                    or local >= self._last_reactive_borrow_local_bytes + growth_step):
                if not self._borrow_one() and not self._stop.is_set():
                    raise RuntimeError("LOCAL hard watermark reached with no borrowable VM")
                self._last_reactive_borrow_local_bytes = local
        return above_high
