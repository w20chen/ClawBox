from threading import Event
import time

import pytest

from clawbox.experiments.policy import AdmissionRequest, AdmissionTimeout, MIB, PolicyCoordinator
from clawbox.experiments.snapshot_timing import PreparationQueue, SnapshotCostModel
from clawbox.experiments.spec import PolicySpec, SnapshotTimingSpec
from test_gpu_policy import Lifecycle, signal, waiting


def timing(**kwargs):
    return SnapshotTimingSpec(initial_checkpoint_seconds=1, initial_restore_seconds=2,
                              prewarm_memory_budget_mib=4096, **kwargs)


def coordinator(*, gpu_prewarm='eta', snapshot_timing=None, **kwargs):
    policy = PolicySpec(name='adaptive', admission='predicted', reclamation='snapshot_pause',
                        eviction='gpu_aware_pressure', restore='reactive', gpu_prewarm=gpu_prewarm,
                        snapshot_cost_aware_reclaim=True, snapshot_timing=snapshot_timing or timing(), **kwargs)
    return PolicyCoordinator(policy, budget_mib=8192, emergency_free_mib=0, operation_headroom_mib=0)


def test_incremental_price_follows_serviced_generation_and_shares_sparse_templates():
    c = coordinator()
    for sid in ('a', 'b'):
        waiting(c, sid)
        vm = c._sessions[sid].lifecycle
        vm.template = sid
        vm.uses_encoded_storage = True
        vm._generation = 0
    a = c._sessions['a'].lifecycle
    first = c.snapshot_cost_key('a', 'tool', next_save=True)
    a._generation = 1
    a.resident = False
    assert c.snapshot_cost_key('a', 'tool') == first
    c.snapshot_costs.observe(first, 'checkpoint', .7)
    c.snapshot_costs.observe(first, 'restore', .6)
    c.snapshot_costs.observe(first, 'queue', .1)
    assert c._snapshot_budget(c._sessions['a'])['restore_seconds'] == .6
    a.resident = True
    repeat = c.snapshot_cost_key('a', 'tool', next_save=True)
    assert repeat != first
    assert c.snapshot_costs.estimate(repeat, 'queue') == (.1, 1)
    assert c.snapshot_costs.estimate(repeat, 'checkpoint') == (1., 0)
    a._generation = 2
    a.resident = False
    assert c.snapshot_cost_key('a', 'tool') == repeat
    c.snapshot_costs.observe(repeat, 'restore', 1.5)
    assert c._snapshot_budget(c._sessions['a'])['restore_seconds'] == 1.5
    assert c.snapshot_cost_key('b', 'tool', next_save=True) == first
    assert c.snapshot_costs.reclaim_costs(first) == (.7, .6, .1)
    assert c.snapshot_cost_key('a', 'tool', tier='warm') != repeat
    assert c.snapshot_cost_key('a', 'runtime') != first
    a.uses_encoded_storage = False
    assert c.snapshot_cost_key('a', 'tool')[1] == 'a'


def return_coordinator(*, margin=256, mode='pressure', startup=128):
    policy = coordinator(snapshot_timing=timing(prewarm_forecast=mode)).policy
    return PolicyCoordinator(policy, budget_mib=8192, emergency_free_mib=0,
                             startup_headroom_mib=startup, operation_headroom_mib=0,
                             restore_growth_margin_mib=margin)


def test_only_swapped_roles_are_priced_on_new_starts(monkeypatch):
    now = [100.]
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: now[0])
    c = return_coordinator()
    create = AdmissionRequest('new', 64*MIB, 'create', False, total_bytes=128*MIB)
    assert c._request_charges(create) == (64*MIB, 128*MIB)
    waiting(c, 'resident')
    signal(c, sid='resident')
    waiting(c, 'near')
    waiting(c, 'far')
    signal(c, sid='near', remaining_s=15., remaining_p25_s=3.)
    signal(c, sid='far', remaining_s=12.)
    assert c._request_charges(create) == (192*MIB, 256*MIB)
    near, far = c._sessions['near'], c._sessions['far']
    near.lifecycle.resident = far.lifecycle.resident = far.runtime_lifecycle.resident = False
    near.lifecycle.checkpoint_charge_bytes = 100*MIB
    far.lifecycle.checkpoint_charge_bytes = 700*MIB
    far.runtime_lifecycle.checkpoint_charge_bytes = 300*MIB
    c.release_victim(far)
    # A 3 s Tool and a 6 s pair horizon. At 12 s the pair can wait two cycles.
    assert c._request_charges(create) == ((64+128+100)*MIB, (128+128+100)*MIB)
    assert c.queue_snapshot()['last_create_return_headroom_bytes'] == 100*MIB
    now[0] += .2
    signal(c, sid='far', remaining_s=9.)
    assert c.creation_headroom('new') == (128*MIB, 600*MIB)
    # A measured 3 s Tool queue extends the pair cycle to 9 s.
    c.snapshot_costs.observe(c.snapshot_cost_key('far', 'tool'), 'queue', 3.)
    now[0] += .2
    assert c.creation_headroom('new') == (128*MIB, 1100*MIB)
    for kind in ('restore', 'tool_admission'):
        request = AdmissionRequest('near', 64*MIB, kind, False)
        assert c._request_charges(request) == (64*MIB, 64*MIB)
    c.complete_model_wait('near', 'request')
    now[0] += 3.
    # A delivered response and a stale forecast both need prompt restore.
    assert c._request_charges(create) == (1292*MIB, 1356*MIB)
    c.unregister('near')
    c.unregister('far')
    assert c._request_charges(create) == (192*MIB, 256*MIB)
    assert not c.demand.claims


