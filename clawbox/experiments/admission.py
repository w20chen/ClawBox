"""Atomic physical-demand accounting shared by every compute domain.

Reservations cover only growth not already visible in the measured charge.
CPU placement, runtime congestion enforcement and snapshot policy are external.
"""
from dataclasses import dataclass, replace
from contextlib import contextmanager
from contextvars import ContextVar
from concurrent.futures import Future, ThreadPoolExecutor, ProcessPoolExecutor
import multiprocessing
from threading import Condition, Lock
from typing import Callable
from pathlib import Path
from .control_timing import span, operation
from .admission_lock import AdmissionLock, ProgressLock
from .memory_charge import MemoryChargeSample, read_charge_plans
import os
import time


class AdmissionCancelled(RuntimeError):
    """A stopping preparation left admission before committing memory."""


_admission_cancellation = ContextVar('admission_cancellation', default=None)


@contextmanager
def cancellable_admission(cancelled):
    """Carry a stop predicate through nested/peer restore admission on this thread."""
    token = _admission_cancellation.set(cancelled)
    try:
        yield
    finally:
        _admission_cancellation.reset(token)


def admission_cancellation():
    return _admission_cancellation.get()


class CreateGate:
    """FIFO counting semaphore guarded by the arm's existing ledger condition."""

    def __init__(self, condition, limit):
        if limit < 1:
            raise ValueError('creation concurrency must be positive')
        self.condition = condition
        self.free = limit
        self.waiters = {}

    def wake_next(self):
        if self.free and self.waiters:
            next(iter(self.waiters.values())).set()


class CreateSlot:
    """One attempt across placement retries. Never sleep with a permit or claim."""

    def __init__(self, gate, session_id, emit, cancelled=None):
        self.gate = gate
        self.session_id = session_id
        self.emit = emit
        self.cancelled = cancelled
        self.started = self.acquired = self.held_since = None
        self.wait_seconds = 0.

    def available(self):
        return self.gate.free > 0 and next(iter(self.gate.waiters), self) is self

    def defer_observation(self):
        """Unlocked hint only: a busy gate will need a fresh sample at handoff."""
        return not self.gate.free or bool(self.gate.waiters)

    def withdraw(self):
        if self.gate.waiters.pop(self, None) is not None:
            self.gate.wake_next()

    def try_acquire(self):
        if not self.available():
            return False
        self.gate.free -= 1
        self.withdraw()
        self.acquired = time.time()
        self.held_since = time.monotonic()
        return True

    def wait_for_turn(self, event, deadline, cancelled, observe):
        """Park until FIFO handoff; poll cancellation and refresh RAM outside the lock."""
        condition = self.gate.condition
        event.clear()
        self.gate.waiters[self] = event
        if self.available():
            event.set()
        state = condition._release_save()
        try:
            self.report_ready()
            with span('admission.condition_wait', reasons=['create_slot'], wait_class='create'):
                started = time.monotonic()
                try:
                    while True:
                        if cancelled is not None and cancelled():
                            raise AdmissionCancelled(f'creation cancelled for {self.session_id}')
                        remaining = None if deadline is None else deadline - time.monotonic()
                        if remaining is not None and remaining <= 0:
                            return None
                        if event.is_set():
                            break
                        if cancelled is not None:
                            remaining = .1 if remaining is None else min(.1, remaining)
                        event.wait(remaining)
                finally:
                    self.wait_seconds += time.monotonic() - started
            return observe()
        finally:
            condition._acquire_restore(state)

    def report_ready(self):
        if self.started is None:
            self.started = self.acquired or time.time()
            self.emit({'event': 'session_create_ready', 'session_id': self.session_id})
            self.emit({'event': 'sandbox_create_gate_wait_started', 'session_id': self.session_id})

    def report_acquired(self):
        self.report_ready()
        self.emit({'event': 'sandbox_create_gate_acquired', 'session_id': self.session_id,
                   'wait_seconds': self.wait_seconds})

    def undo_grant(self):
        if self.held_since is not None:
            self.held_since = None
            self.gate.free += 1
            self.gate.wake_next()

    def release(self):
        with self.gate.condition:
            self.withdraw()
            if self.held_since is None:
                return
            held = time.monotonic() - self.held_since
            self.undo_grant()
        self.emit({'event': 'sandbox_create_gate_released', 'session_id': self.session_id,
                   'held_seconds': held})


