"""CPU policy and KV ownership checks; not GPU performance evidence."""
from collections import deque
import enum
import math
from types import SimpleNamespace
from types import ModuleType
import sys

import pytest

from serving_sim.policies.continuum_reproduction import CacheMissProfile, ToolCallEstimator
from serving_sim.policies import continuum_overlay as policy_module


class Status(enum.Enum):
    WAITING = 1
    RUNNING = 2
    FINISHED_LENGTH_CAPPED = 3
    FINISHED_ABORTED = 4


class Request(SimpleNamespace):
    def is_finished(self):
        return self.status.name.startswith('FINISHED_')


def request(job, step=1, *, last=False, arrival=0, tools=None):
    values = dict(job_id=job, is_last_step=last, step_index=step,
                  this_func_calls=['exec'] if tools is None else tools)
    return Request(request_id=f'{job}-{step}',
                   sampling_params=SimpleNamespace(extra_args={policy_module.SAMPLING_KEY: values}),
                   status=Status.WAITING, arrival_time=arrival, num_tokens=64,
                   num_prompt_tokens=60, num_computed_tokens=63, output_token_ids=[1, 2])


@pytest.fixture
def state(monkeypatch):
    request_module = ModuleType('vllm.v1.request')
    request_module.RequestStatus = Status
    monkeypatch.setitem(sys.modules, 'vllm', ModuleType('vllm'))
    monkeypatch.setitem(sys.modules, 'vllm.v1', ModuleType('vllm.v1'))
    monkeypatch.setitem(sys.modules, 'vllm.v1.request', request_module)
    clock = SimpleNamespace(now=0.0)
    freed = []
    scheduler = SimpleNamespace(waiting=[], kv_holding_waiting=[], requests={}, running=[],
                                _free_request_blocks=lambda r: freed.append(r.request_id))
    scheduler.finish_requests = lambda ids, status: None
    profile = CacheMissProfile(mode='prefill', model='m', max_context_tokens=1024,
                               quadratic_seconds=(0, 0, math.e ** 2))
    policy = policy_module.ContinuumState(
        scheduler, ToolCallEstimator(cache_miss_profile=profile, clock=lambda: clock.now),
        clock=lambda: clock.now)
    return policy, scheduler, clock, freed


def finish(policy, req):
    req.status = Status.FINISHED_LENGTH_CAPPED
    policy.finished(req)
    return policy.retain(req)


def test_ttl_expiry_keeps_queued_return_then_frees_once(state):
    policy, scheduler, clock, freed = state
    first = request('a')
    policy.arrive(first)
    assert finish(policy, first)
    assert policy.pins['a'].deadline == pytest.approx(2)
    clock.now = 1
    followup = request('a', 2)
    policy.arrive(followup)
    scheduler.waiting.append(followup)
    clock.now = 3
    policy.expire()
    assert not freed
    scheduler.waiting.clear()
    policy.expire()
    policy.expire()
    assert freed == ['a-1']


def test_preempted_empty_request_is_not_pinned(state):
    policy, _, _, _ = state
    req = request('a')
    policy.arrive(req)
    req.num_computed_tokens = 0
    assert not finish(policy, req)
    assert not policy.pins


def test_pressure_replacement_and_final_turn_balance_owned_requests(state):
    policy, _, _, freed = state
    for step in (1, 2, 3):
        req = request('a', step, last=step == 3)
        policy.arrive(req)
        assert finish(policy, req) is (step < 3)
    assert not policy.pins
    assert freed == ['a-1', 'a-2']


def test_release_suppresses_delayed_pin_and_trains_only_completed_program(state):
    policy, scheduler, _, freed = state
    req = request('a', 7)
    policy.arrive(req)
    req.status = Status.FINISHED_LENGTH_CAPPED
    policy.finished(req)
    scheduler.requests[req.request_id] = req
    assert policy.release_program('a', True, 7)['released']
    assert not policy.retain(req)
    assert policy.estimator._turn_pairs == [(k, 7-k) for k in range(1, 8)]
    policy.release_program('a', True, 7)
    assert not freed