def test_return_allowance_counts_shared_tool_once_until_restore(monkeypatch):
    now = [100.]
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: now[0])
    c = return_coordinator()
    waiting(c, 'resident')
    waiting(c)
    c.begin_model_wait('session', 'other')
    signal(c, remaining_s=60.)
    signal(c, rid='other', remaining_s=1.)
    c._sessions['session'].lifecycle.resident = False
    create = AdmissionRequest('new', 64*MIB, 'create', False)
    assert c._request_charges(create)[0] == (64+128+256)*MIB
    c.complete_model_wait('session', 'other')
    now[0] += .2
    assert c._request_charges(create)[0] == (64+128+256)*MIB
    c._sessions['session'].lifecycle.resident = True
    now[0] += .2
    assert c._request_charges(create)[0] == (64+128)*MIB


def test_return_allowance_leaves_capacity_for_real_progress():
    c = return_coordinator()
    waiting(c, 'resident')
    waiting(c)
    c._sessions['session'].lifecycle.resident = False
    c._sessions['session'].runtime_lifecycle.resident = False
    signal(c)
    with pytest.raises(AdmissionTimeout):
        c.materialize('new', 7800, lambda: pytest.fail('return space consumed'), 0)
    for kind in ('restore', 'tool_admission'):
        c.acquire('session', 7800, 0, wait_class=kind)
        c.release('session', 7800, wait_class=kind)
    c.unregister('session')
    c.materialize('new', 7800, lambda: .01, 0)
    assert not c.demand.claims


@pytest.mark.parametrize('opts,expected', [
    ({'margin': None}, 128), ({'mode': 'median'}, 128),
    ({'startup': 0}, 0), ({'margin': 2048}, 128+4096),
])
def test_return_allowance_cap_and_disabled_paths(opts, expected):
    c = return_coordinator(**opts)
    waiting(c, 'resident')
    for i in ('a', 'b'):
        waiting(c, i)
        c._sessions[i].lifecycle.resident = False
        signal(c, sid=i)
    create = AdmissionRequest('new', 64*MIB, 'create', False)
    assert c._request_charges(create)[0] == (64+expected)*MIB


def test_restore_claim_and_fault_in_are_charged_once_per_role(monkeypatch):
    now = [10.]
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: now[0])
    c = return_coordinator()
    waiting(c, 'resident')
    waiting(c)
    state = c._sessions['session']
    tool, runtime = state.lifecycle, state.runtime_lifecycle
    tool.resident = runtime.resident = False
    tool.configured_memory_bytes = 1024*MIB
    tool.checkpoint_charge_bytes = 800*MIB
    runtime.checkpoint_charge_bytes = 250*MIB
    reads = []
    def sample():
        assert not c._condition._is_owned()
        reads.append(1)
        return 400*MIB
    tool.charge_sample = sample
    assert c.creation_headroom('new') == (128*MIB, 1050*MIB)
    c.acquire('session', 1024, 0, wait_class='restore', admission_info={'role': 'tool'})
    assert c.creation_headroom('new') == (128*MIB, 250*MIB)
    assert c.demand.pending() == 1024*MIB
    tool.resident = True
    c.release('session', 1024, wait_class='restore')
    c.observe_restore_cost('session', 'tool', c.snapshot_cost_key('session', 'tool'),
                           1., .1, restored_charge_bytes=300*MIB)
    assert c.creation_headroom('new') == (128*MIB, 750*MIB)
    c.observe_restore_ready('session', 'tool', .2)
    # Ready footprint + 256 MiB margin bounds the saved 800 MiB. The already
    # resident 400 MiB must not be counted a second time.
    assert c.creation_headroom('new') == (128*MIB, (256+250)*MIB)
    c.acquire('session', 32, 0)
    assert c.creation_headroom('new') == (128*MIB, (256+250-32)*MIB)
    c.release('session', 32)
    assert c.creation_headroom('new') == (128*MIB, (256+250)*MIB)
    now[0] += 1.25
    assert c.creation_headroom('new') == (128*MIB, (128+250)*MIB)
    now[0] += 1.25
    assert c.creation_headroom('new') == (128*MIB, 250*MIB)
    assert reads == [1]
    assert not state.recent_restores
    tool.resident = False
    c.release_victim(state)
    assert c.creation_headroom('new') == (128*MIB, (656+250)*MIB)
    c.acquire('session', 250, 0, wait_class='restore', admission_info={'role':'runtime'})
    assert c.creation_headroom('new') == (128*MIB, 656*MIB)
    # A failed Runtime restore remains swapped and must not lose its allowance.
    c.release('session', 250, wait_class='restore')
    assert c.creation_headroom('new') == (128*MIB, (656+250)*MIB)


def test_transient_nonresident_states_are_not_swapped():
    c = return_coordinator()
    waiting(c)
    tool = c._sessions['session'].lifecycle
    tool.resident = False
    for marker in ('new', 'creating', 'checkpointing', 'restoring', 'closed'):
        tool._state = marker
        c._return_refresh_at = 0
        assert c.creation_headroom('new') == (0, 0)


