"""New sessions may use freed memory only after a fresh admission check."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from clawbox.experiments.policy import AdmissionRequest, MIB
from test_gpu_policy import _priced_tools, signal
from test_numa_joint import controller


def blocked(tmp_path, need=10):
    c = _priced_tools(tmp_path, [('first', 6*MIB, 160, .2), ('second', 6*MIB, 120, .2)],
                      snapshot_cost_aware_reclaim=True)
    c.demand.capacity = 128*MIB
    c.physical_sample = lambda: (32*MIB, 64*MIB)
    ticket = object()
    c._waiters.append(ticket)
    c._waiter_requests[ticket] = AdmissionRequest('incoming', need*MIB, 'create', False)
    wm, _, _ = controller('joint')
    wm.coordinator, wm.borrower = c, None
    wm.shared_pool.snapshot_transfer_concurrency = 8
    return c, ticket, wm


def test_creation_local_global_and_physical_shortages_are_distinct(tmp_path):
    c, ticket, _ = blocked(tmp_path)
    c.demand.sample = lambda: (125*MIB, 128*MIB)
    def check(expected, gap):
        deficit = {}
        assert c.blocked_creation(deficit) == 'incoming'
        assert deficit['ticket'] is ticket
        assert (deficit['scope'], deficit['gap_bytes']) == (expected, gap*MIB)
    check('local', 10)  # the same local bytes also cover the global 7 MiB
    c.physical_sample = lambda: (16*MIB, 64*MIB)
    check('global', 7)
    c.emergency_free_bytes = 68*MIB
    check('local', 4)
    c.emergency_free_bytes = 0
    c.demand.free_floor = 140*MIB
    check('global', 12)
    c.demand.free_floor = 0
    c.demand.sample = lambda: (0, 128*MIB)
    assert c.blocked_creation({}) is None
    c._waiter_requests.pop(ticket)
    c.physical_sample = lambda: pytest.fail('no creation to price')
    assert c.blocked_creation({}) is None


def test_hysteresis_only_requires_the_remaining_bytes_to_low(tmp_path):
    c, _, wm = blocked(tmp_path, need=1)
    c.physical_sample = lambda: (30*MIB, 64*MIB)
    assert c.blocked_creation({}, low_bytes=wm.low) is None
    c._new_session_admission_blocked = True
    deficit = {}
    assert c.blocked_creation(deficit, low_bytes=wm.low) == 'incoming'
    assert deficit['scope'] == 'local' and deficit['gap_bytes'] == 2*MIB
    c.physical_sample = lambda: (28*MIB, 64*MIB)
    assert c.blocked_creation({}, low_bytes=wm.low) is None


def test_creation_ranks_useful_byte_seconds_and_reprices_both_queues(tmp_path):
    c = _priced_tools(tmp_path, [('brief', 12*MIB, 12, .2), ('long', 5*MIB, 80, .2)],
                      snapshot_cost_aware_reclaim=True)
    assert c.victim_plan('', gap=10*MIB)[0].state.session_id == 'brief'
    plan = c.victim_plan('', gap=10*MIB, creation=True, limit=2)
    assert [v.state.session_id for v in plan] == ['long', 'brief']
    for role in ('tool', 'runtime'):
        c.snapshot_costs.observe(c.snapshot_cost_key('brief', role), 'queue', 4)
    assert [v.state.session_id for v in c.victim_plan('', gap=10*MIB, creation=True, limit=2)] == ['long']
    # The queue is endogenous to pressure. Actual progress may still reclaim.
    assert c.victim_plan('', gap=10*MIB)[0].state.session_id == 'brief'


def test_unrelated_release_intervals_cannot_form_one_batch(tmp_path):
    c = _priced_tools(tmp_path, [('early', 6*MIB, 6, .2), ('late', 6*MIB, 80, 12)],
                      snapshot_cost_aware_reclaim=True)
    assert len(c.victim_plan('', gap=10*MIB, creation=True, limit=2)) == 1


@pytest.mark.parametrize('change', ['replace', 'fits', 'return', 'progress', 'stop'])
def test_queued_creation_rechecks_before_fencing_any_vm(tmp_path, change):
    c, ticket, wm = blocked(tmp_path)
    gate = Event()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(gate.wait, 4)
        wm.set_reclaim_executor(pool)
        try:
            assert wm._reclaim_creation_gap('memory_admission', 'incoming') == 'reclaim'
            assert len(wm._creation_jobs) == 2
            assert not c.demand.reclaiming
            if change == 'replace':
                new = object()
                c._waiters[0] = new
                c._waiter_requests[new] = c._waiter_requests.pop(ticket)
            elif change == 'fits':
                c.physical_sample = lambda: (0, 64*MIB)
            elif change == 'return':
                for sid in c._sessions:
                    signal(c, sid=sid, remaining_s=.1)
            elif change == 'progress':
                urgent = object()
                c._waiters.append(urgent)
                c._waiter_requests[urgent] = AdmissionRequest('urgent', MIB, 'restore', False)
                c._progress_waiters.add(urgent)
            else:
                wm._stop.set()
        finally:
            gate.set()
    wm.stop()
    assert not wm._creation_jobs and not c.pause_count and not c.demand.reclaiming
    assert not any(s.eviction_in_progress for s in c._sessions.values())


def test_claim_rechecks_priority_after_unlocked_measurements(tmp_path):
    c, ticket, _ = blocked(tmp_path)
    item = c.victim_plan('incoming', gap=10*MIB, creation=True)[0]
    c._progress_waiters.add(object())
    assert not c.evict_one_for_watermark(candidate=item, gap=10*MIB, ticket=ticket)
    assert not c.demand.reclaiming


def test_global_progress_can_reclaim_during_a_creation_scan(tmp_path):
    c, _, wm = blocked(tmp_path)
    urgent = object()
    c._waiters.append(urgent)
    c._waiter_requests[urgent] = AdmissionRequest('urgent', MIB, 'restore', False)
    c._progress_waiters.add(urgent)
    with ThreadPoolExecutor(2) as pool, wm._creation_scan:
        wm.set_reclaim_executor(pool)
        assert wm._joint_relieve_pressure(reason='memory_admission', context='idle_reclaim',
                                           exclude='incoming') == 'wait'
        assert not c.pause_count
        assert wm._joint_relieve_pressure(reason='memory_admission', context='global_reclaim',
                                           exclude='urgent') == 'reclaim'
        assert c.pause_count == 1 and not wm._creation_jobs


def test_pacing_uses_logged_service_p50_while_eta_includes_controller_work(tmp_path):
    c, _, _ = blocked(tmp_path)
    model = c.snapshot_costs
    key = c.snapshot_cost_key('first', 'tool')
    c.observe_restore_cost('first', 'tool', key, .8, .1, total_seconds=1.7)
    assert model.reclaim_costs(key)[1] == 1.7
    assert model.parallel_reclaim_ok()
    model.observe(key, 'restore', 1.4)
    assert model.parallel_reclaim_ok()  # nearest-rank p50 of [.8, 1.4]
    model.observe(key, 'restore', .95)
    assert not model.parallel_reclaim_ok()


@pytest.mark.parametrize('operation,threshold', [('checkpoint', .95), ('restore', .95), ('queue', 1.)])
def test_rolling_latency_guard_backs_off_and_recovers(tmp_path, operation, threshold):
    c, _, wm = blocked(tmp_path)
    model = c.snapshot_costs
    key = c.snapshot_cost_key('first', 'tool')
    for _ in range(model.spec.sample_window):
        model.observe(key, operation, threshold)
    assert not model.parallel_reclaim_ok()
    with ThreadPoolExecutor(2) as pool:
        wm.set_reclaim_executor(pool)
        assert wm._reclaim_creation_gap('memory_admission', 'incoming') == 'reclaim'
    wm.stop()
    assert c.pause_count == 1
    for _ in range(model.spec.sample_window):
        model.observe(key, operation, threshold - .01)
    assert model.parallel_reclaim_ok()


@pytest.mark.parametrize('failure', [False, True])
def test_small_shortfall_submits_one_save_and_releases_on_failure(tmp_path, failure):
    c, _, wm = blocked(tmp_path, need=3)
    if failure:
        def fail():
            raise RuntimeError('creation checkpoint failed')
        c._sessions['first'].lifecycle.checkpoint_and_evict = fail
    with ThreadPoolExecutor(2) as pool:
        wm.set_reclaim_executor(pool)
        assert wm._reclaim_creation_gap('memory_admission', 'incoming') == 'reclaim'
    if failure:
        with pytest.raises(RuntimeError, match='creation checkpoint failed'):
            wm.stop()
    else:
        wm.stop()
    assert c.pause_count == int(not failure)
    assert not c._sessions['second'].snapshot_victim_selection
    assert not wm._creation_jobs and not wm._reclaim_jobs and not c.demand.reclaiming
    assert not any(s.eviction_in_progress for s in c._sessions.values())
