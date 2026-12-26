from types import SimpleNamespace as NS

import pytest

from clawbox.integrations.response_forecast import LengthHistory, ResponseForecaster


def setup(*, warm=True):
    records, outputs = [], []
    engine = NS(engine_id='A0', role='A', reqs={})
    engine.v = NS(sched=NS(_preempt_request=lambda r: None))
    call = NS(kind='agg', aborted=False, request_id='r', job='s', O=10,
              n_out=0, engine=engine, reasoning_output_tokens=None)
    engine.reqs['native-r'] = call
    sim = NS(t=0., engines=[engine], client_return_s=lambda c: .2,
             on_output_token=lambda c, n: outputs.append((c.n_out, n)))
    service = NS(feed=NS(publish=records.append), sim=sim,
                 epoch0=100., clock=NS(wall=lambda t: t, w0=0., virtual=lambda t: sim.t),
                 active={'r': {'call': call}}, completed=lambda c: None)
    observer = ResponseForecaster(service)
    observer.install()
    if warm:
        for i in range(8):
            observer.history.complete(str(i), 10)
    return observer, service, call, records, outputs


def native(service, event, **fields):
    record = dict(request_id='r', session_id='s', engine_id='A0',
                  role='A', event=event, t=service.sim.t)
    service.feed.publish(record | fields)


def test_quartile_uses_only_completed_lengths_beyond_current_prefix():
    history = LengthHistory()
    for i in range(20):
        history.complete(str(i), i + 1)
    assert history.quantiles('new', 4) == (9, 16, 5)
    assert history.quantiles('new', 13) == (None, 0, None)


def test_forecast_uses_completed_responses_without_mutating_native_output():
    observer, service, call, records, outputs = setup()
    native(service, 'prefill_start')
    assert records[-1]['remaining_s'] is None
    native(service, 'first_token')
    call.n_out = 1
    service.sim.on_output_token(call, 1)
    assert records[-1]['unavailable_reason'] == 'decode_rate_unavailable'
    service.sim.t = 1.
    call.n_out = 3
    service.sim.on_output_token(call, 2)
    result = records[-1]
    assert result['remaining_s'] == pytest.approx(3.7)
    assert result['output_length_source'] == 'completed_responses'
    assert result['estimated_tokens_left'] == 7 and result['history_samples'] == 8
    assert result['target'] == 'native_response_ready'
    assert result['rate_s_per_token'] == .5
    assert outputs == [(1, 1), (3, 2)]
    assert call.n_out == 3 and call.O == 10 and service.sim.t == 1.
    assert not any(r['event'].startswith('think') for r in records)
    # The same hook receives token counts from the native decode-span fast path.
    service.sim.t = 4.5
    call.n_out = 10
    service.sim.on_output_token(call, 7)
    assert records[-1]['remaining_s'] is None
    assert records[-1]['unavailable_reason'] == 'insufficient_completed_responses'


def test_identical_prefix_identical_forecasts_even_at_true_last_token():
    def prefix(total):
        observer, service, call, records, _ = setup()
        call.O = total
        observer.rates['A0'].append((0., .5))
        observer.queue_delays['A0'].extend([(0., 3.)] * 4)
        native(service, 'queued', est_wait_s=2.)
        for service.sim.t, call.n_out in [(0., 1), (1., 3), (1.1, 4)]:
            service.sim.on_output_token(call, 1)
        return records
    assert prefix(4) == prefix(4000)
    assert prefix(3)[-1]['remaining_s'] == pytest.approx(3.7)


def test_no_learning_from_partial_cancelled_or_disconnected_requests():
    observer, service, call, records, _ = setup(warm=False)
    for i in range(7):
        observer.history.complete(str(i), 10)
    for service.sim.t, call.n_out in [(0., 1), (1., 3)]:
        service.sim.on_output_token(call, 1)
    assert records[-1]['remaining_s'] is None
    native(service, 'finish', reason='done')
    service.sim.on_output_token(call, 1)
    assert records[-1]['phase'] == 'finished'
    call.aborted = True
    service.completed(call)
    call.aborted = False
    service.active['r']['disconnected'] = True
    service.completed(call)
    assert observer.history.estimate('other', 1) == (None, 0)
    service.active['r']['disconnected'] = False
    service.completed(call)
    assert observer.history.estimate('other', 1) == (9, 8)
    assert observer.history.estimate('other', 3) == (None, 0)


def test_condition_on_progress_and_previous_response_with_bounded_history():
    history = LengthHistory()
    for i in range(32):
        history.complete(i, 4)
        history.complete(i, 12 if i < 16 else 80)
    history.complete('s', 5)
    assert history.estimate('s', 12) == (68, 16)
    assert history.estimate('new', 1) == (3, 33)
    for i in range(4096):
        history.complete(('new', i), 2)
    assert history.estimate('s', 2) == (None, 0)
    assert len(history.previous) == 4096


def test_one_stalled_stream_does_not_extrapolate_a_slow_rate():
    observer, service, call, records, _ = setup()
    observer.rates['A0'].extend([(0., .1), (0., .1)])
    for service.sim.t, call.n_out in [(0., 1), (1., 3)]:
        service.sim.on_output_token(call, 1)
    assert records[-1]['rate_s_per_token'] == .1


