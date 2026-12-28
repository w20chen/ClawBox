"""Per-callback monotonic spans, buffered until after critical sections exit."""
from array import array
from bisect import bisect_right
from contextlib import contextmanager
from collections import deque
from functools import wraps
from threading import Lock, local
import gc
import time

_state = local()
_gc_intervals = deque(maxlen=512)
_details_enabled = True
_WAITS = {'admission.condition_wait', 'admission.eviction_wait',
          'placement.cpu_capacity_wait', 'placement.arbitration_wait'}
_LOCK_WAITS = {'admission.lock.acquire', 'admission.condition.reacquire',
               'admission.lifecycle_reacquire'}
_LIGHT_SUMMARIES = _LOCK_WAITS | {
    'model_response.snapshot_outcome', 'model_response.lifecycle.wait',
    'reservation.wait', 'reservation_idle_check.wait', 'lifecycle_idle.wait',
    'reservation_idle.wait', 'sampler.stop', 'sampler.join',
    'sampler.final_sample', 'sampler.fault_counters', 'lifecycle.complete',
    'prediction.update', 'admission.release', 'cpu.release',
}
_LIGHT_STAGES = _WAITS | _LIGHT_SUMMARIES | {
    'callback', 'prepare.total', 'model_response.lifecycle.wait',
}


class AgentGapTiming:
    """Session-local host observations; consume each pending boundary at most once."""

    names = ('dispatch_to_agent_runnable', 'agent_runnable_to_first_model_request',
             'model_response_delivered_to_next_tool_admit', 'tool_completed_to_next_action',
             'last_model_response_to_final_response')

    def __init__(self, dispatched_ns):
        self._lock = Lock()
        self._starts = dict.fromkeys(self.names)
        self._starts['dispatch_to_agent_runnable'] = dispatched_ns
        self._total_ns = dict.fromkeys(self.names, 0)
        self._counts = dict.fromkeys(self.names, 0)

    def _finish(self, name, now):
        start = self._starts[name]
        if start is not None:
            self._total_ns[name] += now - start
            self._counts[name] += 1
            self._starts[name] = None

    def mark(self, event):
        with self._lock:
            now = time.monotonic_ns()
            if event == 'agent_runnable':
                self._finish('dispatch_to_agent_runnable', now)
                self._starts['agent_runnable_to_first_model_request'] = now
            elif event == 'model_response_delivered':
                self._starts['model_response_delivered_to_next_tool_admit'] = now
                self._starts['last_model_response_to_final_response'] = now
            elif event == 'tool_admitted':
                self._finish('model_response_delivered_to_next_tool_admit', now)
            elif event == 'tool_completed':
                self._starts['tool_completed_to_next_action'] = now
            elif event in ('tool_request', 'model_start'):
                self._finish('tool_completed_to_next_action', now)
                if event == 'model_start':
                    self._finish('agent_runnable_to_first_model_request', now)
            elif event == 'final_response_observed':
                self._finish('last_model_response_to_final_response', now)

    def summary(self):
        with self._lock:
            return {**{name + '_seconds': self._total_ns[name] / 1e9 for name in self.names},
                    **{name + '_count': self._counts[name] for name in self.names}}


@contextmanager
def timing_details(enabled):
    """One worker process owns this setting, including its callback threads."""
    global _details_enabled
    previous, _details_enabled = _details_enabled, enabled
    try:
        yield
    finally:
        _details_enabled = previous


@contextmanager
def worker_cyclic_gc(enabled):
    """Keep cyclic-heap scans outside the worker's latency-sensitive run."""
    previous = gc.isenabled()
    (gc.enable if enabled else gc.disable)()
    try:
        yield
    finally:
        try:
            if not enabled:
                gc.collect()
        finally:
            (gc.enable if previous else gc.disable)()


@contextmanager
def monitor_gc():
    """Record runtime pauses without tracing, logging, or locks inside GC."""
    if not _details_enabled:
        yield
        return
    started = {}

    def record(phase, info):
        if phase == 'start':
            started['at'] = time.monotonic_ns()
            started['cpu'] = time.thread_time_ns()
        elif 'at' in started:
            _gc_intervals.append({'generation': info['generation'],
                                  'start_ns': started.pop('at'),
                                  'end_ns': time.monotonic_ns(),
                                  'thread_cpu_ns': time.thread_time_ns() - started.pop('cpu'),
                                  'collected': info['collected'],
                                  'uncollectable': info['uncollectable']})

    gc.callbacks.append(record)
    try:
        yield
    finally:
        gc.callbacks.remove(record)


