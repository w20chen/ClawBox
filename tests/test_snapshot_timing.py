from threading import Event
import time

import pytest

from clawbox.experiments.policy import PolicyCoordinator
from clawbox.experiments.snapshot_timing import PreparationQueue, SnapshotCostModel
from clawbox.experiments.spec import PolicySpec, SnapshotTimingSpec
from test_gpu_policy import Lifecycle, signal, waiting


def timing(**kwargs):
    return SnapshotTimingSpec(initial_checkpoint_seconds=1, initial_restore_seconds=2,
                              prewarm_memory_budget_mib=4096, **kwargs)


def coordinator(**kwargs):
    policy = PolicySpec(name='adaptive', admission='predicted', reclamation='snapshot_pause',
                        eviction='gpu_aware_pressure', restore='reactive', gpu_prewarm='eta',
                        snapshot_cost_aware_reclaim=True, snapshot_timing=timing(), **kwargs)
    return PolicyCoordinator(policy, budget_mib=8192, emergency_free_mib=0, operation_headroom_mib=0)


def test_observed_quantiles_replace_priors_and_do_not_cross_tiers():
    costs = SnapshotCostModel(timing(sample_window=3, quantile=.5))
    assert costs.estimate(('tool', 'cold'), 'restore') == (2, 0)
    for value in (100, 1, 4, 2):
        costs.observe(('tool', 'cold'), 'restore', value)
    assert costs.estimate(('tool', 'cold'), 'restore') == (2, 3)
    assert costs.estimate(('tool', 'warm'), 'restore') == (2, 0)
    with pytest.raises(ValueError):
        costs.observe(('tool', 'cold'), 'restore', float('nan'))


def test_early_return_only_advances_preparation_and_shares_expiry():
    c = coordinator()
    c.policy = c.policy.model_copy(update={'snapshot_timing': timing(prewarm_forecast='p25')})
    waiting(c)
    c._sessions['session'].lifecycle.resident = False
    response = signal(c, remaining_s=10., remaining_p25_s=1.)
    assert response['estimated_response_remaining_seconds'] > 9.
    assert response['should_prewarm']
    assert c.prewarm_plan('session', 'request')['remaining_seconds'] <= 1.
    assert c.wait_for_gpu_prewarm('session', 'request', claim=False)
    assert not signal(c, remaining_s=10., remaining_p25_s=-1.)['should_prewarm']
    wait = c._sessions['session'].model_waits['request']
    assert c._preparation_remaining(wait, time.monotonic()+3.) is None


def test_runtime_forecast_excludes_tool_and_pair_safety_margin():
    c = coordinator(runtime_snapshot=True)
    waiting(c)
    state = c._sessions['session']
    state.lifecycle.resident = state.runtime_lifecycle.resident = False
    for role, values in [('runtime', (2., 3., 4.)), ('tool', (20., 30., 40.))]:
        key = c.snapshot_cost_key('session', role)
        for op, value in zip(('queue', 'restore', 'ready'), values):
            c.snapshot_costs.observe(key, op, value)
    signal(c, remaining_s=100.)
    original_budget = c.prewarm_plan('session', 'request')['lead_seconds']
    estimate = c.runtime_restore_forecast('session')
    assert estimate['remaining_s'] == 9.
    assert estimate['seconds'] == {'queue': 2., 'restore': 3., 'ready': 4.}
    assert estimate['samples'] == {'queue': 1, 'restore': 1, 'ready': 1}
    assert original_budget == 99.5
    c.snapshot_costs.observe(c.snapshot_cost_key('session', 'tool'), 'restore', 100.)
    c.policy = c.policy.model_copy(update={'snapshot_timing':
        c.policy.snapshot_timing.model_copy(update={'safety_margin_seconds': 10.})})
    assert c.runtime_restore_forecast('session') == estimate
    assert c.prewarm_plan('session', 'request')['lead_seconds'] > original_budget