def test_observed_quantiles_replace_priors_and_do_not_cross_tiers():
    costs = SnapshotCostModel(timing(sample_window=3, quantile=.5))
    assert costs.estimate(('tool', 'cold'), 'restore') == (2, 0)
    for value in (100, 1, 4, 2):
        costs.observe(('tool', 'cold'), 'restore', value)
    assert costs.estimate(('tool', 'cold'), 'restore') == (2, 3)
    assert costs.estimate(('tool', 'warm'), 'restore') == (2, 0)
    with pytest.raises(ValueError):
        costs.observe(('tool', 'cold'), 'restore', float('nan'))


def test_only_queue_wait_is_shared_across_templates_codecs_and_tiers():
    spec = timing(initial_queue_seconds=25)
    costs = SnapshotCostModel(spec)
    first = ('tool', 'a', 3072, 'zstd', 'cold')
    other = ('tool', 'b', 3072, 'raw', 'warm')
    costs.observe(first, 'queue', 12.)
    costs.observe(first, 'restore', 7.)
    assert costs.estimate(other, 'queue') == (12., 1)
    assert costs.estimate(other, 'restore') == (2., 0)
    assert costs.estimate(('runtime', *other[1:]), 'queue') == (25., 0)
    assert costs.estimate(('tool', 'b', 8192, 'raw', 'warm'), 'queue') == (25., 0)
    assert SnapshotCostModel(spec).estimate(first, 'queue') == (25., 0)


def test_queue_and_runtime_windows_roll_on_every_observation():
    model = SnapshotCostModel(timing(sample_window=4))
    key = ('runtime', 'a', 1024, 'raw', 'cold')
    for value in (30., 1., 4., 2.):
        model.observe(key, 'queue', value)
        model.observe(key, 'runtime_total', value)
    assert model.queue_estimate(key) == (30., 4, 3.)
    assert model.runtime_eta(key, contended=True) == (4., 4)
    model.observe(key, 'queue', 3.)
    model.observe(key, 'runtime_total', 3.)
    assert model.queue_estimate(key) == (4., 4, 2.5)
    assert model.runtime_eta(key, contended=True) == (3., 4)
    assert model.runtime_eta(key, contended=False) == (2., 4)
    assert model.runtime_eta(key, contended=True, speculative=True) == (None, 0)


def test_victim_costs_track_shared_queue_and_tier_specific_service():
    model = SnapshotCostModel(timing(sample_window=3, quantile=.5))
    cold = ('tool', 'a', 3072, 'zstd', 'cold')
    warm = (*cold[:-1], 'warm')
    for seconds in (1., 8., 0., 3., 4.):
        for op in ('checkpoint', 'restore', 'ready', 'queue'):
            model.observe(cold, op, seconds)
            for key in (cold, warm):
                ck, resume, queue = model.reclaim_costs(key)
                assert ck == model.estimate(key, 'checkpoint')[0]
                assert resume == sum(model.estimate(key, name)[0] for name in ('restore', 'ready'))
                assert queue == model.queue_estimate(key)[0]


def test_prewarm_during_response_lock_wait_is_not_hidden():
    c = coordinator()
    waiting(c)
    wait = c._sessions['session'].model_waits['request']
    wait.prewarm_started_at = 4.
    wait.prewarm_ready_at = 7.
    wait.gpu_response_observed_monotonic_s = 6.
    wait.gpu_response_estimate_s = 2.
    outcome = c.complete_model_wait('session', 'request', response_at=5.)
    assert outcome['preparation_overlap_seconds'] == 1.
    assert outcome['prewarm_started'] and not outcome['prewarm_ready_before_response']
    assert outcome['ready_lead_seconds'] is outcome['last_forecast_error_seconds'] is None
    assert c.complete_model_wait('session', 'request', response_at=8.) == {}


def test_storage_and_reclaim_price_pair_once_and_expire_together(monkeypatch):
    c = coordinator(snapshot_next_use_residency=True)
    waiting(c)
    state = c._sessions['session']
    state.lifecycle.uses_tool_warm = True
    original = c._snapshot_budget
    calls = []

    def priced(state, *, reclaim=False):
        calls.append(reclaim)
        return original(state, reclaim=reclaim)

    monkeypatch.setattr(c, '_snapshot_budget', priced)
    result = signal(c, remaining_s=20.)
    assert result['reclaim_threshold_seconds'] == 7.5
    assert state.lifecycle.next_use[-1][0] is not None
    assert calls.count(True) == 1
    assert signal(c, remaining_s=20., signal_age_seconds=3.)['estimated_response_remaining_seconds'] is None
    assert state.lifecycle.next_use[-1][0] is None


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
    assert c._gpu_response_remaining(wait, time.monotonic()+3.) is None


@pytest.mark.parametrize('mode', ['median', 'p25', 'pressure'])
def test_forecast_only_changes_dispatch_not_victim_or_storage(monkeypatch, mode):
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: 100.)
    c = coordinator(snapshot_next_use_residency=True, snapshot_timing=timing(prewarm_forecast=mode))
    waiting(c)
    vm = c._sessions['session'].lifecycle
    vm.uses_tool_warm = True
    c.set_new_session_admission_blocked(True)
    signal(c, remaining_s=15., remaining_p25_s=.2)
    assert vm.next_use[-1][0] == 110.5
    victim = c.victim_for_restore('other')
    assert victim is not None
    c.release_victim(victim)
    vm.resident = False
    assert c.wait_for_gpu_prewarm('session', 'request', claim=True) == (mode == 'p25')


