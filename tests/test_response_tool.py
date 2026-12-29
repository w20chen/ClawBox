"""Exercise bounded Tool restore on an already generated model response."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from clawbox.experiments.admission import AdmissionCancelled
from clawbox.experiments.session_binding import tool_lifecycle_lock
from clawbox.experiments.snapshot_timing import PreparationQueue
from test_snapshot_timing import manual_prewarm, timing


def respond(env, names=('exec',)):
    for vm in (env.runtime_lifecycle, env.lifecycle):
        vm.checkpoint_since = lambda started: None
    return env.prepare_model_response(
        0, {'tool_calls': [{'function': {'name': n}} for n in names]},
        dict(request_id='request', request_started_at=1., model_generated_at=2.))


def test_response_tool_overlaps_reconnect_but_joins_both_checks(monkeypatch):
    env, restored, events, executor, _ = manual_prewarm(monkeypatch)
    q = executor.preparation
    tool_started, allow_ready, probing, relay_done = Event(), Event(), Event(), Event()
    restore = env.restore

    def run(*args, **kw):
        assert not kw['speculative']
        restore(*args, **kw)
        if kw['role'] == 'tool':
            tool_started.set()

    def reconnect():
        assert tool_started.wait(3)
        assert env.wait_lock.locked() and env.tool_prewarm_gate.locked()
        assert not probing.is_set()
        relay_done.set()
        return SimpleNamespace(exit_code=0)

    def check(**kw):
        assert relay_done.is_set() and env.tool_prewarm_gate.locked()
        assert kw == dict(request_id='request', on_response=True)
        probing.set()
        assert allow_ready.wait(4)

    def admit():
        with tool_lifecycle_lock(env.tool_prewarm_gate, env.wait_lock):
            assert env.lifecycle.resident
            return True

    env.restore = run
    env.reconnect_relay = reconnect
    env.prepare_restored_tool = check
    try:
        result = respond(env, ('read', 'exec'))
        assert result['tool_call_count'] == 2 and probing.wait(3)
        assert q.metrics()['active'] == 1 and q.metrics()['reserved_mib'] == 4
        assert restored == ['runtime', 'tool']
        with ThreadPoolExecutor(1) as pool:
            joined = pool.submit(admit)
            assert not joined.done()
            allow_ready.set()
            assert joined.result(3)
        assert q.metrics()['active'] == q.metrics()['reserved_mib'] == q.metrics()['pending'] == 0
        assert not q.metrics()['failures']
        assert [e['event'] for e in events if e['event'].startswith('response_tool_')] == [
            'response_tool_restore_started', 'response_tool_restore_ready']
        outcome = next(e for e in events if e['event'] == 'snapshot_response_timing')
        assert not outcome['prewarm_started'] and not outcome['prewarm_ready_before_response']
    finally:
        allow_ready.set()
        executor.close()


@pytest.mark.parametrize('skip', ['no_call', 'other', 'resident', 'idle_only', 'busy',
                                  'stopping', 'cancel', 'peer', 'full', 'off'])
def test_response_tool_skips_unneeded_or_conflicting_claim(monkeypatch, skip):
    env, restored, events, executor, _ = manual_prewarm(
        monkeypatch, mode='idle_only' if skip == 'idle_only' else 'queued')
    env.runtime_lifecycle.resident = True
    names = ('edit',)
    release = Event()
    if skip == 'no_call':
        names = ()
    elif skip == 'other':
        names = ('sessions_spawn',)
    elif skip == 'resident':
        env.lifecycle.resident = True
    elif skip == 'busy':
        env.tool_prewarm_gate.acquire()
    elif skip == 'stopping':
        env.prewarm_stopping.set()
    elif skip == 'cancel':
        env.arm_cancel = Event()
        env.arm_cancel.set()
    elif skip == 'peer':
        env.session_binding = SimpleNamespace(lock=Lock(),
                                             domain=env.session)
    elif skip == 'full':
        assert executor.preparation.try_response(('other', 'q'), 8, lambda: release.wait(3))
    elif skip == 'off':
        env.session.arm.policy = env.session.arm.policy.model_copy(update={'gpu_prewarm': 'off'})
    try:
        respond(env, names)
        assert env.tool_prewarm_gate.locked() == (skip == 'busy')
    finally:
        release.set()
        if skip == 'busy':
            env.tool_prewarm_gate.release()
        executor.close()
    assert not restored
    env.prepare_restored_tool.assert_not_called()
    assert not any(e['event'].startswith('response_tool_') for e in events)


def test_response_tool_limits_reuse_and_drain():
    events = []
    q = PreparationQueue(timing(max_concurrent_prewarms=1), emit=events.append)
    release = Event()
    try:
        first = q.try_response(('s', 'r'), 4096, lambda: release.wait(3))
        assert first is not None
        for key in [('s', 'r'), ('another', 'r2')]:
            assert q.try_response(key, 1, pytest.fail) is None
        q.cancel(('s', 'r'))
        assert q.metrics()['reserved_mib'] == 4096
        release.set()
        first.result(3)
        assert q.metrics()['reserved_mib'] == 0
        assert q.try_response(('a', 'b'), 4097, pytest.fail) is None
        q.try_response(('a', 'c'), 1, Mock(side_effect=AdmissionCancelled('stopped'))).result(3)
        q.cancel_session('a', wait=True)
        assert q.metrics()['active'] == q.metrics()['reserved_mib'] == q.metrics()['pending'] == 0
        q.check()
    finally:
        release.set()
        q.close()
    assert q.try_response(('a', 'd'), 1, pytest.fail) is None


@pytest.mark.parametrize('failure', ['submit', 'restore', 'probe'])
def test_response_failure_is_visible_and_releases_tool_gate(monkeypatch, failure):
    env, _, events, executor, _ = manual_prewarm(monkeypatch)
    env.runtime_lifecycle.resident = True
    q = executor.preparation
    fail = Mock(side_effect=RuntimeError(failure))
    try:
        if failure == 'submit':
            monkeypatch.setattr(q._pool, 'submit', fail)
            with pytest.raises(RuntimeError, match='submit'):
                respond(env)
        else:
            if failure == 'probe':
                env.prepare_restored_tool = fail
            else:
                env.restore = fail
            respond(env)
            q.cancel_session('session', wait=True)
            with pytest.raises(RuntimeError, match='snapshot preparation'):
                executor.check()
            assert any(e['event'] == 'snapshot_preparation_failed' and
                       e['fatal_to_arm'] and e['phase'] == 'response' for e in events)
        assert q.metrics()['active'] == q.metrics()['reserved_mib'] == q.metrics()['pending'] == 0
    finally:
        executor.close()
    assert not env.tool_prewarm_gate.locked()


def test_cancellation_before_submission_runs_refunds_both_limits(monkeypatch):
    from concurrent.futures import Future
    env, _, _, executor, _ = manual_prewarm(monkeypatch)
    env.runtime_lifecycle.resident = True
    job = Future()
    q = executor.preparation
    monkeypatch.setattr(q._pool, 'submit', lambda *args, **kwargs: job)
    try:
        respond(env)
        assert env.tool_prewarm_gate.locked()
        assert job.cancel()
        assert not env.tool_prewarm_gate.locked()
        assert q.metrics()['active'] == q.metrics()['reserved_mib'] == q.metrics()['pending'] == 0
    finally:
        executor.close()