def test_runtime_forecast_uses_configured_prior_and_declines_missing_or_resident():
    c = coordinator()
    waiting(c)
    assert c.runtime_restore_forecast('session') is None
    c._sessions['session'].runtime_lifecycle.resident = False
    estimate = c.runtime_restore_forecast('session')
    assert estimate['remaining_s'] == c.policy.snapshot_timing.initial_restore_seconds + c.policy.snapshot_timing.initial_queue_seconds
    assert set(estimate['samples'].values()) == {0}
    assert c.runtime_restore_forecast('missing') is None
    c.snapshot_costs = None
    assert c.runtime_restore_forecast('session') is None


def test_reclaim_accounts_for_pair_checkpoint_and_actual_restore_readiness():
    c = coordinator()
    waiting(c)
    signal(c, remaining_s=7)  # 2 checkpoint + 4 restore + .5 margin + 1 useful interval
    assert c.victim_for_restore('other') is None
    signal(c, remaining_s=9)
    victim = c.victim_for_restore('other')
    assert victim is not None
    c.release_victim(victim)
    c.set_eviction_eligible('session', True)
    key = c.snapshot_cost_key('session', 'tool')
    c.observe_restore_cost('session', 'tool', key, 3, 2)
    c.observe_restore_ready('session', 'tool', 4)
    signal(c, remaining_s=9)
    assert c.victim_for_restore('other') is None
    signal(c, remaining_s=20)
    assert c.victim_for_restore('other') is not None


def test_reclaim_ranks_useful_window_instead_of_raw_eta():
    c = coordinator()
    for sid in ('fast', 'slow'):
        waiting(c, sid)
        c._sessions[sid].lifecycle.template = sid
    c.snapshot_costs.observe(c.snapshot_cost_key('slow', 'tool'), 'restore', 15)
    signal(c, sid='fast', remaining_s=20)
    signal(c, sid='slow', remaining_s=25)
    assert c.victim_for_restore('other').session_id == 'fast'


def test_congestion_advances_restore_without_suppressing_idle_reclaim():
    c = coordinator()
    waiting(c)
    key = c.snapshot_cost_key('session', 'tool')
    c.observe_restore_cost('session', 'tool', key, 2, 60)
    decision = signal(c, remaining_s=9)
    assert decision['reclaim_threshold_seconds'] == 7.5
    victim = c.victim_for_restore('other')
    assert victim is not None
    c.release_victim(victim)
    for vm in (victim.lifecycle, victim.runtime_lifecycle):
        vm.resident = False
    signal(c, remaining_s=9)
    plan = c.prewarm_plan('session', 'request')
    assert plan['lead_seconds'] == 64.5
    assert plan['slack_seconds'] < 0
    c._waiters.append(object())
    assert plan['blocked'] is False
    assert c.prewarm_plan('session', 'request')['blocked']
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)


def test_resident_forecast_does_not_dispatch_or_prevent_later_restore():
    c = coordinator()
    waiting(c)
    state = c._sessions['session']
    assert not signal(c, remaining_s=.1)['should_prewarm']
    assert c.prewarm_plan('session', 'request') is None
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
    wait = state.model_waits['request']
    assert not wait.gpu_prewarm_started and not wait.gpu_prewarm_complete
    state.eviction_in_progress = True
    assert c.prewarm_plan('session', 'request')['blocked']
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
    state.eviction_in_progress = False
    state.lifecycle.resident = False
    assert signal(c, remaining_s=.1)['should_prewarm']
    # A missing role is work even when a test lifecycle reports no memory size.
    assert c.prewarm_plan('session', 'request')['estimates'][0]['role'] == 'tool'
    assert c.wait_for_gpu_prewarm('session', 'request', claim=True)


def test_claim_rechecks_residency_after_plan():
    c = coordinator()
    waiting(c)
    state = c._sessions['session']
    state.lifecycle.resident = False
    signal(c, remaining_s=.1)
    assert c.prewarm_plan('session', 'request') is not None
    state.lifecycle.resident = True
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
    assert not state.model_waits['request'].gpu_prewarm_complete


def test_prepared_resident_pair_keeps_completed_reservation_plan():
    c = coordinator()
    waiting(c)
    state = c._sessions['session']
    state.lifecycle.resident = False
    signal(c, remaining_s=.1)
    assert c.wait_for_gpu_prewarm('session', 'request', claim=True)
    state.lifecycle.resident = True
    c.complete_gpu_prewarm('session', 'request')
    assert c.prewarm_plan('session', 'request')['complete']
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)