def test_cancelled_program_does_not_train_and_late_arrival_is_aborted(state):
    policy, _, _, _ = state
    req = request('a', 4)
    policy.arrive(req)
    finish(policy, req)
    policy.release_program('a', False, 4)
    assert not policy.estimator._turn_pairs
    late = request('a', 5)
    assert policy.arrive(late) is False
    assert late.continuum_released


@pytest.mark.parametrize('tools,last', [([], False), (['fast', 'slow'], True)])
def test_no_tool_or_final_turn_does_not_pin(state, tools, last):
    policy, _, _, _ = state
    req = request('a', last=last, tools=tools)
    policy.arrive(req)
    assert finish(policy, req) is False


class BaseQueue(deque):
    def remove_request(self, req):
        self.remove(req)


def test_program_fcfs_prefers_a_return_with_a_live_pin(state):
    policy, _, _, _ = state
    old, returning = request('old', arrival=1), request('returning', arrival=2)
    policy.arrive(old)
    policy.arrive(returning)
    finish(policy, returning)
    returning = request('returning', 2, arrival=3)
    policy.arrive(returning)
    queue = policy_module._queue_type(BaseQueue)(policy)
    queue.extend((old, returning))
    assert queue.peek_request() is returning


def test_collaboration_progress_uses_absolute_due_and_can_shorten_pin(state):
    policy, scheduler, clock, _ = state
    req = request('returning')
    policy.arrive(req)
    assert finish(policy, req)
    scheduler._continuum = policy
    clock.now = 10.
    from serving_sim.policies.continuum import Continuum
    adapter = object.__new__(Continuum)
    config = dict(forecast_horizon_s=60., late_grace_s=2., event_grace_s=5.)
    first = dict(program_id='returning', event='tool.progress', tool_call_id=1,
                 turn_id=1, observed_at=7., remaining_s=5., valid_for_s=10.)
    assert adapter.collaboration_signal(scheduler, first, config)
    assert policy.pins['returning'].deadline == pytest.approx(14.)
    revised = dict(first, observed_at=9., remaining_s=1.)
    assert adapter.collaboration_signal(scheduler, revised, config)
    assert policy.pins['returning'].deadline == pytest.approx(12.)
    assert policy.counts['collaboration_ttl_shortened'] == 1
    clock.now = 11.
    assert adapter.collaboration_signal(scheduler, dict(
        program_id='returning', event='tool.finished', tool_call_id=1,
        turn_id=1, observed_at=11.,
    ), config)
    assert policy.pins['returning'].deadline == pytest.approx(16.)


def collaboration_case(state):
    from serving_sim.policies.continuum import Continuum
    policy, scheduler, clock, freed = state
    req = request('p')
    policy.arrive(req)
    assert finish(policy, req)
    scheduler._continuum = policy
    adapter = object.__new__(Continuum)
    config = dict(forecast_horizon_s=60., late_grace_s=2., event_grace_s=5.)

    def send(kind='tool.progress', **fields):
        event = dict(program_id='p', turn_id=1, event=kind, observed_at=clock.now)
        if kind.startswith('tool.'):
            event['tool_call_id'] = 1
        if kind not in {'runtime.ready', 'tool.finished'}:
            event.update(remaining_s=10., valid_for_s=20.)
        event.update(fields)
        return adapter.collaboration_signal(scheduler, event, config)
    return send


@pytest.mark.parametrize('remaining', [1., 100.])
def test_expired_forecast_cannot_update_or_release_pin(state, remaining):
    send = collaboration_case(state)
    policy, _, clock, freed = state
    original = policy.pins['p'].deadline
    clock.now = 1.
    assert not send(observed_at=0., remaining_s=remaining, valid_for_s=1.)
    assert policy.pins['p'].deadline == original
    assert not freed
    assert policy.counts['collaboration_forecast_expired'] == 1


def test_forecast_horizon_uses_remaining_at_consumption(state):
    send = collaboration_case(state)
    policy, _, clock, _ = state
    clock.now = 20.
    assert send(observed_at=0., remaining_s=70., valid_for_s=30.)
    assert policy.pins['p'].deadline == 72.
    assert send(remaining_s=61.)
    assert 'p' not in policy.pins
    assert 'p' not in policy._collaboration_deadlines


