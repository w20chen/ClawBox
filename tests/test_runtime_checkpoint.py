from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time

import pytest

from clawbox.experiments.policy import PolicyCoordinator
from clawbox.experiments.spec import PolicySpec, SnapshotTimingSpec
from test_gpu_policy import signal


class VM:
    resident = True
    configured_memory_bytes = 1024 * 1024
    def __init__(self, action=lambda: None):
        self.action = action
        self.pauses = 0
    def checkpoint_and_evict(self, **kwargs):
        self.action()
        self.pauses += 1
        self.resident = False
        return .1


def setup(mode, tool=None):
    p = PolicySpec(name='revalidate', admission='predicted', reclamation='snapshot_pause',
        eviction='wait_aware_pressure', restore='reactive', runtime_checkpoint=mode,
        snapshot_timing=(SnapshotTimingSpec(initial_checkpoint_seconds=1,
            initial_restore_seconds=1, prewarm_memory_budget_mib=4096)
            if mode == 'amortized' else None))
    c = PolicyCoordinator(p, budget_mib=8192, emergency_free_mib=0, operation_headroom_mib=0)
    c.register('session', tool or VM())
    c.register_runtime('session', VM())
    c.begin_model_wait('session', 'request')
    return c


@pytest.mark.parametrize('mode,expected', [('always', 1), ('response_pending', 0), ('amortized', 0)])
def test_response_during_tool_checkpoint_preserves_fence_and_skips_only_runtime(mode, expected):
    entered, finish_tool, delivered = Event(), Event(), Event()
    def tool_checkpoint():
        entered.set()
        assert finish_tool.wait(3)
    c = setup(mode, VM(tool_checkpoint))
    runtime_fences = []
    state = c._sessions['session']
    state.runtime_before_pause = lambda: runtime_fences.append(True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        paused = pool.submit(c.evict_one_for_watermark)
        assert entered.wait(1)
        def respond():
            c.complete_model_wait('session', 'request')
            delivered.set()
        response = pool.submit(respond)
        deadline = time.monotonic()+1
        while not state.response_ready and time.monotonic()<deadline:
            time.sleep(.001)
        assert state.response_ready
        assert not delivered.is_set()
        finish_tool.set()
        assert paused.result(timeout=2)
        response.result(timeout=2)
    assert state.lifecycle.pauses == 1
    assert state.runtime_lifecycle.pauses == expected
    assert len(runtime_fences) == expected
    assert c.pause_count == 1+expected
    assert not state.eviction_in_progress


@pytest.mark.parametrize('remaining,expected,reason', [
    (1, 0, 'insufficient_residency_window'),
    (20, 1, 'response_pending'),
    (None, 1, 'forecast_unavailable'),
])
def test_runtime_gate_keeps_tool_reclaim_and_ignores_admission_queue(remaining, expected, reason):
    c = setup('amortized')
    signal(c, remaining_s=remaining)
    key = c.snapshot_cost_key('session', 'runtime')
    c.snapshot_costs.observe(key, 'queue', 1000)
    assert c.evict_one_for_watermark()
    state = c._sessions['session']
    assert state.lifecycle.pauses == 1
    assert state.runtime_lifecycle.pauses == expected
    assert state.runtime_checkpoint_decision['reason'] == reason
    assert state.runtime_checkpoint_decision['threshold_seconds'] == 3.5


def test_expired_forecast_does_not_prevent_runtime_reclaim():
    c = setup('amortized')
    signal(c, remaining_s=1)
    c._sessions['session'].model_waits['request'].gpu_response_observed_monotonic_s -= 10
    assert c.evict_one_for_watermark()
    assert c._sessions['session'].runtime_lifecycle.pauses == 1


@pytest.mark.parametrize('remaining,expected', [(None, False), (8, False), (20, True)])
def test_runtime_can_require_a_window_before_pair_preparation(remaining, expected):
    c = setup('amortized')
    timing = c.policy.snapshot_timing.model_copy(update={'runtime_respect_prewarm': True})
    c.policy = c.policy.model_copy(update={'gpu_prewarm': 'eta', 'snapshot_timing': timing})
    for role in ('tool', 'runtime'):
        c.snapshot_costs.observe(c.snapshot_cost_key('session', role), 'queue', 3.)
    signal(c, remaining_s=remaining)
    decision = c._runtime_checkpoint_decision_locked(c._sessions['session'])
    assert decision['checkpoint'] is expected
    assert decision['threshold_seconds'] == 10.5


@pytest.mark.parametrize('respect,expected', [(True, 0), (False, 1)])
@pytest.mark.parametrize('revised', [8., None])
def test_runtime_rechecks_forecast_after_tool_pause(respect, expected, revised):
    coordinator = setup('amortized')
    timing = coordinator.policy.snapshot_timing.model_copy(update={'runtime_respect_prewarm': respect})
    coordinator.policy = coordinator.policy.model_copy(update={'gpu_prewarm': 'eta', 'snapshot_timing': timing})
    for role in ('tool', 'runtime'):
        coordinator.snapshot_costs.observe(coordinator.snapshot_cost_key('session', role), 'queue', 3.)
    state = coordinator._sessions['session']
    signal(coordinator, remaining_s=30.)
    state.lifecycle.action = lambda: signal(coordinator, remaining_s=revised)
    assert coordinator.evict_one_for_watermark()
    assert state.runtime_lifecycle.pauses == expected
    assert state.runtime_checkpoint_decision['threshold_seconds'] == (10.5 if respect else 3.5)


def test_restore_interleaving_preserves_tool_progress_and_prospective_charges():
    from clawbox.experiments.policy import AdmissionRequest
    c = setup('amortized')
    for name in ('a', 'b', 'c'):
        c._waiters.append(name)
        c._waiter_requests[name] = AdmissionRequest(name, 1024**2, 'tool_admission', False)
        c._progress_waiters.add(name)
    assert c._restore_position(c._waiters) == 3
    timing = c.policy.snapshot_timing.model_copy(update={'interleave_restores': True})
    c.policy = c.policy.model_copy(update={'snapshot_timing': timing})
    assert c._restore_position(c._waiters) == 1
    assert c.restore_queue_observation('session', 2)['progress_prefix_local_bytes'] == 3*1024**2
    for name in ('r1', 'r2'):
        c._waiters.insert(c._restore_position(c._waiters), name)
        c._waiter_requests[name] = AdmissionRequest(name, 1024**2, 'restore', False)
        c._progress_waiters.add(name)
    assert tuple(c._waiters) == ('a', 'r1', 'b', 'r2', 'c')
    assert c._restore_position(c._waiters) == 5


@pytest.mark.parametrize('enabled,speculative,used,allowed', [
    (False, False, 480, False),
    (True, True, 480, False),
    (True, False, 480, True),
    (True, False, 497, True),
    (True, False, 498, False),
])
def test_demand_restore_headroom_budget(enabled, speculative, used, allowed):
    from clawbox.experiments.policy import AdmissionTimeout, MIB
    policy = setup('amortized').policy
    timing = policy.snapshot_timing.model_copy(update={'demand_restore_headroom': enabled})
    c = PolicyCoordinator(policy.model_copy(update={'snapshot_timing': timing}),
        budget_mib=480, progress_budget_mib=500, emergency_free_mib=1,
        operation_headroom_mib=0, physical_sample=lambda: (used*MIB, 16*MIB))
    details = {}
    def restore():
        return c.restore('session', 3, lambda: .1, .01,
                         speculative=speculative, admission_info=details)
    if allowed:
        assert restore()[0] == .1
        assert details['effective_budget_bytes'] == 500*MIB
        assert details['checked_charge_bytes'] == (used+3)*MIB
    else:
        with pytest.raises(AdmissionTimeout):
            restore()
    with pytest.raises(AdmissionTimeout):
        c.acquire('new', 1, .01, wait_class='create')
    assert not c.demand.claims
    assert not c._waiters


def test_queued_prewarm_yields_then_reuses_demand_reserve_after_response():
    from clawbox.experiments.policy import MIB
    policy = setup('amortized').policy
    assert policy.snapshot_timing.demand_restore_headroom is True
    c = PolicyCoordinator(policy,
        budget_mib=480, progress_budget_mib=500, emergency_free_mib=1,
        operation_headroom_mib=0, physical_sample=lambda: (480*MIB, 16*MIB))
    c.register('session', VM())
    c.begin_model_wait('session', 'request')
    details = {'speculative': True}
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(c.restore, 'session', 3, lambda: .1, 3,
                              speculative=True, admission_info=details)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with c._condition:
                if 'configured_memory_budget' in next(iter(c._waiter_blockers.values()), ()):
                    ticket, = c._waiters
                    break
            time.sleep(.005)
        else:
            pytest.fail('prewarm never reached ordinary memory limit')
        assert c.restore('other', 3, lambda: .1, .5)[0] == .1
        assert not pending.done()
        with c._condition:
            assert list(c._waiters) == [ticket]
        c.complete_model_wait('session', 'request')
        assert pending.result(timeout=1)[0] == .1
    assert details['promoted_on_response'] and not details['speculative']
    assert details['effective_budget_bytes'] == 500*MIB
    assert details['checked_charge_bytes'] == 483*MIB
    assert not c.demand.claims and not c._waiters


@pytest.mark.parametrize('other,expected', [(6, True), (25, False)])
def test_restore_counts_pending_growth_before_crossing_normal_budget(other, expected):
    from clawbox.experiments.policy import AdmissionTimeout, MIB
    policy = setup('amortized').policy
    timing = policy.snapshot_timing.model_copy(update={'demand_restore_headroom': True})
    c = PolicyCoordinator(policy.model_copy(update={'snapshot_timing': timing}),
        budget_mib=480, progress_budget_mib=500, emergency_free_mib=1,
        operation_headroom_mib=0, physical_sample=lambda: (472*MIB, 28*MIB))
    # Existing claims may overlap restore even while physical usage is below 480.
    c.acquire('other', 6, .1)
    if other > 6:
        with c._condition:
            c.demand.add(('external', 'restore'), scope=c.demand_scope,
                         amount=(other-6)*MIB, local_amount=(other-6)*MIB)
    with pytest.raises(AdmissionTimeout):
        c.restore('eta', 4, lambda: .1, .01, speculative=True)
    details = {}
    if expected:
        c.restore('needed', 4, lambda: .1, .1, admission_info=details)
    else:
        with pytest.raises(AdmissionTimeout):
            c.restore('needed', 4, lambda: .1, .01, admission_info=details)
    assert details['checked_request_bytes'] == 4*MIB
    assert details['pending_upper_bound'] == expected
    assert details['checked_charge_bytes'] == (472+other+4)*MIB
    assert details['effective_budget_bytes'] == 500*MIB


def test_demand_can_use_reserve_behind_blocked_tool_without_spending_its_claim():
    from clawbox.experiments.policy import AdmissionTimeout, MIB
    policy = setup('amortized').policy
    used = [450]
    c = PolicyCoordinator(policy, budget_mib=480, progress_budget_mib=500,
        emergency_free_mib=1, operation_headroom_mib=1,
        physical_sample=lambda: (used[0]*MIB, (500-used[0])*MIB))
    c.acquire('active', 2, .1)
    used[0] = 494
    with ThreadPoolExecutor(1) as pool:
        tool = pool.submit(c.acquire, 'waiting', 5, 2)
        try:
            deadline = time.monotonic()+1
            while not c.queue_snapshot()['admission_queue_last_blockers'].get('configured_memory_budget'):
                assert time.monotonic() < deadline
                time.sleep(.002)
            assert c.restore_queue_observation('eta', 3)['blocked']
            assert not c.restore_queue_observation('actual', 3, speculative=False)['blocked']
            with pytest.raises(AdmissionTimeout):
                c.restore('eta', 3, lambda: pytest.fail('unexpected prewarm'), .01, speculative=True)
            with pytest.raises(AdmissionTimeout):
                c.restore('large', 4, lambda: pytest.fail('exceeded HARD'), .01)
            info = {}
            assert c.restore('actual', 3, lambda: .1, .2, admission_info=info)[0] == .1
            assert info['checked_charge_bytes'] == 500*MIB
            assert not tool.done()
        finally:
            used[0] = 450
            c.release('active', 2)
        tool.result(timeout=1)
    c.release('waiting', 5)
    assert not c._waiters and not c.demand.claims


def test_smaller_demand_bypasses_memory_blocked_restore_with_a_bound():
    from clawbox.experiments.policy import AdmissionTimeout, MIB
    used = [497]
    c = PolicyCoordinator(setup('amortized').policy, budget_mib=480, progress_budget_mib=500,
        emergency_free_mib=1, operation_headroom_mib=1,
        physical_sample=lambda: (used[0]*MIB, (500-used[0])*MIB))
    with ThreadPoolExecutor(1) as pool:
        large = pool.submit(c.restore, 'big', 3, lambda: .1, 3)
        try:
            deadline = time.monotonic()+1
            while not c.queue_snapshot()['admission_queue_last_blockers'].get('configured_memory_budget'):
                assert time.monotonic() < deadline
                time.sleep(.002)
            assert c.restore_queue_observation('eta', 1)['blocked']
            assert c.restore_queue_observation('same-size', 3, speculative=False)['blocked']
            for i in range(2):
                assert not c.restore_queue_observation('small', 1, speculative=False)['blocked']
                info = {}
                c.restore('small', 1, lambda: .1, .3, admission_info=info)
                assert info['bypassed_restore_bytes'] == 3*MIB
                assert info['started_monotonic_s'] <= info['queued_monotonic_s'] <= info['granted_monotonic_s']
            with pytest.raises(AdmissionTimeout):
                c.restore('small', 1, lambda: pytest.fail('unbounded overtaking'), .03)
            assert not large.done()
        finally:
            used[0] = 450
            with c._condition:
                c._signal_admission_waiters_locked()
        assert large.result(timeout=1)[0] == .1
    assert not c._waiters and not c.demand.claims


def test_public_field_compiles_and_invalid_mode_fails():
    from test_unified_configuration import documents, compile_pair
    from experiment_fixtures import simulator_configuration
    baseline, workload = documents()
    baseline['inference'] = {'backend':'serving_sim', 'configuration':simulator_configuration()}
    baseline['mechanisms']['idle_reclaim'] = {'policy':'wait', 'scope':'agent_and_tool', 'runtime_checkpoint':'amortized'}
    baseline['mechanisms']['restore'] = {'timing':setup('amortized').policy.snapshot_timing.model_dump()}
    spec = compile_pair(baseline, workload)
    assert spec.policies[0].runtime_checkpoint == 'amortized'
    assert spec.policies[0].consumes_gpu_signals
    baseline['mechanisms']['restore']['timing'] = None
    with pytest.raises(ValueError, match='requires restore.timing'):
        compile_pair(baseline, workload)


@pytest.mark.parametrize("kind", ["create", "restore"])
def test_demand_passes_ordinary_work_only_with_live_budget(kind):
    from clawbox.experiments.policy import AdmissionRequest, AdmissionTimeout, MIB
    used = [470]
    c = PolicyCoordinator(setup('amortized').policy, budget_mib=480, progress_budget_mib=500,
                          emergency_free_mib=1, operation_headroom_mib=1,
                          physical_sample=lambda: (used[0]*MIB, 20*MIB))
    ticket = object()
    c._waiters.append(ticket)
    c._waiter_events[ticket] = Event()
    c._waiter_requests[ticket] = AdmissionRequest('old', 4*MIB, kind, False,
                                                    speculative=kind == 'restore')
    if kind == 'restore':
        c._progress_waiters.add(ticket)
    assert c.restore_queue_observation('eta', 3)['blocked']
    assert not c.restore_queue_observation('actual', 3, speculative=False)['blocked']
    for i in range(2):
        details = {}
        c.restore('actual', 3, lambda: .1, .1, admission_info=details)
        assert details['bypassed_class'] == kind
        assert c._waiter_requests[ticket].demand_bypasses == i + 1
    with pytest.raises(AdmissionTimeout):
        c.restore('actual', 3, lambda: pytest.fail('unbounded priority'), .02)
    assert list(c._waiters) == [ticket] and not c.demand.claims


def test_restore_wakes_controller_and_rechecks_before_borrow():
    from clawbox.experiments.policy import MIB
    from clawbox.experiments.admission import DemandLedger
    used = [498]
    c = PolicyCoordinator(setup('amortized').policy, budget_mib=480, progress_budget_mib=500,
                          demand_ledger=DemandLedger(sample=lambda: (700*MIB, 200*MIB), capacity=1000*MIB),
                          emergency_free_mib=1, operation_headroom_mib=1,
                          physical_sample=lambda: (used[0]*MIB, 20*MIB))
    c.restore_pressure_event = Event()
    c.relieve_pressure = lambda **kw: pytest.fail('must not run rebind on waiter')
    info = {}
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(c.restore, 'urgent', 3, lambda: .25, 2, admission_info=info)
        assert c.restore_pressure_event.wait(1)
        assert c.blocked_restore() == 'urgent'
        assert not result.done()
        used[0] = 492
        assert c.blocked_restore() is None
        assert result.result(timeout=1)[0] == .25
    assert info['pressure_attempts'] == 0 and not c.demand.claims


@pytest.mark.parametrize('tool_predecessor', [False, True])
@pytest.mark.parametrize('speculative', [False, True])
def test_restore_free_floor_deficit_is_reclaimed_without_skipping_fifo(tool_predecessor, speculative):
    from clawbox.experiments.policy import AdmissionRequest, MIB
    from clawbox.experiments.admission import DemandLedger
    available = [2]
    c = PolicyCoordinator(setup('amortized').policy, budget_mib=480, progress_budget_mib=500,
                          demand_ledger=DemandLedger(sample=lambda: (700*MIB, 200*MIB), capacity=1000*MIB),
                          emergency_free_mib=4, operation_headroom_mib=1,
                          physical_sample=lambda: (100*MIB, available[0]*MIB))
    head = object()
    if tool_predecessor:
        c._waiters.append(head)
        c._waiter_requests[head] = AdmissionRequest('older-tool', 8*MIB, 'tool_admission', False)
        c._waiter_events[head] = Event()
        c._waiter_blockers[head] = ('emergency_free_memory',)
        c._progress_waiters.add(head)
    c.restore_pressure_event = Event()
    if speculative:
        c.register('urgent', VM())
        c.begin_model_wait('urgent', 'request')
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(c.restore, 'urgent', 3, lambda: .25, 3,
                             speculative=speculative)
        try:
            if speculative:
                deadline = time.monotonic() + 1
                blocked = False
                while time.monotonic() < deadline:
                    with c._condition:
                        blocked = any(
                            r.session_id == 'urgent' and ticket in c._waiter_blockers
                            for ticket, r in c._waiter_requests.items())
                    if blocked:
                        break
                    time.sleep(.005)
                assert blocked, 'prewarm did not reach admission pressure'
                assert not c.restore_pressure_event.is_set()
                c.complete_model_wait('urgent', 'request')
            assert c.restore_pressure_event.wait(1)
            info = {}
            assert c.blocked_restore(info) == 'urgent'
            assert info['gap_bytes'] == 2*MIB
            assert not result.done() and not c.demand.claims
            if tool_predecessor:
                assert c._waiters[0] is head
            available[0] = 20
            assert c.blocked_restore() is None
        finally:
            available[0] = 20
            with c._condition:
                if tool_predecessor:
                    c._waiters.remove(head)
                    c._waiter_requests.pop(head)
                    c._waiter_blockers.pop(head)
                    c._waiter_events.pop(head)
                    c._progress_waiters.remove(head)
                c._signal_admission_waiters_locked()
        assert result.result(timeout=1)[0] == .25
    assert not c.demand.claims


@pytest.mark.parametrize('speculative,global_pressure', [(True, False), (False, True)])
def test_restore_local_reclaim_does_not_treat_prewarm_or_global_pressure_as_local(speculative, global_pressure):
    from clawbox.experiments.policy import AdmissionRequest, MIB
    from clawbox.experiments.admission import DemandLedger
    c = PolicyCoordinator(setup('amortized').policy, budget_mib=480, progress_budget_mib=500,
                          demand_ledger=DemandLedger(
                              sample=lambda: ((999 if global_pressure else 700)*MIB, 200*MIB),
                              capacity=1000*MIB),
                          emergency_free_mib=4, operation_headroom_mib=1,
                          physical_sample=lambda: (100*MIB, 2*MIB))
    ticket = object()
    c._waiters.append(ticket)
    c._waiter_requests[ticket] = AdmissionRequest('waiting', 3*MIB, 'restore', False,
                                                 speculative=speculative)
    c._waiter_events[ticket] = Event()
    assert c.blocked_restore({}) is None
    assert list(c._waiters) == [ticket] and not c.demand.claims


def test_tool_release_wakes_other_waiters_while_pair_is_still_fenced():
    c = setup('always')
    state = c._sessions['session']
    notified = Event()
    c.memory_released = notified.set
    def runtime_checkpoint():
        assert notified.is_set() and state.eviction_in_progress
        assert not state.lifecycle.resident
    state.runtime_lifecycle.action = runtime_checkpoint
    assert c.evict_one_for_watermark()
    assert not state.eviction_in_progress