@contextmanager
def span(name, **attributes):
    records = getattr(_state, 'records', None)
    if records is None or (not records.detailed and name not in _LIGHT_STAGES):
        yield attributes
        return
    started = time.monotonic_ns()
    cpu = time.thread_time_ns()
    status = 'error'
    try:
        yield attributes
        status = 'ok'
    finally:
        records.append({'stage': name, 'start_ns': started,
                        'end_ns': time.monotonic_ns(),
                        'thread_cpu_ns': time.thread_time_ns() - cpu,
                        'status': status, **attributes})


class _Records(deque):
    def __init__(self, parent=None):
        super().__init__(maxlen=8192)
        self.dropped = 0
        self.detailed = _details_enabled
        self.parent = parent
        self.early_waits = []
        self.early_locks = {}
        self.early_totals = {}

    def append(self, item):
        if len(self) == self.maxlen:
            self.dropped += 1
            old = self[0]
            if self.parent is not None:
                # capture_spans forwards its remaining tail at scope exit.
                self.parent.append(old)
            else:
                name = old['stage']
                if name in _WAITS or name == 'prepare.total':
                    self.early_waits.append(old)
                if name in _LOCK_WAITS:
                    # A containing wait can close much later. Keep only two
                    # timestamps per lock until its overlap can be decided.
                    if name not in self.early_locks:
                        self.early_locks[name] = array('q')
                    self.early_locks[name].extend((old['start_ns'], old['end_ns']))
                if name in _LIGHT_SUMMARIES:
                    totals = self.early_totals.setdefault(name, [0, 0])
                    totals[0] += old['end_ns'] - old['start_ns']
                    totals[1] += old['thread_cpu_ns']
        super().append(item)

    def queue_records(self):
        if not self.dropped:
            return self
        records = self.early_waits + list(self)
        waits = _merged_intervals((s['start_ns'], s['end_ns']) for s in records if s['stage'] in _WAITS)
        ends = [b for a, b in waits]
        for name, timestamps in self.early_locks.items():
            it = iter(timestamps)
            for start, end in zip(it, it):
                i = bisect_right(ends, start)
                if i < len(waits) and waits[i][0] < end:
                    records.append(dict(stage=name, start_ns=start, end_ns=end))
        return records


def _merged_intervals(intervals):
    merged = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a,b])
    return merged


def _resource_wait_intervals(records, start, end):
    waits = _merged_intervals([(max(start,s['start_ns']), min(end,s['end_ns'])) for s in records
             if s['stage'] in _WAITS and s['end_ns']>start and s['start_ns']<end])
    locks = _merged_intervals([(s['start_ns'],s['end_ns']) for s in records if s['stage'] in _LOCK_WAITS])
    # Reacquiring an accounting lock is implementation overhead, even when
    # it occurs inside Condition.wait(). Nested lock spans count only once.
    result = []
    j = 0
    for a,b in waits:
        while j < len(locks) and locks[j][1] <= a:
            j += 1
        k = j
        while k < len(locks) and locks[k][0] < b:
            c,d = locks[k]
            if c > a:
                result.append((a, min(c,b)))
            a = max(a,d)
            if a >= b:
                break
            k += 1
        if a < b:
            result.append((a,b))
    return result


def _resource_wait_seconds(records, start, end):
    return sum(b-a for a,b in _resource_wait_intervals(records, start, end))/1e9


@contextmanager
def capture_spans():
    """Capture a lifecycle stage, also retaining it in an enclosing callback."""
    previous = getattr(_state, 'records', None)
    records = _state.records = _Records(previous)
    try:
        yield records
    finally:
        _state.records = previous
        if previous is not None:
            for record in records:
                previous.append(record)