def test_wait_reclaim_forecasts_prepare_without_extra_eviction_sweeps():
    policy = PolicySpec(name='wait-eta', admission='predicted', reclamation='snapshot_pause',
                        eviction='wait_aware_pressure', restore='reactive', gpu_prewarm='eta',
                        snapshot_timing=timing())
    c = PolicyCoordinator(policy, budget_mib=8192, emergency_free_mib=0,
                          operation_headroom_mib=0)
    waiting(c)
    assert not signal(c, remaining_s=30)['should_recheck_pressure']
    assert c.victim_for_restore('other') is not None
    state = c._sessions['session']
    state.eviction_in_progress = False
    state.lifecycle.resident = False
    decision = signal(c, remaining_s=.1)
    assert decision['should_prewarm']
    assert not decision['should_recheck_pressure']
    assert c.wait_for_gpu_prewarm('session', 'request', claim=True)
    assert c.gpu_signal_metrics()['pressure_rechecks'] == 0


def test_timer_can_claim_without_new_signal_but_never_after_expiry(monkeypatch):
    now = [100.]
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: now[0])
    c = coordinator()
    waiting(c)
    for vm in (c._sessions['session'].lifecycle, c._sessions['session'].runtime_lifecycle):
        vm.resident = False
        vm.configured_memory_bytes = 1024**3
    assert not signal(c, remaining_s=5, valid_for_s=3)['should_prewarm']
    assert c.prewarm_plan('session', 'request')['reservation_mib'] == 2048
    now[0] += 1
    assert c.prewarm_plan('session', 'request')['slack_seconds'] < 0
    assert c.wait_for_gpu_prewarm('session', 'request', claim=True)
    now[0] += 3
    assert c.prewarm_plan('session', 'request') is None
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)


def test_shared_runtime_is_excluded_and_real_demand_blocks_speculation():
    c = coordinator()
    waiting(c)
    c.protect_shared_runtime('session')
    c._sessions['session'].lifecycle.resident = False
    signal(c, remaining_s=2)
    assert c.prewarm_plan('session', 'request')['restore_seconds'] == 2
    c._waiters.append(object())
    assert c.prewarm_plan('session', 'request')['blocked']
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
    c._waiters.clear()
    c.complete_model_wait('session', 'request')
    assert c.prewarm_plan('session', 'request') is None


def plan(slack=-1, memory=1, complete=False):
    return dict(slack_seconds=slack, reservation_mib=memory, complete=complete, blocked=False)


def test_least_slack_and_residency_budget_survive_job_completion(monkeypatch):
    monkeypatch.setattr(PreparationQueue, '_run', lambda self: None)
    q = PreparationQueue(timing(max_concurrent_prewarms=1), emit=lambda event: None)
    started, release = Event(), Event()
    order = []
    def work(name):
        order.append(name)
        started.set()
        assert release.wait(2)
    try:
        q.submit(('early', 'r'), lambda: plan(-1, 4096), lambda: work('early'))
        q.submit(('urgent', 'r'), lambda: plan(-5, 4096), lambda: work('urgent'))
        q._dispatch()
        assert started.wait(1) and order == ['urgent']
        release.set()
        # Wait for the executor to publish completion, not for an arbitrary delay.
        with q._condition:
            assert q._condition.wait_for(lambda: not q._items['urgent', 'r'].active, timeout=2)
        q.submit(('urgent', 'r'), lambda: plan(complete=True), lambda: None)
        q._dispatch()
        assert order == ['urgent'] and q.metrics()['reserved_mib'] == 4096
        q.cancel(('urgent', 'r'))
        q._dispatch()
        with q._condition:
            assert q._condition.wait_for(lambda: not q._items['early', 'r'].active, timeout=2)
        assert order == ['urgent', 'early']
    finally:
        release.set()
        q.close()


