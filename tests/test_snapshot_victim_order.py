import pytest

from clawbox.experiments.policy import PolicyCoordinator
from clawbox.experiments.spec import PolicySpec
from test_gpu_policy import waiting, signal


def coordinator():
    return PolicyCoordinator(PolicySpec(name='next-use', admission='predicted',
        reclamation='snapshot_pause', eviction='wait_aware_pressure', restore='reactive',
        snapshot_victim_order='next_use'), budget_mib=8192, emergency_free_mib=0,
        operation_headroom_mib=0)


def test_next_use_orders_same_candidates_without_forecast_pressure_sweeps():
    c=coordinator()
    for sid in ('old','long','unknown'):waiting(c,sid)
    c._sessions['old'].last_used=0
    for sid,remaining in (('old',2),('long',20)):
        decision=signal(c,sid=sid,remaining_s=remaining)
        assert not decision['should_recheck_pressure']
    victim=c.victim_for_restore('other')
    assert victim.session_id=='long'
    assert 19 < victim.snapshot_victim_selection['predicted_response_remaining_seconds'] <= 20
    assert victim.snapshot_victim_selection['request_ids']==['request']
    c.release_victim(victim)
    assert c.victim_for_restore('other').session_id=='old'


def test_missing_and_expired_forecasts_keep_lru_fallback_available():
    c=coordinator()
    for sid in ('old','new'):waiting(c,sid)
    c._sessions['old'].last_used=0
    signal(c,sid='new',remaining_s=20)
    c._sessions['new'].model_waits['request'].gpu_response_observed_monotonic_s-=10
    victim=c.victim_for_restore('other')
    assert victim.session_id=='old'
    assert victim.snapshot_victim_selection['predicted_response_remaining_seconds'] is None


def test_active_tool_and_ready_response_are_never_ranked_as_idle():
    c=coordinator()
    for sid in ('eligible','active','ready'):waiting(c,sid)
    for sid in ('active','ready'):signal(c,sid=sid,remaining_s=100)
    c.set_tool_active('active',True)
    c.complete_model_wait('ready','request')
    assert c.victim_for_restore('other').session_id=='eligible'


def test_concurrent_request_with_unknown_eta_is_not_assumed_far_away():
    c=coordinator()
    for sid in ('known','uncertain'):waiting(c,sid)
    signal(c,sid='known',remaining_s=10)
    signal(c,sid='uncertain',remaining_s=100)
    c.begin_model_wait('uncertain','second')
    assert c.victim_for_restore('other').session_id=='known'


def test_public_order_roundtrip_and_invalid_policy():
    from test_unified_configuration import documents, compile_pair
    from experiment_fixtures import simulator_configuration
    baseline,workload=documents()
    baseline['inference']={'backend':'serving_sim','configuration':simulator_configuration()}
    baseline['mechanisms']['idle_reclaim']={'policy':'wait','order':'next_use'}
    p=compile_pair(baseline,workload).policies[0]
    assert p.snapshot_victim_order=='next_use' and p.consumes_gpu_signals
    baseline['mechanisms']['idle_reclaim']['policy']='gpu'
    with pytest.raises(ValueError,match='order=next_use requires'):
        compile_pair(baseline,workload)
