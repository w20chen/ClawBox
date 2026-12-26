"""Online time to native response readiness, before HTTP delivery or VM restore."""
from bisect import bisect_right, insort
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from statistics import median
import asyncio
import math
import time


PROTOCOL = 2
SOURCE = 'conditional_median_online_rate'
LENGTH_SOURCE = 'completed_responses'


class LengthHistory:
    """One cluster's bounded history, updated only after successful responses."""

    def __init__(self):
        self.recent = deque()
        self.previous = {}
        self.lengths = defaultdict(list)

    def _keys(self, session):
        previous = self.previous.get(session)
        if previous is None:
            return ('first', 'all')
        return (previous[2].bit_length(), 'followup', 'all')

    def complete(self, session, tokens):
        tokens = int(tokens)
        keys = self._keys(session)
        for key in keys:
            insort(self.lengths[key], tokens)
        entry = (session, keys, tokens)
        self.previous[session] = entry
        self.recent.append(entry)
        if len(self.recent) > 4096:
            expired = self.recent.popleft()
            owner, old_keys, old = expired
            if self.previous.get(owner) is expired:
                del self.previous[owner]
            for key in old_keys:
                values = self.lengths[key]
                values.pop(bisect_right(values, old) - 1)

    def estimate(self, session, generated):
        left, samples, _ = self.quantiles(session, generated)
        return left, samples

    def quantiles(self, session, generated):
        # Only lengths that could still be decoding at this prefix contribute.
        narrow = []
        for key in self._keys(session):
            values = self.lengths[key]
            start = bisect_right(values, generated)
            samples = len(values) - start
            if samples < 8:
                continue
            mid = values[start + samples // 2] - generated
            early = values[start + samples // 4] - generated
            # Blend conditional quantiles around the old 16-sample cutoff.
            # Broader groups include the narrower group, so do not add counts.
            if key != 'all' and samples < 24:
                if samples > 8:
                    narrow.append((mid, samples, early))
                continue
            for local_mid, count, local_early in reversed(narrow):
                weight = (count - 8) / 16
                mid = round(mid + weight * (local_mid - mid))
                early = round(early + weight * (local_early - early))
                samples = count
            return mid, samples, early
        return None, 0, None


class ResponseForecaster:
    def __init__(self, service, *, interval=0.5, window=5.0, validity=2.0):
        if not all(math.isfinite(v) and v > 0 for v in (interval, window, validity)) or interval >= validity:
            raise ValueError('forecast requires positive window and 0 < interval < validity')
        self.service = service
        self.interval, self.window, self.validity = interval, window, validity
        self.requests = {}
        self.history = LengthHistory()
        self.rates = defaultdict(lambda: deque(maxlen=128))
        self.completed_rates = defaultdict(lambda: deque(maxlen=32))
        self.queue_delays = defaultdict(lambda: deque(maxlen=32))
        self.publish = service.feed.publish

    def _engine_rate(self, engine, now):
        rates = self.rates[engine]
        while rates and rates[0][0] < now - self.window:
            rates.popleft()
        return median(value for _, value in rates) if rates else None

    def _queue_wait(self, event, st):
        now = event['t']
        since = event.get('queued_since', now)
        start = st.setdefault('queue_start', since)
        wait = event.get('est_wait_s')
        if type(wait) not in (int, float) or not math.isfinite(wait) or wait < 0:
            return None
        # The native estimate charges the full prompt before prefix hits are
        # known. Bound it by recently observed queue-to-first-token delays.
        delays = self.queue_delays[event['engine_id']]
        while delays and delays[0][0] < now - 30.:
            delays.popleft()
        if len(delays) < 4:
            return None
        return max(0., min(wait + since - now, median(d for _, d in delays) + start - now))

    def _forecast(self, event, call, phase, rate, wait=0.):
        left, samples, early = self.history.quantiles(call.job, call.n_out)
        remaining, reason, early_s = None, None, None
        if rate is None:
            reason = 'decode_rate_unavailable'
        elif left is None:
            reason = 'insufficient_completed_responses'
        else:
            # A forecast is triggered by progress. During contention, a short
            # burst can look much faster than sustained generation. Give each
            # recent completed stream one vote regardless of its token count.
            samples_by_time = self.completed_rates[event['engine_id']]
            while samples_by_time and samples_by_time[0][0] < event['t'] - 30.:
                samples_by_time.popleft()
            if len(samples_by_time) >= 4:
                rate = (rate + median(v for _, v in samples_by_time)) / 2
            remaining = wait + left * rate + self.service.sim.client_return_s(call)
            early_s = remaining - (left - early) * rate
        self._emit(event, phase, remaining, reason=reason,
                   output_tokens=call.n_out, rate_s_per_token=rate,
                   estimated_tokens_left=left, history_samples=samples,
                   estimated_queue_s=wait, remaining_p25_s=early_s)

    def _state(self, rid):
        return self.requests.setdefault(rid, dict(points=deque(), phase=None,
                                                  remaining=None, last_observation=-math.inf))

    def _emit(self, event, phase, remaining=None, *, reason=None, **fields):
        st = self._state(event['request_id'])
        now = float(event['t'])
        st.update(phase=phase, remaining=remaining, last_observation=now,
                  identity={k: event[k] for k in ('request_id', 'session_id', 'engine_id', 'role')})
        self.publish(dict(st['identity'], event='response_forecast', t=now,
            wall_t=self.service.epoch0 + self.service.clock.wall(now) - self.service.clock.w0,
            forecast_protocol=PROTOCOL, phase=phase, remaining_s=remaining,
            valid_for_s=self.validity, unavailable_reason=reason,
            target='native_response_ready', source=SOURCE,
            output_length_source=LENGTH_SOURCE, **fields))

    def observe(self, event):
        """Called after publishing an unchanged native signal."""
        rid, phase = event['request_id'], event['event']
        st = self._state(rid)
        if phase in {'queued', 'prefill_start', 'generation_blocked'}:
            st['points'].clear()
            st.pop('previous_output', None)
            if phase == 'queued' and event.get('layer') != 'kv_transfer' and event['role'] != 'D':
                wait = self._queue_wait(event, st)
                rate = self._engine_rate(event['engine_id'], event['t'])
                active = self.service.active.get(rid)
                call = active.get('call') if active else None
                if wait is not None and rate and call is not None:
                    self._forecast(event, call, 'queued', rate, wait)
                    return
            self._emit(event, 'blocked' if phase != 'prefill_start' else 'prefill',
                       reason=event.get('reason') or event.get('layer') or 'prefill_remaining_unknown')
        elif phase == 'first_token' and 'queue_start' in st:
            delay = event['t'] - st.pop('queue_start')
            self.queue_delays[event['engine_id']].append((event['t'], delay))
        elif phase == 'finish' and event['role'] in {'A', 'D'}:
            # Finish may be cancellation. Actual completion/delivery owns cleanup.
            self._emit(event, 'finished', reason='awaiting_complete_response')

    def output(self, call, count):
        if call.kind == 'prefill' or call.aborted:
            return
        now = self.service.sim.t
        st = self._state(call.request_id)
        # The native scheduler can free the request inside update_from_output
        # before the engine delivers that batch's last output tokens.
        if st['phase'] == 'finished':
            return
        points = st['points']
        points.append((now, call.n_out))
        while len(points) > 2 and points[1][0] < now-self.window:
            points.popleft()
        if st['phase'] == 'decoding' and now - st['last_observation'] < self.interval:
            return
        rate = None
        previous = st.get('previous_output')
        st['previous_output'] = (now, call.n_out)
        if len(points) > 1 and now > points[0][0] and call.n_out > points[0][1]:
            rate = (now-points[0][0]) / (call.n_out-points[0][1])
            # A long stall can dominate the whole engine's five-second window.
            # Require a fresh interval of actual progress before pricing the
            # remaining tokens at the recovered speed. Ignore single-token gaps.
            if previous is not None:
                elapsed, progress = now - previous[0], call.n_out - previous[1]
                if self.interval <= elapsed <= self.validity and progress >= 4:
                    recent = elapsed / progress
                    if rate > 2 * recent:
                        rate = recent
            # Avoid projecting one request's temporary stall across its entire tail.
            engine = call.engine.engine_id
            self.rates[engine].append((now, rate))
            rate = min(rate, self._engine_rate(engine, now))
        event = dict(request_id=call.request_id, session_id=call.job,
                     engine_id=call.engine.engine_id, role=call.engine.role, t=now)
        self._forecast(event, call, 'decoding', rate)

    def expire(self):
        now = self.service.clock.virtual(time.monotonic())
        for rid, st in list(self.requests.items()):
            if rid not in self.service.active:
                self.requests.pop(rid, None)
            elif st['remaining'] is not None and now-st['last_observation'] > self.validity:
                self._emit(dict(st['identity'], t=now), 'unknown',
                           reason='no_fresh_generation_observation')

    def install(self):
        feed, sim = self.service.feed, self.service.sim
        def publish(event):
            self.publish(event)
            self.observe(event)
        feed.publish = publish
        output = sim.on_output_token
        def on_output(call, count):
            output(call, count)
            self.output(call, count)
        sim.on_output_token = on_output
        completed = self.service.completed
        def on_completed(call):
            completed(call)
            state = self.service.active[call.request_id]
            if not call.aborted and not state.get('disconnected') and call.n_out > 0:
                self.history.complete(call.job, call.n_out)
                if call.n_out >= 8 and not call.n_preempt:
                    first = state['record'].get('first_token')
                    if first is not None and sim.t > first:
                        self.completed_rates[call.engine.engine_id].append(
                            (sim.t, (sim.t-first)/(call.n_out-1)))
        self.service.completed = on_completed
        # Native decode-span optimization also calls on_output_token. Observe it
        # without flushing spans or inserting events into the simulated heap.
        for engine in sim.engines:
            scheduler = engine.v.sched
            original = scheduler._preempt_request
            def preempt(request, *args, _original=original, _engine=engine, **kwargs):
                result = _original(request, *args, **kwargs)
                call = _engine.reqs[request.request_id]
                self.observe(dict(request_id=call.request_id, session_id=call.job,
                    engine_id=_engine.engine_id, role=_engine.role, t=sim.t,
                    event='generation_blocked', reason='preempted'))
                return result
            scheduler._preempt_request = preempt


def attach_response_forecasts(app, *, interval=0.5, window=5.0, validity=2.0):
    upstream = app.router.lifespan_context
    @asynccontextmanager
    async def lifespan(application):
        async with upstream(application):
            service = application.state.service
            observer = ResponseForecaster(service, interval=interval, window=window, validity=validity)
            observer.install()
            service.clawbox_forecast = dict(protocol=PROTOCOL, interval_seconds=interval,
                window_seconds=window, validity_seconds=validity,
                target='native_response_ready', output_length_source=LENGTH_SOURCE)
            async def expiry():
                while True:
                    await asyncio.sleep(interval)
                    observer.expire()
            task = asyncio.create_task(expiry())
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    app.router.lifespan_context = lifespan
    return app