def test_queue_operation_failure_is_session_scoped_and_falls_back_to_demand():
    events = []
    q = PreparationQueue(timing(poll_interval_seconds=.01), emit=events.append)
    called = Event()
    start = time.monotonic()
    valid = [True]
    def probe():
        return plan(.05 - (time.monotonic() - start)) if valid[0] else None
    def fail():
        valid[0] = False
        called.set()
        raise ValueError('real restore failed')
    try:
        q.submit(('s', 'r'), probe, fail)
        assert called.wait(2)
        with q._condition:
            assert q._condition.wait_for(
                lambda: q.metrics()['operation_failures'] == 1
                and not any(item.active for item in q._items.values()), timeout=1)
        # The arm-wide health check stays healthy.  The request will retry the
        # restore on the synchronous response/admission path.
        q.check()
        failures = [row for row in events if row['event'] == 'snapshot_preparation_failed']
        assert len(failures) == 1
        assert failures[0]['session_id'] == 's'
        assert failures[0]['request_id'] == 'r'
        assert failures[0]['phase'] == 'operation'
        assert failures[0]['fatal_to_arm'] is False
        assert failures[0]['fallback'] == 'on_demand_restore'
        assert 'ValueError: real restore failed' in failures[0]['traceback']
        q.submit(('s', 'expired'), lambda: None, lambda: pytest.fail('expired forecast ran'))
        q.cancel_session('s')
        assert q.metrics()['pending'] == 0
    finally:
        q.close()


def test_queue_dispatch_failure_keeps_cause_when_diagnostics_fail(monkeypatch):
    monkeypatch.setattr(PreparationQueue, '_run', lambda self: None)
    def broken_sink(event):
        raise OSError('event sink unavailable')
    q = PreparationQueue(timing(), emit=broken_sink)
    def broken_probe():
        raise ValueError('forecast failed')
    q.submit(('s', 'r'), broken_probe, lambda: None)
    try:
        # Exercise the real clock error path without a racing background thread.
        monkeypatch.undo()
        q._run()
        with pytest.raises(RuntimeError, match='snapshot preparation failed') as failure:
            q.check()
        assert isinstance(failure.value.__cause__, ValueError)
        assert str(failure.value.__cause__) == 'forecast failed'
    finally:
        q.close()


@pytest.mark.parametrize('admission_mode', ['idle_only', 'queued'])
def test_public_configuration_round_trip_and_invalid_combination(admission_mode):
    from test_unified_configuration import documents, compile_pair
    from experiment_fixtures import simulator_configuration
    baseline, workload = documents()
    baseline['inference'] = {'backend': 'serving_sim', 'configuration': simulator_configuration()}
    baseline['mechanisms']['idle_reclaim'] = {'policy': 'gpu', 'cost_aware': True}
    baseline['mechanisms']['restore'] = {'prewarm': 'eta', 'timing': timing(admission_mode=admission_mode).model_dump()}
    spec = compile_pair(baseline, workload)
    assert spec.policies[0].snapshot_cost_aware_reclaim
    assert spec.policies[0].snapshot_timing.initial_restore_seconds == 2
    assert spec.policies[0].snapshot_timing.admission_mode == admission_mode
    baseline['mechanisms']['idle_reclaim']['policy'] = 'wait'
    with pytest.raises(ValueError, match='cost_aware requires GPU'):
        compile_pair(baseline, workload)


def test_actual_worker_uses_dynamic_queue_and_preserves_runtime_then_tool():
    from test_serving_sim_gateway import worker_prewarm_environment
    from test_gpu_policy import forecast
    env, restored, events, executor = worker_prewarm_environment(timing=timing(poll_interval_seconds=.01))
    try:
        env['on_model_signal']({'session_id': 'session', 'request_id': 'request', **forecast()})
        with executor.preparation._condition:
            assert executor.preparation._condition.wait_for(
                lambda: env['coordinator']._sessions['session'].model_waits['request'].gpu_prewarm_complete,
                timeout=2)
        executor.check()
        assert restored == ['runtime', 'tool']
        assert any(row['event'] == 'snapshot_preparation_dispatch' for row in events)
    finally:
        executor.close()


