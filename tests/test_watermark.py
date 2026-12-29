"""Bounded pre-HIGH pauses use the measured GPU policy and ordinary admission ledger."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time

import pytest

from clawbox.experiments.policy import AdmissionRequest, MIB, ReliefBand
from test_gpu_policy import _priced_tools, signal
from test_numa_joint import controller


def test_snapshot_shed_high_hysteresis_and_emergency():
    watermark, _, _ = controller('joint', idle=True)
    watermark.coordinator.emergency_free_bytes = 2*MIB
    events = []
    watermark.shared_pool.managed_store_pressure = lambda *args: events.append(args)
    above = False
    for used, free in [(32, 5), (30, 5), (28, 5), (27, 1), (27, 5)]:
        watermark.sampler.pressure_usage = lambda _: (used*MIB, free*MIB)
        above = watermark._sample_once(.1, above)
    assert events == [('n0', high) for high in (True, True, False, True, False)]


def setup_pressure(tmp_path):
    coordinator = _priced_tools(tmp_path, [('idle', MIB, 120, 1), ('other', MIB, 100, 1)])
    watermark, _, events = controller('joint')
    watermark.coordinator = coordinator
    watermark.arm.policy = coordinator.policy
    watermark.shared_pool.snapshot_transfer_concurrency = 2
    watermark.sampler.interval_s = 60
    watermark.sampler.local = 30 * MIB
    watermark.sampler.tier_usage = lambda: (watermark.sampler.local, 0, watermark.sampler.local)
    coordinator.physical_sample = lambda: (watermark.sampler.local, 100 * MIB)
    coordinator.operation_headroom_bytes = MIB
    coordinator.operation_headroom_mib = 1
    for readers in coordinator._memory_samples.values():
        readers['restore'] = lambda: (2 * MIB, MIB)
    return watermark, coordinator, events


@pytest.mark.parametrize('used,expected', [(25, 'tool_satisfied_gap'), (30, 'gap_remaining'), (32, 'hard_pressure')])
def test_runtime_rechecks_live_restore_after_tool(tmp_path, used, expected):
    watermark, coordinator, _ = setup_pressure(tmp_path)
    coordinator.policy = coordinator.policy.model_copy(update={'runtime_recheck_after_tool': True})
    state = coordinator._sessions['idle']
    state.runtime_lifecycle.resident = True
    paused = []
    ticket = object()
    coordinator._waiters.append(ticket)
    coordinator._waiter_requests[ticket] = AdmissionRequest('restore', 4*MIB, 'restore', False)
    coordinator._waiter_events[ticket] = Event()

    def tool():
        paused.append('tool')
        watermark.sampler.local = used*MIB
        state.lifecycle.checkpoint_local_anon_drop_bytes = 5*MIB
        return .1

    state.lifecycle.checkpoint_and_evict = tool
    state.runtime_lifecycle.checkpoint_and_evict = lambda: paused.append('runtime') or .1
    assert coordinator.evict_one_for_watermark(exclude='restore', gap=3*MIB, ticket=ticket)
    assert state.runtime_checkpoint_decision['reason'] == expected
    assert paused == (['tool'] if used == 25 else ['tool', 'runtime'])
    assert not coordinator.demand.reclaiming and not state.eviction_in_progress


@pytest.mark.parametrize('pending,pauses', [(0, 2), (2*MIB, 1)])
def test_runtime_recheck_uses_measured_anon_and_other_inflight_only(tmp_path, pending, pauses):
    _, coordinator, _ = setup_pressure(tmp_path)
    coordinator.policy = coordinator.policy.model_copy(update={'runtime_recheck_after_tool': True})
    state = coordinator._sessions['idle']
    state.runtime_lifecycle.resident = True
    state.runtime_lifecycle.checkpoint_and_evict = lambda: .1

    def checkpoint():
        state.lifecycle.checkpoint_local_anon_drop_bytes = MIB
        coordinator.demand.reclaiming[coordinator.demand_scope, 'another'] = {'local': pending}
        return .1

    state.lifecycle.checkpoint_and_evict = checkpoint
    assert coordinator.evict_one_for_watermark(gap=3*MIB)
    assert coordinator.pause_count == pauses
    assert state.runtime_checkpoint_decision['remaining_gap_bytes'] == 2*MIB - pending
    assert state.runtime_checkpoint_decision['in_flight_bytes'] == pending


def test_restore_admitted_while_tool_pauses_does_not_trigger_runtime(tmp_path):
    _, coordinator, _ = setup_pressure(tmp_path)
    coordinator.policy = coordinator.policy.model_copy(update={'runtime_recheck_after_tool': True})
    state = coordinator._sessions['idle']
    state.runtime_lifecycle.resident = True
    ticket = object()
    coordinator._waiters.append(ticket)
    coordinator._waiter_requests[ticket] = AdmissionRequest('restore', 4*MIB, 'restore', False)
    started, resume = Event(), Event()

    def checkpoint():
        started.set()
        assert resume.wait(3)
        return .1

    state.lifecycle.checkpoint_and_evict = checkpoint
    with ThreadPoolExecutor(1) as executor:
        job = executor.submit(coordinator.evict_one_for_watermark, ticket=ticket, gap=3*MIB, exclude='restore')
        assert started.wait(3)
        with coordinator._condition:
            coordinator._waiters.remove(ticket)
            coordinator._waiter_requests.pop(ticket)
            resume.set()
        assert job.result(timeout=3)
    assert coordinator.pause_count == 1 and state.runtime_lifecycle.resident


@pytest.mark.parametrize('interval,used,keep', [(3, 25, True), (8, 25, False), (3, 32, False)])
def test_keep_local_prices_late_demand_and_yields_to_emergency(tmp_path, interval, used, keep):
    from types import SimpleNamespace
    watermark, coordinator, _ = setup_pressure(tmp_path)
    coordinator.policy = coordinator.policy.model_copy(update={'runtime_keep_local': True})
    state = coordinator._sessions['idle']
    state.runtime_lifecycle.resident = True
    state.runtime_lifecycle.managed_snapshot_store = SimpleNamespace(runtime_late_seconds=lambda: 1.5)
    state.runtime_lifecycle.checkpoint_and_evict = lambda: .1

    def tool():
        signal(coordinator, sid='idle', remaining_s=interval)
        watermark.sampler.local = used*MIB
        return .1

    state.lifecycle.checkpoint_and_evict = tool
    assert coordinator.evict_one_for_watermark()
    assert coordinator.pause_count == (1 if keep else 2)
    assert (state.runtime_checkpoint_decision['reason'] == 'keep_local') is keep
    if keep:
        assert state.runtime_checkpoint_decision['threshold_seconds'] == 3.5


def test_grant_wakes_before_high_without_credit_or_repeated_pause(tmp_path):
    watermark, coordinator, events = setup_pressure(tmp_path)
    paused = Event()
    coordinator.on_pressure_pause = lambda *_: paused.set()
    with ThreadPoolExecutor(1) as executor:
        watermark.set_reclaim_executor(executor)
        watermark.start()
        try:
            assert coordinator.relief_band == ReliefBand(28 * MIB, 31 * MIB, 32 * MIB)
            coordinator.acquire('active', 1, 1)
            assert paused.wait(3)
            executor.submit(lambda: None).result(timeout=3)
            assert not watermark._sample_once(.2, False)
            assert coordinator.pause_count == 1 and not watermark.high_crossings
            assert coordinator._sessions['idle'].snapshot_victim_selection['order'] == 'net_release'
            assert coordinator.projected_local_commitment() == 32 * MIB
            assert coordinator.pressure(MIB)
            assert not coordinator._new_session_admission_blocked
            assert any(event.get('reason') == 'local_reserve_below_high' for event in events)
        finally:
            watermark.stop()


@pytest.mark.parametrize('change', ['prewarming', 'short', 'churn', 'active', 'oversize',
                                    'below_trigger', 'pending_pause', 'fifo', 'stopping'])
def test_queued_early_pause_revalidates_protection_and_resident_floor(tmp_path, change):
    watermark, coordinator, _ = setup_pressure(tmp_path)
    watermark.sampler.local = 31 * MIB
    band = coordinator.relief_band = ReliefBand(watermark.low, 31 * MIB, watermark.high)
    item = coordinator.early_relief_candidate(band, watermark.sampler.local)
    state = item.state
    if change == 'prewarming':
        state.model_waits['request'].gpu_prewarm_started = True
    elif change == 'short':
        budget = coordinator._snapshot_budget(state, reclaim=True)
        signal(coordinator, sid=state.session_id,
               remaining_s=budget['checkpoint_seconds'] + budget['lead_seconds'] + .5)
    elif change == 'churn':
        state.short_restores.append(time.monotonic())
    elif change == 'active':
        coordinator.set_tool_active(state.session_id, True)
    elif change == 'oversize':
        coordinator._memory_samples[state.session_id]['restore'] = lambda: (4 * MIB, 4 * MIB)
    elif change == 'below_trigger':
        watermark.sampler.local = 30 * MIB
    elif change == 'pending_pause':
        coordinator.demand.reclaiming[coordinator.demand_scope, 'other'] = {'local': MIB}
    elif change == 'fifo':
        for sid in ('first', 'second'):
            ticket = object()
            coordinator._waiters.append(ticket)
            coordinator._waiter_requests[ticket] = AdmissionRequest(sid, MIB, 'restore', False)
    elif change == 'stopping':
        watermark.request_stop()
    before = list(coordinator._waiters)
    assert not coordinator.evict_one_for_watermark(candidate=item, early_band=band)
    assert not state.eviction_in_progress and not coordinator.pause_count
    assert list(coordinator._waiters) == before
    assert not coordinator.demand.claims


def test_early_relief_requires_real_tight_commitment_and_measured_victim(tmp_path):
    watermark, coordinator, _ = setup_pressure(tmp_path)
    band = ReliefBand(watermark.low, 31 * MIB, watermark.high)
    assert coordinator.early_relief_candidate(band, 30 * MIB) is None
    watermark.sampler.local = 31 * MIB
    coordinator._memory_samples.clear()
    assert coordinator.early_relief_candidate(band, 31 * MIB) is None


def test_early_pause_keeps_runtime_when_prewarm_window_closes(tmp_path):
    watermark, coordinator, _ = setup_pressure(tmp_path)
    timing = coordinator.policy.snapshot_timing.model_copy(update={'runtime_respect_prewarm': True})
    coordinator.policy = coordinator.policy.model_copy(update={
        'runtime_checkpoint': 'amortized', 'snapshot_timing': timing})
    state = coordinator._sessions['idle']
    state.runtime_lifecycle.resident = True
    for role in ('tool', 'runtime'):
        coordinator.snapshot_costs.observe(coordinator.snapshot_cost_key('idle', role), 'queue', 3.)

    def checkpoint():
        signal(coordinator, sid='idle', remaining_s=8.)
        return .1

    state.lifecycle.checkpoint_and_evict = checkpoint
    watermark.sampler.local = 31 * MIB
    band = coordinator.relief_band = ReliefBand(watermark.low, 31 * MIB, watermark.high)
    item = coordinator.early_relief_candidate(band, watermark.sampler.local)
    assert item.state is state
    assert coordinator.evict_one_for_watermark(candidate=item, early_band=band)
    assert coordinator.pause_count == 1 and state.runtime_lifecycle.resident
    assert not state.runtime_checkpoint_decision['checkpoint']
    assert state.runtime_checkpoint_decision['threshold_seconds'] == 10.5
