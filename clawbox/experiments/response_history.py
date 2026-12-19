"""Causal host-only response estimates for the same VM lifecycle decisions."""
from bisect import bisect_right, insort
from collections import defaultdict, deque
import math

SOURCE = 'conditional_response_duration'

class ResponseDurationHistory:
    """Condition observed successful response durations on time already waited."""

    def __init__(self, capacity=4096):
        self.capacity = capacity
        self.recent = deque()
        self.values = defaultdict(list)

    def complete(self, first, duration):
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError('response duration must be positive and finite')
        keys = ('first' if first else 'followup', 'all')
        for key in keys:
            insort(self.values[key], duration)
        self.recent.append((keys, duration))
        if len(self.recent) > self.capacity:
            keys, value = self.recent.popleft()
            for key in keys:
                values = self.values[key]
                values.pop(bisect_right(values, value) - 1)

    def estimate(self, first, elapsed):
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError('elapsed response time must be finite and nonnegative')
        for key in ('first' if first else 'followup', 'all'):
            values = self.values[key]
            start = bisect_right(values, elapsed)
            samples = len(values) - start
            if samples >= (8 if key == 'all' else 16):
                return (values[start + samples // 2] - elapsed,
                        values[start + samples // 4] - elapsed, samples, key)
        return None, None, 0, 'insufficient_history'


class ResponseHistoryForecasts:
    """Used only on the client's event loop. No simulator state is consulted."""

    def __init__(self, *, interval, validity, clock, publish, clusters):
        self.interval, self.validity = interval, validity
        self.clock, self.publish = clock, publish
        self.histories = [ResponseDurationHistory() for _ in range(clusters)]
        self.active = {}
        self.sequence = 0

    def begin(self, sid, rid, cluster, first):
        if rid in self.active:
            raise ValueError('duplicate response history request')
        self.active[rid] = dict(session_id=sid, request_id=rid, cluster_id=cluster,
                               first=first, started=self.clock(), last=-math.inf,
                               native={})

    def finish(self, rid, *, successful):
        state = self.active.pop(rid, None)
        if state is not None and successful:
            self.histories[state['cluster_id']].complete(
                state['first'], self.clock() - state['started'])

    def log_native(self, rid, event, engine):
        state = self.active.get(rid)
        if state is None or event == 'response_forecast':
            return False
        # Keep first queue entry and boundaries for independent queue auditing.
        key = (event, engine)
        if event == 'queued' and key in state['native']:
            return False
        state['native'][key] = True
        return True

    def tick(self):
        now = self.clock()
        for rid, state in tuple(self.active.items()):
            if now - state['last'] < self.interval:
                continue
            state['last'] = now
            elapsed = now - state['started']
            remaining, early, samples, group = self.histories[state['cluster_id']].estimate(
                state['first'], elapsed)
            self.sequence += 1
            self.publish(dict(
                event='response_forecast', session_id=state['session_id'], request_id=rid,
                cluster_id=state['cluster_id'], engine_id='host-history', role='A',
                signal_sequence=self.sequence, signal_age_seconds=0.,
                forecast_protocol=2, target='host_response_ready', source=SOURCE,
                output_length_source='unused', phase='waiting',
                remaining_s=remaining, remaining_p25_s=early, valid_for_s=self.validity,
                history_samples=samples, history_group=group, elapsed_seconds=elapsed,
                unavailable_reason='insufficient_completed_responses' if remaining is None else None,
            ))
