"""Measured snapshot budgets and bounded, least-slack preparation scheduling."""
from __future__ import annotations

import math
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Condition, Lock, Thread
from typing import Callable

from .spec import SnapshotTimingSpec
from .admission import AdmissionCancelled


class SnapshotCostModel:
    def __init__(self, spec: SnapshotTimingSpec):
        self.spec = spec
        self._samples: dict[tuple, deque] = {}
        # Admission scans many sessions between consecutive observations.
        # Publish one immutable sorted window per sample, outside the read path.
        self._ordered: dict[tuple, tuple[float, ...]] = {}
        self._prices: dict[tuple, float] = {}
        # The I/O path is shared across templates. Per-template quantiles
        # remain appropriate for ETA, but are too sparse to pace extra saves.
        self._recent = {op: deque(maxlen=spec.sample_window)
                        for op in ('checkpoint', 'restore', 'queue')}
        self._slow: set[str] = set()
        self._lock = Lock()

    @staticmethod
    def _sample_key(key: tuple, operation: str) -> tuple:
        # Each coordinator owns one NUMA domain. Restore admission competes
        # there across templates, codecs and tiers. Keep service costs separate.
        if operation == 'queue':
            role, _, capacity, _, _ = key
            return role, capacity, operation
        return (*key, operation)

    def observe(self, key: tuple, operation: str, seconds: float, *, total_seconds=None) -> None:
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError('snapshot timing sample must be finite and nonnegative')
        if total_seconds is not None and (not math.isfinite(total_seconds) or total_seconds < 0):
            raise ValueError('snapshot total time must be finite and nonnegative')
        bucket = self._sample_key(key, operation)
        with self._lock:
            values = self._samples.get(bucket)
            if values is None:
                values = self._samples[bucket] = deque(maxlen=self.spec.sample_window)
            # ETA includes controller work. Pace extra saves with the same
            # per-operation service time that is published in the event log.
            values.append(max(seconds, total_seconds) if total_seconds is not None else seconds)
            self._ordered[bucket] = tuple(sorted(values))
            if operation in ('queue', 'checkpoint', 'restore', 'ready'):
                self._prices[bucket] = self._quantile(self._ordered[bucket])
            if operation in self._recent:
                window = self._recent[operation]
                window.append(seconds)
                # Same nearest-rank p50 as full1280_audit. Keep a 50 ms
                # buffer on service and also watch restore admission waits.
                limit = 1.0 if operation == 'queue' else .95
                if sum(v < limit for v in window) * 2 < len(window):
                    self._slow.add(operation)
                else:
                    self._slow.discard(operation)

    def parallel_reclaim_ok(self) -> bool:
        with self._lock:
            return not self._slow

    def reclaim_costs(self, key: tuple) -> tuple[float, float, float]:
        """Read the same service and queue quantiles without building a forecast report."""
        with self._lock:
            get = self._prices.get
            return (get((*key, 'checkpoint'), self.spec.initial_checkpoint_seconds),
                    get((*key, 'restore'), self.spec.initial_restore_seconds) + get((*key, 'ready'), 0.),
                    get(self._sample_key(key, 'queue'), self.spec.initial_queue_seconds))

    def _window(self, key: tuple, operation: str) -> tuple[float, ...]:
        bucket = self._sample_key(key, operation)
        with self._lock:
            return self._ordered.get(bucket, ())

    def _quantile(self, values: tuple[float, ...]) -> float:
        return values[math.ceil(len(values) * self.spec.quantile) - 1]

    def runtime_eta(self, key: tuple, *, contended: bool,
                    speculative: bool = False) -> tuple[float | None, int]:
        """Predict time through relay readiness for the same admission class."""
        operation = 'runtime_prewarm_total' if speculative else 'runtime_total'
        values = self._window(key, operation)
        if not values:
            return None, 0
        # A waiting restore is current evidence of contention. Avoid adding
        # separate high quantiles from unrelated queue, VM and relay samples.
        quantile = .75 if contended else .5
        return values[math.ceil(len(values) * quantile) - 1], len(values)

    def queue_estimate(self, key: tuple) -> tuple[float, int, float]:
        """Return lead estimate, sample count and observed median in one read."""
        values = self._window(key, 'queue')
        n = len(values)
        if not n:
            # The bootstrap lead is not evidence of current queue pressure.
            return self.spec.initial_queue_seconds, 0, 0.
        return self._quantile(values), n, (values[(n-1)//2] + values[n//2]) / 2

    def estimate(self, key: tuple, operation: str) -> tuple[float, int]:
        if operation == 'queue':
            return self.queue_estimate(key)[:2]
        values = self._window(key, operation)
        if values:
            return self._quantile(values), len(values)
        return {
            'checkpoint': self.spec.initial_checkpoint_seconds,
            'restore': self.spec.initial_restore_seconds,
            'ready': 0.,
        }[operation], 0


@dataclass
class _Preparation:
    probe: Callable[[], dict | None]
    # None means fully prepared. An early return reports only the MiB
    # newly restored by this attempt (zero if the final claim was rejected).
    operation: Callable[..., int | None]
    submitted: float
    idle_check: Callable[[dict, dict], bool] | None = None
    runtime_mib: int = 0
    reserved_mib: int = 0
    active: bool = False
    cancelled: bool = False


class PreparationQueue:
    """One per arm. Timers recheck ETA while forecasts remain valid.

    Reservations bound speculative residency, not just in-flight I/O. They
    survive preparation completion/forecast expiry until real demand or cleanup.
    Actual memory admission remains authoritative inside the existing worker.
    """

    def __init__(self, spec: SnapshotTimingSpec, *, emit: Callable[[dict], None]):
        self.spec, self.emit = spec, emit
        self._condition = Condition()
        self._items: dict[tuple, _Preparation] = {}
        self._active = 0
        self._reserved_mib = 0
        # Forecasts can fall back to on-demand restore. Failures of the shared
        # dispatcher or an already confirmed Tool restore must surface to check().
        self._operation_failures = 0
        self._failures: list[BaseException] = []
        self._closed = False
        self._pool = ThreadPoolExecutor(max_workers=spec.max_concurrent_prewarms,
                                        thread_name_prefix='snapshot-prewarm')
        self._thread = Thread(target=self._run, name='snapshot-prewarm-clock', daemon=True)
        self._thread.start()

    def submit(self, key: tuple, probe: Callable[[], dict | None], operation: Callable[..., int | None],
               *, idle_check: Callable[[dict, dict], bool] | None = None, runtime_mib: int = 0):
        with self._condition:
            if self._closed:
                return
            item = self._items.get(key)
            if item is None:
                self._items[key] = _Preparation(probe, operation, time.monotonic(), idle_check, runtime_mib)
            elif not item.cancelled:
                item.probe, item.operation, item.idle_check = probe, operation, idle_check
                item.runtime_mib = runtime_mib
            self._condition.notify_all()

    def cancel(self, key: tuple):
        with self._condition:
            item = self._items.get(key)
            if item is not None:
                item.cancelled = True
                if not item.active:
                    self._reserved_mib -= item.reserved_mib
                    del self._items[key]
            self._condition.notify_all()

    def try_response(self, key: tuple, mib: int, operation: Callable):
        """Use a free preparation slot for a Tool named in an actual response.

        Never queue behind ETA work. A busy gate, an unfinished claim for this
        request or a full budget leaves restoration to normal Tool admission.
        """
        with self._condition:
            if (self._closed or key in self._items or mib <= 0
                    or self._active >= self.spec.max_concurrent_prewarms
                    or self._reserved_mib + mib > self.spec.prewarm_memory_budget_mib):
                return None
            item = _Preparation(lambda: None, operation, time.monotonic(),
                                reserved_mib=mib, active=True)
            self._items[key] = item
            self._active += 1
            self._reserved_mib += mib

            def withdraw():
                with self._condition:
                    self._active -= 1
                    self._reserved_mib -= mib
                    del self._items[key]
                    self._condition.notify_all()

            try:
                job = self._pool.submit(self._execute, key, item, mib, response=True)
            except BaseException:
                withdraw()
                raise
            # An executor shutdown can cancel work before _execute runs.
            job.add_done_callback(lambda f: withdraw() if f.cancelled() else None)
            return job

    def cancel_session(self, session_id: str, *, wait=False):
        with self._condition:
            keys = [key for key in self._items if key[0] == session_id]
        for key in keys:
            self.cancel(key)
        if wait:
            with self._condition:
                if not self._condition.wait_for(
                        lambda: not any(key[0] == session_id and item.active
                                        for key, item in self._items.items()), timeout=30):
                    raise RuntimeError('snapshot preparation did not drain within 30 seconds')

    def _dispatch(self):
        # Never hold the queue lock while probing coordinator/lifecycle state.
        with self._condition:
            pending = [(key, item) for key, item in self._items.items()
                       if not item.active and not item.cancelled]
        ranked = []
        due_runtime_mib = 0
        for key, item in pending:
            plan = item.probe()
            if plan is not None and not plan['complete'] and not plan['blocked'] and plan['slack_seconds'] <= 0:
                runtime = (item.runtime_mib if item.runtime_mib and len(plan['estimates']) == 2
                           and plan['reservation_mib'] > item.runtime_mib else 0)
                due_runtime_mib += runtime
                # Queue uncertainty can advance eligibility, but a historically
                # slow queue must not leapfrog a nearer response deadline.
                priority = plan['slack_seconds']
                if item.runtime_mib:
                    priority += max(0., plan['queue_seconds'] - plan['queue_median_sum_seconds'])
                ranked.append((priority, item.submitted, key, item, plan, runtime))
        checks = {}
        for priority, _, key, item, plan, runtime in sorted(ranked, key=lambda row: row[:3]):
            due_runtime_mib -= runtime
            # The plan includes only missing VMs. A previously restored
            # Runtime remains charged separately while Tool is deferred.
            additional = plan['reservation_mib']
            if item.idle_check is not None:
                # Skip unnecessary probes. Only the locked checks below
                # authorize a reservation.
                if self._active >= self.spec.max_concurrent_prewarms:
                    break
                if (self._reserved_mib + additional > self.spec.prewarm_memory_budget_mib
                        or not item.idle_check(plan, checks)):
                    continue
            with self._condition:
                if self._closed:
                    return
                if self._items.get(key) is not item or item.cancelled or item.active:
                    continue
                if self._active >= self.spec.max_concurrent_prewarms:
                    break
                available = self.spec.prewarm_memory_budget_mib - self._reserved_mib
                runtime_only = bool(runtime and (plan.get('early_runtime_only')
                                                 or additional + due_runtime_mib > available))
                if runtime_only:
                    additional = runtime
                if additional > available:
                    continue
                self._active += 1
                self._reserved_mib += additional
                item.reserved_mib += additional
                item.active = True
            self.emit({'event': 'snapshot_preparation_dispatch', 'session_id': key[0],
                       'request_id': key[1], 'pending_seconds': time.monotonic() - item.submitted,
                       **plan, 'runtime_only': runtime_only, 'priority_seconds': priority,
                       'reservation_mib': additional})
            self._pool.submit(self._execute, key, item, additional, runtime_only)

    def _execute(self, key, item, additional, runtime_only=False, *, response=False):
        retained = None
        try:
            retained = item.operation(runtime_only=True) if runtime_only else item.operation()
        except AdmissionCancelled:
            with self._condition:
                item.cancelled = True
            self.emit({'event': 'snapshot_preparation_cancelled',
                       'session_id': key[0], 'request_id': key[1],
                       'reason': 'session_or_arm_stopping'})
        except BaseException as exc:
            with self._condition:
                item.cancelled = True
                if response:
                    # The model already produced a Tool call. Do not silently
                    # downgrade a failed demand restore to a missed prediction.
                    self._failures.append(exc)
                else:
                    self._operation_failures += 1
            self._report_failure(
                exc, phase='response' if response else 'operation', key=key,
                fatal_to_arm=response, fallback=None if response else 'on_demand_restore',
            )
        finally:
            with self._condition:
                self._active -= 1
                item.active = False
                if item.cancelled or response:
                    self._reserved_mib -= item.reserved_mib
                    self._items.pop(key, None)
                elif retained is not None:
                    refund = additional - retained
                    item.reserved_mib -= refund
                    self._reserved_mib -= refund
                self._condition.notify_all()

    def _run(self):
        try:
            while True:
                with self._condition:
                    if self._closed:
                        return
                self._dispatch()
                with self._condition:
                    if not self._closed:
                        # Frequent GPU updates refresh state without causing an
                        # O(number of waits) sweep for every token observation.
                        self._condition.wait_for(lambda: self._closed,
                                                 timeout=self.spec.poll_interval_seconds)
        except BaseException as exc:
            with self._condition:
                self._failures.append(exc)
            self._report_failure(exc, phase='dispatch')

    def _report_failure(self, exc, *, phase, key=None, fatal_to_arm=True,
                        fallback=None):
        # Keep the original cause even if the diagnostic sink has failed.
        try:
            self.emit({'event': 'snapshot_preparation_failed', 'phase': phase,
                       'session_id': key[0] if key else None,
                       'request_id': key[1] if key else None,
                       'fatal_to_arm': fatal_to_arm,
                       **({'fallback': fallback} if fallback else {}),
                       'error_type': type(exc).__name__, 'error': str(exc),
                       'traceback': ''.join(traceback.format_exception(exc))[-16384:]})
        except Exception:
            pass

    def check(self):
        with self._condition:
            failure = self._failures[0] if self._failures else None
        if failure is not None:
            raise RuntimeError('snapshot preparation failed') from failure

    def drain_at_cutoff(self, timeout=8.0):
        """Seal the queue and give active probes a bounded interval before VM teardown."""
        started = time.monotonic()
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            active = self._active
            self._condition.wait_for(lambda: self._active == 0, timeout=timeout)
            remaining = self._active
        self.emit(dict(event='snapshot_preparation_drain', active=active,
                       remaining=remaining, elapsed_seconds=time.monotonic() - started))

    def close(self, *, wait=True):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self._thread.join()
        self._pool.shutdown(wait=wait, cancel_futures=not wait)

    def metrics(self):
        with self._condition:
            return {'pending': len(self._items), 'active': self._active,
                    'reserved_mib': self._reserved_mib,
                    'operation_failures': self._operation_failures,
                    'fatal_failures': len(self._failures),
                    'failures': self._operation_failures + len(self._failures)}