@pytest.mark.parametrize('stopping', [False, True])
def test_queued_worker_waits_for_real_admission_before_native_restore(stopping):
    """A forecast joins the existing queue; it neither skips older restores nor
    allocates a VM before capacity is available. Exercise actual worker callbacks
    and the real admission ledger, with only the native VM boundary replaced.
    """
    from concurrent.futures import ThreadPoolExecutor
    from test_serving_sim_gateway import worker_prewarm_environment
    from test_gpu_policy import forecast

    env, restored, events, executor = worker_prewarm_environment(
        timing=timing(admission_mode='queued', poll_interval_seconds=.01))
    c = env['coordinator']
    for vm in (env['runtime_lifecycle'], env['lifecycle']):
        vm.configured_memory_bytes = 4 * 1024**2
    c.acquire('occupied', 32, 2, wait_class='restore')
    older_joined, prewarm_joined, older_granted = Event(), Event(), Event()
    original_head = c._admission_head_locked

    def observe_head(*args, **kwargs):
        ids = {r.session_id for r in c._waiter_requests.values()}
        if 'older' in ids:
            older_joined.set()
        if 'session' in ids:
            prewarm_joined.set()
        return original_head(*args, **kwargs)

    c._admission_head_locked = observe_head

    def older_demand():
        c.acquire('older', 4, 3, wait_class='restore')
        older_granted.set()
        c.release('older', 4, wait_class='restore')

    def restore(_arm, sid, vm, coordinator, _events, *, role, speculative):
        def native():
            assert older_granted.is_set()
            assert (sid, 'restore') in coordinator.demand.claims
            restored.append(role)
            vm.resident = True
            return .001
        assert speculative
        coordinator.restore(sid, 4, native, 3, speculative=speculative)

    env['self']._restore_with_one_victim = restore
    held = True
    with ThreadPoolExecutor(1) as pool:
        prior = pool.submit(older_demand)
        try:
            assert older_joined.wait(2)
            env['on_model_signal']({'session_id': 'session', 'request_id': 'request', **forecast()})
            assert prewarm_joined.wait(2)
            assert restored == []
            assert set(c.demand.claims) == {('occupied', 'restore')}
            assert executor.preparation.metrics()['reserved_mib'] == 8
            # Real demand consumes this request while its committed preparation
            # is queued. Cancellation must not release the speculative budget
            # early or start a second restore; the same in-flight work drains.
            executor.preparation.cancel(('session', 'request'))
            c.complete_model_wait('session', 'request')
            assert executor.preparation.metrics()['reserved_mib'] == 8
            if stopping:
                env['prewarm_stopping'].set()
                with executor.preparation._condition:
                    assert executor.preparation._condition.wait_for(
                        lambda: not executor.preparation._items, timeout=2)
                assert restored == []
                assert all(r.session_id != 'session' for r in c._waiter_requests.values())
                assert set(c.demand.claims) == {('occupied', 'restore')}
                assert any(e['event'] == 'snapshot_preparation_cancelled' for e in events)
            c.release('occupied', 32, wait_class='restore')
            held = False
            prior.result(timeout=2)
            with executor.preparation._condition:
                assert executor.preparation._condition.wait_for(
                    lambda: not executor.preparation._items, timeout=2)
            executor.check()
            assert restored == ([] if stopping else ['runtime', 'tool'])
            assert not c.demand.claims and not c._waiters
            assert executor.preparation.metrics()['reserved_mib'] == 0
            assert any(e.get('admission_mode') == 'queued'
                       and e['event'] == 'snapshot_preparation_dispatch' for e in events)
        finally:
            if held:
                c.release('occupied', 32, wait_class='restore')
            executor.close()


def test_queued_mode_still_rejects_expired_forecast_and_lifecycle_transition(monkeypatch):
    now = [100.]
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: now[0])
    c = coordinator()
    c.policy = c.policy.model_copy(update={'snapshot_timing': timing(admission_mode='queued')})
    waiting(c)
    c._sessions['session'].lifecycle.resident = False
    c._waiters.append(object())
    signal(c, remaining_s=1, valid_for_s=2)
    assert not c.prewarm_plan('session', 'request')['blocked']
    c._sessions['session'].eviction_in_progress = True
    assert c.prewarm_plan('session', 'request')['blocked']
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
    c._sessions['session'].eviction_in_progress = False
    now[0] += 3
    assert c.prewarm_plan('session', 'request') is None
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