def pressure_coordinator(**options):
    c = coordinator(snapshot_timing=timing(**options))
    waiting(c)
    return c


def test_memory_pressure_preserves_release_until_restore_queue_dominates(monkeypatch):
    now = [100.]
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: now[0])
    c = pressure_coordinator()
    c.set_new_session_admission_blocked(True)
    d = signal(c, remaining_s=15., remaining_p25_s=.2)
    assert d['prewarm_quantile'] == 'median' and not d['should_prewarm']
    victim = c.victim_for_restore('other')
    assert victim is not None  # A short P25 must not veto a profitable checkpoint.
    c.release_victim(victim)
    victim.lifecycle.resident = False
    plan = c.prewarm_plan('session', 'request')
    assert plan['prewarm_quantile'] == 'median' and plan['prewarm_reason'] == 'high_watermark'
    assert plan['remaining_seconds'] == 15. and plan['slack_seconds'] > 0
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
    c.set_new_session_admission_blocked(False)
    assert c.prewarm_plan('session', 'request')['slack_seconds'] > 0
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
    c.set_new_session_admission_blocked(True)
    key = c.snapshot_cost_key('session', 'tool')
    c.snapshot_costs.observe(key, 'queue', 3.)
    plan = c.prewarm_plan('session', 'request')
    assert plan['prewarm_quantile'] == 'p25' and plan['prewarm_reason'] == 'queue_dominates'
    assert plan['remaining_seconds'] == .2 and plan['slack_seconds'] < 0
    assert c.wait_for_gpu_prewarm('session', 'request', claim=False)
    c.snapshot_costs.observe(key, 'ready', 2.)
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
    c.snapshot_costs.observe(key, 'queue', 7.)
    assert signal(c, remaining_s=15., remaining_p25_s=16.)['prewarm_quantile'] == 'median'
    assert not signal(c, remaining_s=15.)['should_prewarm']
    assert signal(c, remaining_s=15., remaining_p25_s=3., signal_age_seconds=1.)['should_prewarm']
    now[0] += 1.
    assert c.prewarm_plan('session', 'request') is None
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)


def test_pressure_uses_measured_queue_median_not_prior_or_outlier():
    c = pressure_coordinator(initial_queue_seconds=25., sample_window=3)
    c._sessions['session'].lifecycle.resident = False
    assert not signal(c, remaining_s=60., remaining_p25_s=1.)['should_prewarm']
    key = c.snapshot_cost_key('session', 'tool')
    for wait in (0., 1., 30.):
        c.snapshot_costs.observe(key, 'queue', wait)
    plan = c.prewarm_plan('session', 'request')
    assert plan['queue_seconds'] == 30. and plan['queue_median_sum_seconds'] == 1.
    assert plan['prewarm_quantile'] == 'median'
    c.snapshot_costs.observe(key, 'queue', 3.)
    plan = c.prewarm_plan('session', 'request')
    assert plan['prewarm_reason'] == 'queue_dominates' and plan['slack_seconds'] < 0
    assert c.wait_for_gpu_prewarm('session', 'request', claim=True)


def test_default_timing_does_not_enable_prewarm_for_reclaim_only():
    c = coordinator(gpu_prewarm='off')
    waiting(c)
    c._sessions['session'].lifecycle.resident = False
    c.set_new_session_admission_blocked(True)
    decision = signal(c, remaining_s=1., remaining_p25_s=.2)
    assert decision['estimated_response_remaining_seconds'] is not None
    assert decision['prewarm_reason'] == 'disabled' and not decision['should_prewarm']
    assert c.prewarm_plan('session', 'request') is None
    assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)


def test_queue_tail_advances_eligibility_without_repricing_reclaim():
    c = pressure_coordinator(initial_queue_seconds=4)
    state = c._sessions['session']
    state.lifecycle.resident = False
    key = c.snapshot_cost_key('session', 'tool')
    before = c._snapshot_budget(state, reclaim=True)['reclaim_threshold_seconds']
    for wait in (0., 1., 80.):
        c.snapshot_costs.observe(key, 'queue', wait)
    signal(c, remaining_s=15.)
    budget = c.prewarm_plan('session', 'request')
    assert budget['queue_seconds'] == 80.
    assert budget['lead_seconds'] == 82.5
    assert budget['slack_seconds'] < 0
    assert c._snapshot_budget(state, reclaim=True)['reclaim_threshold_seconds'] == before
    assert c.wait_for_gpu_prewarm('session', 'request', claim=True)