def test_saved_forecast_expiry_restores_original_base_without_renewal(state):
    send = collaboration_case(state)
    policy, _, clock, freed = state
    original = policy.pins['p'].deadline
    assert send(remaining_s=50., valid_for_s=1.)
    clock.now = 1.
    policy.expire()
    assert policy.pins['p'].deadline == original
    assert not policy._collaboration_deadlines
    clock.now = original
    policy.expire()
    assert freed == ['p-1']


def test_pressure_uses_return_time_instead_of_ready_grace(state):
    send = collaboration_case(state)
    policy, _, clock, _ = state
    other = request('other')
    policy.arrive(other)
    assert finish(policy, other)
    assert send('runtime.ready')
    assert policy.pins['p'].deadline > policy.pins['other'].deadline
    assert policy.pressure_victim() == 'other'
    policy.arrive(request('p', 2))
    policy.release_pin('p', 'replaced')
    row = policy.pin_history[0]
    assert row['returned'] == clock.now and row['reason'] == 'replaced'
    assert row['updates'] and row['base_deadline'] == pytest.approx(2)


def test_ready_replaces_only_corresponding_dependency(state):
    send = collaboration_case(state)
    policy, _, clock, _ = state
    assert send(remaining_s=20.)
    assert send('runtime.restore_eta', remaining_s=40.)
    clock.now = 1.
    assert send('runtime.ready')
    assert policy.pins['p'].deadline == 22.  # Tool is still outstanding.
    assert send('tool.finished')
    assert policy.pins['p'].deadline == 6.
    assert not send(observed_at=0., remaining_s=50.)
    assert not send('runtime.restore_eta', observed_at=0., remaining_s=50.)
    assert policy.pins['p'].deadline == 6.
    clock.now = 2.
    assert send('runtime.restore_eta', remaining_s=10.)  # A new restore in the same turn.
    assert policy.pins['p'].deadline == 14.


def test_ready_without_pin_still_prevents_late_tool_forecast(state):
    send = collaboration_case(state)
    policy, _, clock, _ = state
    policy.release_pin('p', 'pressure')
    clock.now = 1.
    assert not send('tool.finished')
    assert policy._collaboration_completed['p'][('tool', 1)] == 1.
    assert not send(observed_at=0.)
    assert policy.counts['collaboration_completed_ignored'] == 1
    assert not policy.pins


def test_actual_request_clears_old_turn_without_releasing_queued_kv(state):
    send = collaboration_case(state)
    policy, scheduler, clock, freed = state
    assert send(remaining_s=50.)
    clock.now = 1.
    followup = request('p', 2)
    policy.arrive(followup)
    scheduler.waiting.append(followup)
    assert not policy._collaboration_deadlines
    assert not send(remaining_s=100.)
    assert not send('tool.finished')
    clock.now = 3.
    policy.expire()
    assert not freed
    assert finish(policy, followup)
    assert send(turn_id=2, tool_call_id=2, remaining_s=1.)
    assert policy.pins['p'].deadline == 6.
    assert freed == ['p-1']


def test_ready_with_old_timestamp_cannot_cancel_new_runtime_restore(state):
    send = collaboration_case(state)
    policy, _, clock, _ = state
    clock.now = 2.
    assert send('runtime.restore_eta')
    assert not send('runtime.ready', observed_at=1.)
    assert policy.pins['p'].deadline == 14.


def test_expiry_wakes_scheduler_before_extended_deadline(state):
    from serving_sim.policies.continuum import Continuum
    send = collaboration_case(state)
    policy, scheduler, _, _ = state
    assert send(remaining_s=50., valid_for_s=1.)
    scheduler.waiting.append(SimpleNamespace(job_id='other'))
    assert Continuum.wake_at(scheduler, 0.) == 1.
    policy.release_program('p', False, 1)
    assert not policy._collaboration_deadlines
    assert not policy._collaboration_completed
    assert not policy.collaboration_turns