@dataclass
class Claim:
    scope: str
    amount: int
    local_amount: int
    sample: Callable[[], tuple[int, int]] | None
    baseline: tuple[int, int]

    def remaining(self):
        if self.sample is None:
            return self.amount, self.local_amount
        return self.remaining_from(self.sample())

    def remaining_from(self, measured):
        total, local = measured
        return (max(0, self.amount - max(0, total - self.baseline[0])),
                max(0, self.local_amount - max(0, local - self.baseline[1])))


class DemandLedger:
    def __init__(self, *, sample: Callable[[], tuple[int, int]], capacity: int,
                 free_floor: int = 0, margin: int = 0, cgroup: Path | None = None,
                 exit_ratio: float = .8):
        if capacity <= 0:
            raise ValueError('physical demand capacity must be positive')
        lock = AdmissionLock()
        self.condition = Condition(lock)
        self.progress_lock = ProgressLock(lock)
        self.sample = sample
        self.capacity = capacity
        self.free_floor = free_floor
        self.margin = margin
        self.cgroup = cgroup
        self.exit_ratio = exit_ratio
        self.congested = False
        self.last_severe_at = None
        self.sample_severe = False
        self.previous = None
        self.check = lambda: None
        self.claims: dict[tuple[str, str], Claim] = {}
        # Planning hints only. Never subtract these bytes from a VM charge or
        # pending demand. Global and WARM pressure span both compute domains.
        self.reclaiming: dict[tuple[str, str], dict[str, int]] = {}
        # Admission checks call the conservative bound for every Tool request.
        # Re-summing every live claim while holding the shared policy condition
        # turns that O(n) read into a lock convoy at high concurrency.  All
        # amount mutations already pass through add/extend/release below, so
        # keep the same bound incrementally in O(1).
        self._pending_amount = 0
        self._pending_local_by_scope: dict[str, int] = {}
        self.pending_upper_bound_fast_path_count = 0
        self.pending_exact_count = 0
        # Exact claim reads can touch hundreds of VM cgroup files.  The policy
        # condition protects admission decisions, but holding it across those
        # reads prevents completed tools from releasing their claims and turns
        # a conservative near-capacity check into a global lock convoy.  One
        # caller samples while concurrent exact checks share that result; the
        # policy condition is reacquired before the result is reconciled with
        # claims added or removed during the read.
        self._exact_sample_future: Future | None = None
        # Share only an in-flight kernel observation (never a time-based cached
        # value), then reconcile each caller against current claims after it
        # reacquires the admission condition. Keys separate LOCAL NUMA samples
        # while allowing the combined-cgroup observation to be shared.
        self._sample_futures: dict[object, Future] = {}
        self._sample_guard = Lock()
        self.shared_sample_leader_count = 0
        self.shared_sample_follower_count = 0
        self._last_pending_observation = None
        # A scan can contain hundreds of claims. Reuse its bounded I/O lane
        # instead of starting/joining sixteen threads on every observation.
        # Only an in-flight observation is shared; counter values are not cached.
        self._pending_readers = ThreadPoolExecutor(
            max_workers=16, thread_name_prefix="admission-sample")
        # Kernel reads release/reacquire the GIL several times per VM. Hundreds
        # of such reads in sixteen threads can starve HTTP intake even when the
        # host has idle cores. One lazy child owns only the read-only I/O batch.
        self._charge_reader = None

    def close(self, *, wait=True):
        self._pending_readers.shutdown(wait=wait, cancel_futures=not wait)
        if self._charge_reader is not None:
            self._charge_reader.shutdown(wait=wait, cancel_futures=not wait)

    @operation('admission.shared_sample')
    def sample_concurrently(self, key: object, sample: Callable[[], object]):
        """Share one in-flight kernel observation without caching its result."""
        with self._sample_guard:
            future = self._sample_futures.get(key)
            leader = future is None
            if leader:
                future = Future()
                self._sample_futures[key] = future
                self.shared_sample_leader_count += 1
            else:
                self.shared_sample_follower_count += 1
        try:
            if leader:
                try:
                    with span('admission.shared_sample_work'):
                        future.set_result(sample())
                except BaseException as exc:
                    future.set_exception(exc)
            with span('admission.shared_sample_future', leader=leader):
                return future.result()
        finally:
            if leader:
                with self._sample_guard:
                    if self._sample_futures.get(key) is future:
                        del self._sample_futures[key]

    def sample_without_condition(self, key: object, sample: Callable[[], object]):
        """Release recursive admission ownership around a shared observation."""
        lock_state = self.condition._release_save()
        try:
            return self.sample_concurrently(key, sample)
        finally:
            self.condition._acquire_restore(lock_state)

    def pending_upper_bound(self, scope=None):
        """Return the safe nominal bound without sampling every live claim."""
        if scope is None:
            return self._pending_amount
        return self._pending_local_by_scope.get(scope, 0)

    def _adjust_pending_upper_bound(
        self, scope: str, amount_delta: int, local_delta: int,
    ) -> None:
        self._pending_amount += amount_delta
        scoped = self._pending_local_by_scope.get(scope, 0) + local_delta
        if self._pending_amount < 0 or scoped < 0:
            raise RuntimeError("demand upper-bound accounting underflow")
        if scoped:
            self._pending_local_by_scope[scope] = scoped
        else:
            self._pending_local_by_scope.pop(scope, None)

    def pending(self, scope=None):
        # Callers hold the shared condition throughout sample/check/commit.
        self.pending_exact_count += 1
        return sum(c.remaining()[0 if scope is None else 1]
                   for c in self.claims.values() if scope is None or c.scope == scope)

    def _start_pending_observation_locked(self):
        self.pending_exact_count += 1
        future = self._exact_sample_future
        leader = future is None
        snapshot = None
        if leader:
            future = Future()
            self._exact_sample_future = future
            snapshot = {
                key: (claim, replace(claim)) for key, claim in self.claims.items()
            }
        return future, leader, snapshot

    def _read_pending_observation(self, future, leader, snapshot):
        if leader:
            try:
                observed_start = time.monotonic()
                with span('admission.exact_sample_work', claims=len(snapshot)):
                    plans, plan_keys, charge_results = [], [], {}
                    for key, (_claim, frozen) in snapshot.items():
                        if isinstance(frozen.sample, MemoryChargeSample):
                            try:
                                plans.append(frozen.sample.resolve())
                                plan_keys.append(key)
                            except Exception as exc:
                                charge_results[key] = exc
                    if plans:
                        if self._charge_reader is None:
                            self._charge_reader = ProcessPoolExecutor(
                                max_workers=1, mp_context=multiprocessing.get_context('spawn'))
                        charge_results.update(zip(plan_keys,
                            self._charge_reader.submit(read_charge_plans, plans).result()))
                    def measure(item):
                        key, (claim, frozen) = item
                        try:
                            if key in charge_results:
                                measured_charge = charge_results[key]
                                value = (measured_charge if isinstance(measured_charge, BaseException)
                                         else frozen.remaining_from(measured_charge))
                            else:
                                value = frozen.remaining()
                        except BaseException as exc:
                            value = exc
                        return key, (claim, frozen, value)

                    # Each callback reads independent cgroup files. A single
                    # serial leader took seconds at c1280 while all followers
                    # waited on its Future; cap parallel I/O to avoid replacing
                    # that serialization with an unbounded thread burst.
                    # Submit bounded chunks, not a Future (and its locks and
                    # wakeups) for every claim. Every frozen claim still gets
                    # one fresh read and the same per-claim exception handling.
                    items = [(key, entry) for key, entry in snapshot.items()
                             if key not in charge_results and entry[1].sample is not None]
                    measured = dict(measure(item) for item in snapshot.items()
                                    if item[0] in charge_results or item[1][1].sample is None)
                    chunks = [items[i::16] for i in range(min(16, len(items)))]
                    def measure_chunk(chunk):
                        return [measure(item) for item in chunk]
                    measured.update((key, value)
                                    for chunk in self._pending_readers.map(measure_chunk, chunks)
                                    for key, value in chunk)
                self._last_pending_observation = (
                    observed_start, time.monotonic(), measured,
                )
                future.set_result(measured)
            except BaseException as exc:
                future.set_exception(exc)
        with span('admission.exact_sample_future', leader=leader):
            return future.result()

    def pending_evidence(self, scope: str) -> dict:
        """Reuse admission's observed claims; reporting never probes each VM.

        New/replaced claims and changed baselines invalidate this observation.
        Their nominal reservation remains a separately labelled upper bound.
        """
        with self.condition:
            observation = self._last_pending_observation
            claims = {key: claim for key, claim in self.claims.items() if claim.scope == scope}
            nominal = self.pending_upper_bound(scope)
            observed = 0
            pending = 0
            for key, claim in claims.items():
                if claim.sample is None:
                    pending += claim.local_amount
                    observed += 1
                elif observation is not None:
                    sample = observation[2].get(key)
                    if (sample is None or sample[0] is not claim
                            or sample[1].baseline != claim.baseline
                            or sample[1].sample is not claim.sample
                            or isinstance(sample[2], BaseException)):
                        continue
                    pending += max(0, claim.local_amount - (sample[1].local_amount - sample[2][1]))
                    observed += 1
            covered = observed == len(claims)
            if not any(c.sample is not None for c in claims.values()):
                observation = None
            return {
                'outstanding_bytes': pending if covered else None,
                'outstanding_bytes_kind': ('cached_admission_observation'
                    if any(c.sample is not None for c in claims.values()) else
                    'unconsumed_reservations' if claims else 'no_active_claims'),
                'outstanding_nominal_upper_bound_bytes': nominal,
                'outstanding_observed_claims': observed,
                'outstanding_total_claims': len(claims),
                'outstanding_observation_start_monotonic_s': observation[0] if observation else None,
                'outstanding_observation_end_monotonic_s': observation[1] if observation else None,
                'outstanding_observation_age_seconds': max(0., time.monotonic()-observation[0]) if observation else None,
            }

    @operation('admission.exact_pending_observation')
    def pending_observation(self, *, progress: bool = False):
        """Measure one identity-frozen claim snapshot outside admission."""
        entrance = self.progress_lock if progress else self.condition
        with entrance:
            future, leader, snapshot = self._start_pending_observation_locked()
        try:
            return self._read_pending_observation(future, leader, snapshot)
        finally:
            if leader:
                with entrance:
                    if self._exact_sample_future is future:
                        self._exact_sample_future = None

    def pending_from_observation_locked(
        self, scope: str, measured: dict,
    ) -> tuple[int, int]:
        """Reconcile a frozen observation with the current claim identities."""
        global_pending = 0
        scoped_pending = 0
        for key, claim in self.claims.items():
            sampled = measured.get(key)
            if (sampled is None or sampled[0] is not claim
                    or sampled[1].baseline != claim.baseline
                    or sampled[1].sample is not claim.sample):
                remaining = (claim.amount, claim.local_amount)
            else:
                frozen, value = sampled[1:]
                if isinstance(value, BaseException):
                    raise value
                remaining = (
                    max(0, claim.amount - (frozen.amount - value[0])),
                    max(0, claim.local_amount - (frozen.local_amount - value[1])),
                )
            global_pending += remaining[0]
            if claim.scope == scope:
                scoped_pending += remaining[1]
        return global_pending, scoped_pending

    @operation('admission.exact_pending')
    def pending_breakdown_without_condition(self, scope: str) -> tuple[int, int]:
        """Return global and scoped pending demand without pinning admission.

        The caller must hold ``self.condition``.  Claims created while the
        filesystem reads are in flight are charged at their full nominal
        amount; removed or replaced claims are ignored.  This preserves the
        same safe reservation semantics while allowing tool completion and
        unrelated fast-path admissions to publish progress.
        """
        # Claims can be extended, released or rebound while sampling is outside
        # admission. Keep the sampled nominal amount/baseline immutable so its
        # observed growth can be reconciled with the current reservation.
        future, leader, snapshot = self._start_pending_observation_locked()
        # Match Condition.wait's recursive-lock handling. A nested pressure
        # check must release every acquisition, not leave the ledger locked
        # throughout filesystem I/O or a wait for another sampling thread.
        lock_state = self.condition._release_save()
        try:
            measured = self._read_pending_observation(future, leader, snapshot)
        finally:
            self.condition._acquire_restore(lock_state)
            if leader and self._exact_sample_future is future:
                self._exact_sample_future = None

        return self.pending_from_observation_locked(scope, measured)

    def reasons(self, additional: int, margin: int = 0, *,
                pending: int | None = None,
                sampled: tuple[int, int] | None = None):
        self.check()
        used, available = sampled if sampled is not None else self.sample()
        reasons = []
        committed = used + (self.pending() if pending is None else pending) + self.margin + margin
        if committed + additional > self.capacity:
            reasons.append('global_memory_budget')
        severe = self._severe(used)
        if severe:
            self.congested = True
            self.last_severe_at = time.monotonic()
        elif self.congested and (committed <= self.capacity*self.exit_ratio
                or (self.last_severe_at is not None and time.monotonic()-self.last_severe_at >= 1.0)):
            # A VM can retain its backing after reclaim stalls cease. Do not
            # require backing release forever: after a quiet second, allow
            # requests that still pass the independent demand/capacity check.
            self.congested = False
        if self.congested:
            reasons.append('sustained_memory_congestion')
        if available < self.free_floor:
            reasons.append('host_free_floor')
        return tuple(reasons)

    def _severe(self, used):
        if self.cgroup is None:
            return False
        # Admission callers share this ledger and its condition. The pressure
        # policy already reuses the last decision within its 100 ms interval;
        # avoid reading and parsing kernel counters only to discard them.
        if self.previous is not None and time.monotonic()-self.previous[0] < .1:
            return self.sample_severe
        stats = dict(line.split() for line in (self.cgroup/'memory.stat').read_text().splitlines())
        psi = None
        path = self.cgroup/'memory.pressure'
        if path.exists():
            some = next(line for line in path.read_text().splitlines() if line.startswith('some '))
            psi = int(dict(field.split('=') for field in some.split()[1:])['total'])
        now = time.monotonic()
        sample = (now, int(stats.get('pgscan', 0)), int(stats.get('pgsteal', 0)), psi)
        previous = self.previous
        if previous is None:
            self.previous = sample
            return False
        dt = now-previous[0]
        # Do not let rapid concurrent admission requests erase the interval.
        if dt < .1:
            return self.sample_severe
        self.previous = sample
        scanned, stolen = sample[1]-previous[1], sample[2]-previous[2]
        stalled = psi is not None and previous[3] is not None and (psi-previous[3])/1e6/dt >= .1
        inefficient = (scanned > 0 and scanned*os.sysconf('SC_PAGE_SIZE')/dt >= 64*1024**2
                       and stolen/scanned < .1)
        self.sample_severe = used >= .9*self.capacity and (stalled or inefficient)
        return self.sample_severe

    def add(self, key, *, scope, amount, local_amount, sample=None):
        if key in self.claims:
            raise RuntimeError(f'duplicate demand claim: {key}')
        self.claims[key] = Claim(scope, amount, local_amount, sample,
                                 sample() if sample else (0, 0))
        self._adjust_pending_upper_bound(scope, amount, local_amount)

    def extend(self, key, *, amount, local_amount):
        """Add one execution reservation to an existing aggregate claim."""
        claim = self.claims.get(key)
        if claim is None:
            raise RuntimeError(f'missing demand claim: {key}')
        claim.amount += amount
        claim.local_amount += local_amount
        self._adjust_pending_upper_bound(claim.scope, amount, local_amount)

    def release_amount(self, key, *, amount, local_amount):
        """Release one execution without dropping sibling reservations."""
        claim = self.claims.get(key)
        if claim is None:
            raise RuntimeError(f'missing demand claim: {key}')
        if amount < 0 or local_amount < 0:
            raise ValueError('released demand must not be negative')
        if amount > claim.amount or local_amount > claim.local_amount:
            raise RuntimeError(f'demand release exceeds claim: {key}')
        self._adjust_pending_upper_bound(claim.scope, -amount, -local_amount)
        claim.amount -= amount
        claim.local_amount -= local_amount
        if claim.amount == 0 and claim.local_amount == 0:
            self.claims.pop(key, None)
        self.condition.notify_all()

    def release(self, key):
        claim = self.claims.pop(key, None)
        if claim is not None:
            self._adjust_pending_upper_bound(
                claim.scope, -claim.amount, -claim.local_amount,
            )
        self.condition.notify_all()

    def rebase(self, key):
        # A restored VM's resident base is a lifecycle allocation, not execution
        # growth. Start the tool growth observation after restoration completes.
        claim = self.claims.get(key)
        if claim and claim.sample:
            claim.baseline = claim.sample()