def test_pressure_follows_memory_blocked_creation_and_clears_on_timeout():
    from concurrent.futures import ThreadPoolExecutor
    from clawbox.experiments.policy import AdmissionTimeout

    c = pressure_coordinator()
    waiting_state = c._sessions['session']
    waiting_state.lifecycle.resident = False
    assert not signal(c, remaining_s=15., remaining_p25_s=1.)['should_prewarm']
    blocked = Event()
    c.pressure_relief = lambda *_: blocked.set() or False
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(c.acquire, 'new', 8193, .2, wait_class='create')
        assert blocked.wait(1)
        assert c.prewarm_plan('session', 'request')['prewarm_reason'] == 'admission_pressure'
        assert c.prewarm_plan('session', 'request')['prewarm_quantile'] == 'median'
        assert not c.wait_for_gpu_prewarm('session', 'request', claim=True)
        with pytest.raises(AdmissionTimeout):
            pending.result(timeout=1)
    assert c.prewarm_plan('session', 'request')['prewarm_reason'] == 'no_pressure'
    assert not c._prewarm_pressure_tickets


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


def test_runtime_eta_uses_completed_totals_and_current_restore_contention():
    from clawbox.experiments.policy import AdmissionRequest
    c = coordinator(runtime_snapshot=True)
    waiting(c)
    c._sessions['session'].runtime_lifecycle.resident = False
    key = c.snapshot_cost_key('session', 'runtime')
    for queue, restore, ready in [(20., 1., 1.), (1., 9., 1.), (0., 1., 2.), (0., 1., 1.)]:
        c.observe_restore_cost('session', 'runtime', key, restore, queue)
        c.observe_restore_ready('session', 'runtime', ready, total_seconds=queue+restore+ready)
    forecast = c.runtime_restore_forecast('session')
    assert forecast['remaining_s'] == 3. and forecast['runtime_total_samples'] == 4
    assert forecast['component_budget_s'] == 31.
    c._waiter_requests[object()] = AdmissionRequest('other', 1, 'tool_admission', False)
    assert c.runtime_restore_forecast('session') == forecast
    c._waiter_requests[object()] = AdmissionRequest('other', 1, 'restore', False)
    assert c.runtime_restore_forecast('session')['remaining_s'] == 11.
    # No readiness signal or sample from a failed/incomplete restore.
    c.observe_restore_cost('session', 'runtime', key, 1., 120.)
    assert c.runtime_restore_forecast('session')['runtime_total_samples'] == 4
    c._sessions['session'].runtime_lifecycle.template = 'another'
    assert c.runtime_restore_forecast('session')['estimator'] == 'component_budget'


def test_runtime_eta_distinguishes_speculative_queue_and_time_after_promotion():
    from clawbox.experiments.policy import AdmissionRequest
    c = coordinator(runtime_snapshot=True, snapshot_timing=timing(initial_queue_seconds=4))
    waiting(c)
    c._sessions['session'].runtime_lifecycle.resident = False
    key = c.snapshot_cost_key('session', 'runtime')

    def observe(total, promoted_at=None, speculative=True):
        c.observe_restore_cost('session', 'runtime', key, .5, total-.75, promoted_at=promoted_at)
        c.observe_restore_ready('session', 'runtime', .25, total_seconds=total,
                                speculative=speculative, ready_at=100.)

    observe(50.)
    assert c.runtime_restore_forecast('session', speculative=True)['remaining_s'] == 50.
    initial = c.runtime_restore_forecast('session')
    assert initial['runtime_total_samples'] == 0 and initial['remaining_s'] == 4.75
    observe(30., promoted_at=99.)
    observe(20., promoted_at=50.)  # stale timestamp, outside this restore
    observe(10., promoted_at=101.)
    demand = c.runtime_restore_forecast('session')
    assert demand['remaining_s'] == 1. and demand['runtime_total_samples'] == 1
    assert demand['speculative'] is False
    observe(3., speculative=False)
    c._waiter_requests[object()] = AdmissionRequest('pre', 1, 'restore', False, speculative=True)
    assert c.runtime_restore_forecast('session')['remaining_s'] == 1.
    pre = c.runtime_restore_forecast('session', speculative=True)
    assert pre['speculative'] and pre['remaining_s'] == 30. and pre['runtime_total_samples'] == 4
    c._waiter_requests[object()] = AdmissionRequest('post', 1, 'restore', False)
    assert c.runtime_restore_forecast('session')['remaining_s'] == 3.
    assert c.snapshot_costs.estimate(key, 'queue')[1] == 5
    assert c.snapshot_costs.estimate(key, 'ready')[1] == 5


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
    assert not c.prewarm_plan('session', 'request')['blocked']
    assert c.wait_for_gpu_prewarm('session', 'request', claim=True)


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


def test_shared_runtime_is_excluded_and_idle_only_blocks_speculation():
    c = coordinator(snapshot_timing=timing(admission_mode='idle_only'))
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


def test_cutoff_seals_queue_before_waiting_and_preserves_real_probe_failure():
    events = []
    q = PreparationQueue(timing(), emit=events.append)
    entered, release = Event(), Event()

    def probe():
        entered.set()
        assert release.wait(3)
        raise RuntimeError('identity mismatch')

    try:
        job = q.try_response(('s', 'req'), 1024, probe)
        assert entered.wait(1)
        q.drain_at_cutoff(timeout=0)
        assert events[-1]['remaining'] == events[-1]['active'] == 1
        assert q.try_response(('other', 'req'), 1024, probe) is None
        q.submit(('eta', 'req'), lambda: plan(), probe)
        release.set()
        q.drain_at_cutoff(timeout=2)
        job.result(timeout=1)
        assert events[-1]['event'] == 'snapshot_preparation_drain'
        assert events[-1]['remaining'] == q.metrics()['pending'] == 0
        failure, = [e for e in events if e['event'] == 'snapshot_preparation_failed']
        assert failure['error'] == 'identity mismatch' and failure['fatal_to_arm']
        with pytest.raises(RuntimeError, match='snapshot preparation failed'):
            q.check()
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
        assert q.metrics()['reserved_mib'] == 0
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