def test_completed_streams_calibrate_bursts_without_changing_simulated_timing():
    observer, service, call, records, _ = setup()
    state = service.active['r']
    state['record'] = {'first_token': 0.}
    service.sim.t = 2.7
    call.n_out = 10
    call.n_preempt = 1
    service.completed(call)
    call.n_preempt = 0
    state['disconnected'] = True
    service.completed(call)
    assert not observer.completed_rates['A0']
    state['disconnected'] = False
    for i in range(4):
        call.job = f'done-{i}'
        service.completed(call)
    call.job = 'next'
    for service.sim.t, call.n_out in [(3., 1), (3.5, 6)]:
        service.sim.on_output_token(call, 1)
    assert records[-1]['rate_s_per_token'] == pytest.approx(.2)
    assert records[-1]['remaining_s'] == pytest.approx(1.)
    assert (service.sim.t, call.n_out) == (3.5, 6)
    # No compounding in the live-rate history. Stale completions expire.
    assert observer.rates['A0'][-1] == (3.5, .1)
    service.sim.t = 34.
    observer.rates['A0'].append((34., .1))
    observer.queue_delays['A0'].extend([(34., .1)]*4)
    native(service, 'queued', est_wait_s=1.)
    assert records[-1]['rate_s_per_token'] == .1
    assert not observer.completed_rates['A0']


def test_recovered_decode_does_not_price_a_stall_into_every_token():
    _, service, call, records, _ = setup()
    for t, n in [(0., 1), (3., 2), (3.5, 7)]:
        service.sim.t, call.n_out = t, n
        service.sim.on_output_token(call, 1)
    assert records[-2]['rate_s_per_token'] == 3.
    assert records[-1]['rate_s_per_token'] == pytest.approx(.1)


def test_length_group_crossing_16_does_not_replace_the_distribution():
    history = LengthHistory()
    for i in range(100):
        history.complete(i, 4 if i < 17 else 100)
        history.complete(i, 101+i if i < 2 else (1000 if i < 17 else 200))
    history.complete('target', 4)
    values = [history.quantiles('target', n) for n in (100, 101, 102)]
    assert [n for _, n, _ in values] == [17, 16, 15]
    assert all(0 < early <= mid for mid, _, early in values)
    assert max(x[0] for x in values) - min(x[0] for x in values) <= 105


def test_queue_estimate_combines_fresh_engine_rate_and_queue_age():
    observer, service, call, records, _ = setup()
    observer.rates['A0'].append((0., .5))
    observer.queue_delays['A0'].extend([(0., 3.)] * 4)
    service.sim.t = 1.
    native(service, 'queued', est_wait_s=300., queued_since=0.)
    assert records[-1]['estimated_queue_s'] == 2.
    assert records[-1]['remaining_s'] == pytest.approx(7.2)
    native(service, 'prefill_start', recompute=True)
    assert records[-1]['remaining_s'] is None
    native(service, 'queued', layer='kv_transfer', est_wait_s=10.)
    assert records[-1]['remaining_s'] is None
    service.sim.t = 9.
    native(service, 'queued', est_wait_s=3.)
    assert records[-1]['remaining_s'] is None


def test_queue_needs_recent_observations_of_actual_first_tokens():
    observer, service, call, records, _ = setup()
    observer.rates['A0'].append((0., .5))
    for i in range(4):
        service.sim.t = float(i)
        native(service, 'queued', est_wait_s=300.)
        assert records[-1]['remaining_s'] is None
        service.sim.t += .1
        native(service, 'first_token')
    native(service, 'queued', est_wait_s=300.)
    assert records[-1]['estimated_queue_s'] == pytest.approx(.1)
    service.sim.t = 35.
    observer.rates['A0'].append((35., .5))
    native(service, 'queued', est_wait_s=300.)
    assert records[-1]['remaining_s'] is None


def test_preemption_and_observation_expiry_invalidate_eta():
    observer, service, call, records, _ = setup()
    for t, n in [(0., 1), (1., 3)]:
        service.sim.t, call.n_out = t, n
        service.sim.on_output_token(call, n)
    call.engine.v.sched._preempt_request(NS(request_id='native-r'))
    assert records[-1]['phase'] == 'blocked'
    assert records[-1]['unavailable_reason'] == 'preempted'
    assert records[-1]['remaining_s'] is None
    for t, n in [(2., 4), (3., 6)]:
        service.sim.t, call.n_out = t, n
        service.sim.on_output_token(call, 2)
    assert records[-1]['remaining_s'] == pytest.approx(2.2)
    service.sim.t = 5.1
    observer.expire()
    assert records[-1]['phase'] == 'unknown' and records[-1]['remaining_s'] is None
    service.active.clear()
    observer.expire()
    assert not observer.requests


def test_p_leg_output_and_finish_never_claim_full_response():
    _, service, call, records, outputs = setup()
    call.kind = 'prefill'
    service.sim.on_output_token(call, 1)
    assert not records and outputs == [(0, 1)]
    native(service, 'finish', role='P', reason='done')
    assert len(records) == 1 and records[0]['event'] == 'finish'
