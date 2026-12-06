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
        self._lock = Lock()

    def observe(self, key: tuple, operation: str, seconds: float) -> None:
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError('snapshot timing sample must be finite and nonnegative')
        with self._lock:
            self._samples.setdefault((*key, operation), deque(maxlen=self.spec.sample_window)).append(seconds)

    def estimate(self, key: tuple, operation: str) -> tuple[float, int]:
        with self._lock:
            values = sorted(self._samples.get((*key, operation), ()))
        if values:
            return values[max(0, math.ceil(len(values) * self.spec.quantile) - 1)], len(values)
        return {
            'checkpoint': self.spec.initial_checkpoint_seconds,
            'restore': self.spec.initial_restore_seconds,
            'ready': 0.,
            'queue': self.spec.initial_queue_seconds,
        }[operation], 0


@dataclass
class _Preparation:
    probe: Callable[[], dict | None]
    operation: Callable[[], None]
    submitted: float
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
        # A preparation operation belongs to one session/request.  Its failure
        # must not poison the arm-wide clock: ordinary response delivery or the
        # next Tool admission can retry the restore on demand, and an
        # unrecoverable VM is already isolated by the session worker.  Only a
        # failure of the shared dispatch loop is fatal to the arm.
        self._operation_failures = 0
        self._failures: list[BaseException] = []
        self._closed = False
        self._pool = ThreadPoolExecutor(max_workers=spec.max_concurrent_prewarms,
                                        thread_name_prefix='snapshot-prewarm')
        self._thread = Thread(target=self._run, name='snapshot-prewarm-clock', daemon=True)
        self._thread.start()

    def submit(self, key: tuple, probe: Callable[[], dict | None], operation: Callable[[], None]):
        with self._condition:
            if self._closed:
                return
            item = self._items.get(key)
            if item is None:
                self._items[key] = _Preparation(probe, operation, time.monotonic())
            elif not item.cancelled:
                item.probe, item.operation = probe, operation
            self._condition.notify_all()

    def cancel(self, key: tuple):
        with self._condition:
            item = self._items.get(key)
            if item is not None:
                item.cancelled = True
                if not item.active:
                    del self._items[key]
            self._condition.notify_all()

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
        for key, item in pending:
            plan = item.probe()
            if plan is not None and not plan['complete'] and not plan['blocked'] and plan['slack_seconds'] <= 0:
                ranked.append((plan['slack_seconds'], item.submitted, key, item, plan))
        for _, _, key, item, plan in sorted(ranked, key=lambda row: row[:3]):
            with self._condition:
                if self._closed:
                    return
                if self._items.get(key) is not item or item.cancelled or item.active:
                    continue
                if sum(x.active for x in self._items.values()) >= self.spec.max_concurrent_prewarms:
                    break
                additional = max(0, plan['reservation_mib'] - item.reserved_mib)
                if sum(x.reserved_mib for x in self._items.values()) + additional > self.spec.prewarm_memory_budget_mib:
                    continue
                item.reserved_mib += additional
                item.active = True
            self.emit({'event': 'snapshot_preparation_dispatch', 'session_id': key[0],
                       'request_id': key[1], 'pending_seconds': time.monotonic() - item.submitted,
                       **plan})
            self._pool.submit(self._execute, key, item)

    def _execute(self, key, item):
        try:
            item.operation()
        except AdmissionCancelled:
            with self._condition:
                item.cancelled = True
            self.emit({'event': 'snapshot_preparation_cancelled',
                       'session_id': key[0], 'request_id': key[1],
                       'reason': 'session_or_arm_stopping'})
        except BaseException as exc:
            with self._condition:
                self._operation_failures += 1
                item.cancelled = True
            self._report_failure(
                exc, phase='operation', key=key,
                fatal_to_arm=False, fallback='on_demand_restore',
            )
        finally:
            with self._condition:
                item.active = False
                if item.cancelled:
                    self._items.pop(key, None)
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

    def close(self, *, wait=True):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self._thread.join()
        self._pool.shutdown(wait=wait, cancel_futures=not wait)

    def metrics(self):
        with self._condition:
            return {'pending': len(self._items), 'active': sum(x.active for x in self._items.values()),
                    'reserved_mib': sum(x.reserved_mib for x in self._items.values()),
                    'operation_failures': self._operation_failures,
                    'fatal_failures': len(self._failures),
                    'failures': self._operation_failures + len(self._failures)}