@pytest.mark.parametrize('admission_mode', ['idle_only', 'queued', None])
def test_public_configuration_round_trip_and_invalid_combination(admission_mode):
    from test_unified_configuration import documents, compile_pair
    from experiment_fixtures import simulator_configuration
    baseline, workload = documents()
    baseline['inference'] = {'backend': 'serving_sim', 'configuration': simulator_configuration()}
    baseline['mechanisms']['idle_reclaim'] = {'policy': 'gpu', 'cost_aware': True}
    options = timing().model_dump(exclude_unset=True)
    if admission_mode:
        options['admission_mode'] = admission_mode
    baseline['mechanisms']['restore'] = {'prewarm': 'eta', 'timing': options}
    spec = compile_pair(baseline, workload)
    assert spec.policies[0].snapshot_cost_aware_reclaim
    assert spec.policies[0].snapshot_timing.initial_restore_seconds == 2
    effective = spec.policies[0].snapshot_timing
    assert effective.admission_mode == (admission_mode or 'queued')
    assert effective.prewarm_forecast == 'pressure'
    assert type(spec).model_validate_json(spec.model_dump_json()).policies[0].snapshot_timing == effective
    baseline['mechanisms']['idle_reclaim']['policy'] = 'wait'
    with pytest.raises(ValueError, match='cost_aware requires GPU'):
        compile_pair(baseline, workload)


def test_actual_worker_uses_dynamic_queue_and_preserves_runtime_then_tool():
    from test_serving_sim_gateway import worker_prewarm_environment
    from test_gpu_policy import forecast
    env, restored, events, executor = worker_prewarm_environment(timing=timing(poll_interval_seconds=.01))
    try:
        env.on_model_signal({'session_id': 'session', 'request_id': 'request', **forecast()})
        with executor.preparation._condition:
            assert executor.preparation._condition.wait_for(
                lambda: env.session.coordinator._sessions['session'].model_waits['request'].gpu_prewarm_complete,
                timeout=2)
        executor.check()
        assert restored == ['runtime', 'tool']
        assert any(row['event'] == 'snapshot_preparation_dispatch' for row in events)
    finally:
        executor.close()


def manual_prewarm(monkeypatch, mode='queued'):
    from test_serving_sim_gateway import worker_prewarm_environment
    from test_gpu_policy import forecast
    monkeypatch.setattr(PreparationQueue, '_run', lambda self: None)
    spec = timing(admission_mode=mode).model_copy(update={'prewarm_memory_budget_mib': 8})
    env, restored, events, executor = worker_prewarm_environment(timing=spec)
    for vm in (env.runtime_lifecycle, env.lifecycle):
        vm.configured_memory_bytes = 4 * 1024**2
    event = dict(forecast(), session_id='session', request_id='request')
    return env, restored, events, executor, event


def dispatch_and_drain(queue):
    queue._dispatch()
    with queue._condition:
        assert queue._condition.wait_for(lambda: not queue.metrics()['active'], timeout=2)
    assert queue.metrics()['failures'] == 0
    assert queue.metrics()['reserved_mib'] == sum(item.reserved_mib for item in queue._items.values())


def test_response_cannot_be_requeued_by_an_accepted_inflight_signal(monkeypatch):
    env, restored, events, executor, event = manual_prewarm(monkeypatch)
    q = executor.preparation
    for vm in (env.runtime_lifecycle, env.lifecycle):
        vm.resident = True
        vm.checkpoint_since = lambda started: None
    try:
        env.on_model_signal(event)
        assert q.metrics()['pending'] == 1

        def deliver_before_submit(row):
            events.append(row)
            if row['event'] == 'gpu_policy_observation':
                assert row['decision']['accepted']
                env.prepare_model_response(0, {}, dict(
                    request_id='request', request_started_at=1., model_generated_at=2.))

        env.events.write = deliver_before_submit
        env.on_model_signal(dict(event, phase='queued', remaining_s=2.))
        assert 'request' in env.generated_model_requests
        dispatch_and_drain(q)
        assert not restored and q.metrics()['pending'] == q.metrics()['reserved_mib'] == 0
    finally:
        executor.close()


def test_rejected_claim_reuses_slot_and_bytes_within_dispatch(monkeypatch):
    monkeypatch.setattr(PreparationQueue, '_run', lambda self: None)
    q = PreparationQueue(timing(max_concurrent_prewarms=1), emit=lambda e: None)
    # Finish the first job before the clock examines the second candidate.
    monkeypatch.setattr(q._pool, 'submit', lambda fn, *args: fn(*args))
    ran = Event()
    try:
        q.submit(('first', 'r'), lambda: plan(-2, 4096), lambda: 0)
        q.submit(('second', 'r'), lambda: plan(-1, 4096), ran.set)
        dispatch_and_drain(q)
        assert ran.is_set() and q.metrics()['reserved_mib'] == 4096
        q.cancel(('second', 'r'))
        assert q.metrics()['reserved_mib'] == 0
    finally:
        q.close()