@contextmanager
def trace_scope(event, emit, session_id, **identity):
    """Buffer one operation; callers must exit owned locks before this scope."""
    previous = getattr(_state, 'records', None)
    records = _state.records = _Records()
    status = 'error'
    started_unix_s = time.time()
    clock_anchor_ns = time.monotonic_ns()
    try:
        with span('callback') as root:
            yield
        status = 'ok'
    finally:
        _state.records = previous
        root_span = records[-1]
        accounting = records.queue_records()
        waits = _resource_wait_intervals(accounting, root_span['start_ns'], root_span['end_ns'])
        summary = {
            'started_unix_s': started_unix_s,
            'completed_unix_s': time.time(),
            'duration_seconds': (root_span['end_ns']-root_span['start_ns'])/1e9,
            'thread_cpu_seconds': root_span['thread_cpu_ns']/1e9,
            'resource_queue_wait_seconds': sum(b-a for a,b in waits)/1e9,
            # Only resource-wait intervals survive light tracing. Host-clock
            # positions allow analysis to remove overlaps without assigning
            # the entire admission callback to Queue.
            'resource_queue_intervals': [
                [started_unix_s + (a-clock_anchor_ns)/1e9,
                 started_unix_s + (b-clock_anchor_ns)/1e9] for a,b in waits
            ],
        }
        # Keep compact critical-path attribution in normal runs. These are
        # implementation costs, not resource Queue; nested stages must not be
        # added together when calculating the end-to-end residual.
        stage_seconds = {name: v[0]/1e9 for name, v in records.early_totals.items()}
        stage_cpu_seconds = {name: v[1]/1e9 for name, v in records.early_totals.items()}
        for record in records:
            name = record['stage']
            if name in _LIGHT_SUMMARIES:
                stage_seconds[name] = stage_seconds.get(name, 0.) + (record['end_ns'] - record['start_ns']) / 1e9
                stage_cpu_seconds[name] = stage_cpu_seconds.get(name, 0.) + record['thread_cpu_ns'] / 1e9
        summary['control_stage_seconds'] = stage_seconds
        summary['control_stage_cpu_seconds'] = stage_cpu_seconds
        if event == 'model_response_timing':
            summary['lifecycle_lock_wait_seconds'] = stage_seconds.get('model_response.lifecycle.wait', 0.)
        # Queueing behind another admission or an ongoing eviction is not
        # proof of a memory shortage. Retain that distinction without full spans.
        wait_groups = {}
        for record in accounting:
            if record['stage'] not in _WAITS:
                continue
            reason = '+'.join(sorted(record.get('reasons', ()))) or record['stage']
            wait_groups.setdefault(reason, []).append(record)
        locks = [s for s in accounting if s['stage'] in _LOCK_WAITS]
        summary['queue_wait_seconds_by_reason'] = {
            reason: _resource_wait_seconds([*waits, *locks], root_span['start_ns'], root_span['end_ns'])
            for reason, waits in wait_groups.items()
        }
        prepare = next((s for s in accounting if s['stage']=='prepare.total'), None)
        if prepare is not None:
            summary['preparation_seconds'] = (prepare['end_ns']-prepare['start_ns'])/1e9
            summary['preparation_resource_queue_wait_seconds'] = _resource_wait_seconds(
                accounting, prepare['start_ns'], prepare['end_ns'])
        if records.detailed:
            summary.update(spans=list(records), gc_intervals=[
                s for s in tuple(_gc_intervals)
                if s['end_ns'] >= root_span['start_ns'] and s['start_ns'] <= root_span['end_ns']])
        emit({'event': event, 'session_id': session_id, **identity,
              'status': status, 'timing_details': records.detailed,
              'dropped_spans': records.dropped, 'resource_queue_accounting_complete': True, **summary})


@contextmanager
def timed_lock(lock, name):
    with span(name + '.wait'):
        lock.acquire()
    try:
        with span(name + '.hold'):
            yield
    finally:
        lock.release()


def operation(name):
    def decorate(callback):
        @wraps(callback)
        def wrapped(*args, **kwargs):
            with span(name):
                return callback(*args, **kwargs)
        return wrapped
    return decorate


def trace_callback(event, emit, session_id, *, request_fields=()):
    def decorate(callback):
        @wraps(callback)
        def wrapped(request):
            identity = {'execution_id': request.get('execution_id')}
            identity.update({field: request.get(field) for field in request_fields})
            with trace_scope(event, emit, session_id, **identity):
                return callback(request)
        return wrapped
    return decorate