def test_pressure_clears_before_final_claim_refunds_budget(monkeypatch):
    env, restored, events, executor, event = manual_prewarm(monkeypatch)
    c, q = env.session.coordinator, executor.preparation
    c.set_new_session_admission_blocked(True)
    try:
        env.on_model_signal(dict(event, remaining_s=30., remaining_p25_s=.2))
        original = c.wait_for_gpu_prewarm
        def recheck(*args, claim=False):
            if claim:
                assert q.metrics()['reserved_mib'] == 8
                c.set_new_session_admission_blocked(False)
            return original(*args, claim=claim)
        monkeypatch.setattr(c, 'wait_for_gpu_prewarm', recheck)
        dispatch_and_drain(q)
        assert not restored and q.metrics()['reserved_mib'] == 0
        assert not any(e['event'] == 'gpu_pair_prewarm_started' for e in events)
        ran = Event()
        q.submit(('other', 'request'), lambda: plan(memory=8), ran.set)
        dispatch_and_drain(q)
        assert ran.is_set() and q.metrics()['reserved_mib'] == 8
    finally:
        executor.close()


def test_idle_only_checks_before_dispatch_and_retries_without_signal(monkeypatch):
    env, restored, events, executor, event = manual_prewarm(monkeypatch, 'idle_only')
    c, q = env.session.coordinator, executor.preparation
    c.acquire('occupied', 32, 2, wait_class='restore')
    try:
        env.on_model_signal(event)
        for _ in range(6):
            dispatch_and_drain(q)
        assert not restored and q.metrics()['reserved_mib'] == 0
        assert not any(e['event'] == 'snapshot_preparation_dispatch' for e in events)
        c.release('occupied', 32, wait_class='restore')
        dispatch_and_drain(q)
        assert restored == ['runtime', 'tool']
        assert sum(e['event'] == 'snapshot_preparation_dispatch' for e in events) == 1
        assert q.metrics()['reserved_mib'] == 8
    finally:
        executor.close()


def test_idle_capacity_probe_shared_per_pass_but_inflight_is_per_session(monkeypatch):
    c = coordinator(snapshot_timing=timing(admission_mode='idle_only'))
    c.acquire('busy', 1, 1, wait_class='restore')
    calls = []
    check = c._pressure_reasons
    def count(amount, **kwargs):
        calls.append(amount)
        return check(amount, **kwargs)
    monkeypatch.setattr(c, '_pressure_reasons', count)
    checks = {}
    for i in range(1280):
        assert not c.idle_restore_fits(str(i), 8192, checks)
    assert len(calls) == 1
    assert c.idle_restore_fits('free', 1, checks)
    assert not c.idle_restore_fits('busy', 1, checks)
    c.release('busy', 1, wait_class='restore')
    assert c.idle_restore_fits('busy', 8192, {})
    assert len(calls) == 3


def test_partial_restore_retains_only_runtime_and_charges_tool_on_retry(monkeypatch):
    env, restored, events, executor, event = manual_prewarm(monkeypatch, 'idle_only')
    c, q = env.session.coordinator, executor.preparation
    restore = env.restore
    def reserve_after_runtime(*args, **kwargs):
        assert q.metrics()['reserved_mib'] == 8
        restore(*args, **kwargs)
        if kwargs['role'] == 'runtime':
            c.acquire('other', 32, 1, wait_class='restore')
    env.restore = reserve_after_runtime
    try:
        env.on_model_signal(event)
        dispatch_and_drain(q)
        assert restored == ['runtime'] and q.metrics()['reserved_mib'] == 4
        dispatch_and_drain(q)
        assert sum(e['event'] == 'snapshot_preparation_dispatch' for e in events) == 1
        c.release('other', 32, wait_class='restore')
        dispatch_and_drain(q)
        assert restored == ['runtime', 'tool'] and q.metrics()['reserved_mib'] == 8
        q.cancel(('session', 'request'))
        assert q.metrics()['reserved_mib'] == 0
    finally:
        executor.close()


@pytest.mark.parametrize('response_first', [False, True])
def test_queued_runtime_uses_remaining_capacity_without_overbooking_tool(monkeypatch, response_first):
    env, restored, events, executor, event = manual_prewarm(monkeypatch)
    q = executor.preparation
    try:
        q.submit(('occupied', 'r'), lambda: plan(memory=4), lambda: None)
        dispatch_and_drain(q)
        q.submit(('occupied', 'r'), lambda: plan(complete=True), lambda: None)
        env.on_model_signal(event)
        dispatch_and_drain(q)
        assert restored == ['runtime'] and q.metrics()['reserved_mib'] == 8
        assert not any(e['event'] == 'gpu_pair_prewarm_ready' for e in events)
        assert not env.wait_lock.locked() and not env.tool_prewarm_gate.locked()
        dispatch_and_drain(q)
        assert restored == ['runtime']
        if response_first:
            q.cancel(('session', 'request'))
            env.session.coordinator.complete_model_wait('session', 'request')
            assert q.metrics()['reserved_mib'] == 4
        q.cancel(('occupied', 'r'))
        dispatch_and_drain(q)
        if response_first:
            assert restored == ['runtime']
        else:
            assert restored == ['runtime', 'tool']
            assert q.metrics()['reserved_mib'] == 8
            assert sum(e['event'] == 'gpu_pair_prewarm_ready' for e in events) == 1
            q.cancel(('session', 'request'))
        assert q.metrics()['reserved_mib'] == 0
    finally:
        executor.close()


def test_wide_forecast_advances_runtime_then_rechecks_tool_even_when_budget_fits(monkeypatch):
    env, restored, events, executor, event = manual_prewarm(monkeypatch)
    q = executor.preparation
    try:
        env.session.coordinator.set_new_session_admission_blocked(True)
        c = env.session.coordinator
        for role in ('runtime', 'tool'):
            c.snapshot_costs.observe(c.snapshot_cost_key('session', role), 'queue', 3.)
        env.on_model_signal(dict(event, remaining_s=20., remaining_p25_s=6.))
        dispatch_and_drain(q)
        assert restored == ['runtime'] and q.metrics()['reserved_mib'] == 4
        dispatch_and_drain(q)
        assert restored == ['runtime']
        env.on_model_signal(dict(event, remaining_s=2., remaining_p25_s=1.))
        dispatch_and_drain(q)
        assert restored == ['runtime', 'tool'] and q.metrics()['reserved_mib'] == 8
        q.cancel(('session', 'request'))
        assert q.metrics()['reserved_mib'] == 0
    finally:
        executor.close()


def test_due_runtimes_share_budget_and_queue_tail_does_not_win_priority(monkeypatch):
    monkeypatch.setattr(PreparationQueue, '_run', lambda self: None)
    q = PreparationQueue(timing(), emit=lambda e: None)
    monkeypatch.setattr(q._pool, 'submit', lambda fn, *args: fn(*args))
    ran = []
    try:
        for key, slack, lead_queue in [('later', -6., 8.), ('now', -2., 0.)]:
            q.submit((key, 'r'), lambda s=slack, t=lead_queue: dict(
                plan(s, 4096), estimates=[{}, {}], queue_seconds=t, queue_median_sum_seconds=0.),
                lambda k=key, runtime_only=False: ran.append((k, runtime_only)), runtime_mib=1024)
        dispatch_and_drain(q)
        assert ran == [('now', True), ('later', True)]
        assert q.metrics()['reserved_mib'] == 2048
    finally:
        q.close()


@pytest.mark.parametrize('stopping', [False, True])
@pytest.mark.parametrize('mode', ['median', 'pressure'])
def test_default_worker_queues_and_waits_for_real_admission_before_native_restore(stopping, mode):
    """A forecast joins the existing queue; it neither skips older restores nor
    allocates a VM before capacity is available. Exercise actual worker callbacks
    and the real admission ledger, with only the native VM boundary replaced.
    """
    from concurrent.futures import ThreadPoolExecutor
    from test_serving_sim_gateway import worker_prewarm_environment
    from test_gpu_policy import forecast

    # Omit admission_mode to exercise the system default through the worker.
    env, restored, events, executor = worker_prewarm_environment(
        timing=timing(prewarm_forecast=mode, poll_interval_seconds=.01))
    c = env.session.coordinator
    for vm in (env.runtime_lifecycle, env.lifecycle):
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

    env.restore = restore
    held = True
    with ThreadPoolExecutor(1) as pool:
        prior = pool.submit(older_demand)
        try:
            assert older_joined.wait(2)
            event = forecast()
            if mode == 'pressure':
                event.update(remaining_s=30., remaining_p25_s=1.)
                for role in ('runtime', 'tool'):
                    c.snapshot_costs.observe(c.snapshot_cost_key('session', role), 'queue', 3.)
            env.on_model_signal({'session_id': 'session', 'request_id': 'request', **event})
            assert prewarm_joined.wait(2)
            if mode == 'pressure':
                dispatch = next(e for e in events if e['event']=='snapshot_preparation_dispatch')
                assert dispatch['prewarm_reason'] == 'queue_dominates'
                assert dispatch['prewarm_quantile'] == 'p25'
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
                env.prewarm_stopping.set()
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
            assert not c._prewarm_pressure_tickets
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


@pytest.mark.parametrize("present", [True, False])
def test_response_outcome_does_not_queue_behind_ordinary_admission(present: bool) -> None:
    from threading import Thread
    from test_admission_lock import queued

    c = coordinator()
    waiting(c)
    if not present:
        c.complete_model_wait("session", "request")
    results = []
    lock = c.demand.progress_lock.lock
    release_check, response_done = Event(), Event()

    def slow_check():
        with c._condition:
            release_check.wait(3)

    def deliver_response():
        results.append(c.complete_model_wait("session", "request", response_at=time.monotonic()))
        response_done.set()

    check = Thread(target=slow_check)
    response = Thread(target=deliver_response)
    try:
        with c._condition:
            check.start()
            queued(lock, 1, 0)
            response.start()
            deadline = time.monotonic() + 2
            count = 0
            while time.monotonic() < deadline:
                with lock._guard:
                    count = len(lock._normal) + len(lock._progress)
                if count == 2:
                    break
                time.sleep(.001)
            assert count == 2
        assert response_done.wait(1), "response bookkeeping queued behind slow admission"
        assert bool(results[0]) == present
    finally:
        release_check.set()
        check.join(3)
        if response.ident is not None:
            response.join(3)
    assert not check.is_alive() and not response.is_alive()
    c.complete_model_wait("session", "request")
    assert "request" not in c._sessions["session"].model_waits
