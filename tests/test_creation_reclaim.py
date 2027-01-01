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


def test_large_local_gap_learns_runtime_relief_without_crediting_it(tmp_path):
    c, ticket, _ = blocked(tmp_path, need=100)
    a, b = c._sessions['first'], c._sessions['second']
    for state in (a, b):
        state.runtime_lifecycle.resident = True
        state.runtime_lifecycle.configured_memory_bytes = 1024*MIB
    a.runtime_saves = 1
    # A previous decision kept Runtime. Count the zero alongside the save.
    vm = b.runtime_lifecycle
    c._record_runtime_release(vm, False, 0, 0.)
    c._record_runtime_release(vm, False, 600*MIB, .8)
    c._record_runtime_release(vm, True, 50*MIB, 1.8)
    plan = c.victim_plan('', gap=100*MIB, creation=True, limit=2)
    assert [v.state for v in plan] == [b, a]
    assert plan[0].runtime_local_bytes == 300*MIB
    assert plan[0].runtime_save_s == pytest.approx(.4)
    assert c.victim_plan('', gap=MIB, creation=True)[0].state is a
    assert c.victim_plan('', scope='global', gap=100*MIB, creation=True)[0].state is a
    with c._condition:
        assert c._claim_measured_victim_locked(plan[0], 'incoming', 100*MIB, ticket) is b
        assert b.snapshot_victim_selection['order'] == 'local_bytes_per_worker_second'
        assert c._pending_reclaim_locked('local') == 6*MIB
        assert c.blocked_creation({}) == 'incoming'
        c.release_victim(b)


def test_large_gap_prefers_relief_that_can_survive_the_next_saves(tmp_path):
    c = _priced_tools(tmp_path, [('brief', 16*MIB, 9, .2), ('long', 10*MIB, 80, .2)],
                      snapshot_cost_aware_reclaim=True)
    for state in c._sessions.values():
        state.runtime_lifecycle.resident = True
        state.runtime_lifecycle.configured_memory_bytes = 1024*MIB
    c._record_runtime_release(state.runtime_lifecycle, False, MIB, .2)
    plan = c.victim_plan('', gap=1000*MIB, creation=True, limit=2)
    assert [v.state.session_id for v in plan] == ['long', 'brief']
    assert plan[0].gap_worker_seconds == pytest.approx(1000 * .4 / 17)
    assert c._pending_reclaim_locked('local') == 0
    assert c.victim_plan('', gap=20*MIB, creation=True)[0].state.session_id == 'brief'
    assert c.victim_plan('', gap=1000*MIB)[0].state.session_id == 'brief'


def test_creation_save_feeds_observed_runtime_drop_back_to_next_batch(tmp_path):
    from test_cube import CubeSandboxClient, CubeSandboxLifecycle, _Sandbox, _owner
    c, ticket, _ = blocked(tmp_path, need=100)
    for state in c._sessions.values():
        runtime = state.runtime_lifecycle
        runtime.resident = True
        runtime.configured_memory_bytes = 1024*MIB
    _Sandbox.items = {}
    rows = iter([dict(inode=42, populated=1, node=0, local_anon_bytes=251*MIB, charge_bytes=300*MIB),
                 dict(inode=42, populated=0, node=0, local_anon_bytes=MIB, charge_bytes=2*MIB)])
    vm = CubeSandboxLifecycle(CubeSandboxClient(sandbox_class=_Sandbox), template='runtime',
                              node_name='node-a', ownership=_owner(), role='runtime',
                              cold_snapshot_root=str(tmp_path), configured_memory_bytes=1024*MIB,
                              victim_sample=lambda: next(rows))
    vm.start()
    c._sessions['first'].runtime_lifecycle = vm
    first = c.victim_plan('', gap=100*MIB, creation=True)[0]
    assert first.state.runtime_lifecycle is vm
    assert not first.rank_by_worker_time
    assert c.evict_one_for_watermark(exclude='incoming', candidate=first, gap=100*MIB,
                                     ticket=ticket)
    assert first.state.runtime_saves == 1
    assert vm.timings[-1]['victim_memory']['local_anon_drop_bytes'] == 250*MIB
    other = c.victim_plan(first.state.session_id, gap=100*MIB, creation=True)[0]
    assert other.rank_by_worker_time and other.runtime_local_bytes == 250*MIB
    assert not c.demand.reclaiming


def test_unknown_runtime_observations_do_not_count_as_zero(tmp_path):
    from types import SimpleNamespace
    c, _, _ = blocked(tmp_path)
    c._record_runtime_release(SimpleNamespace(), False, None, 1.)
    assert not c._runtime_release_mean


def first_runtime(tmp_path):
    from clawbox.experiments.memory_charge import MemoryChargeSample
    c, ticket, wm = blocked(tmp_path, need=100)
    c.policy = c.policy.model_copy(update=dict(runtime_checkpoint='amortized',
        snapshot_timing=c.policy.snapshot_timing.model_copy(update={'runtime_respect_prewarm': True})))
    state = c._sessions['first']
    c._sessions['second'].eviction_eligible = False
    vm = state.runtime_lifecycle
    vm.resident = True
    vm.configured_memory_bytes = 1024*MIB
    vm.checkpoint_local_anon_drop_bytes = 74*MIB
    c._record_runtime_release(vm, False, 60*MIB, .8)
    reader = c._memory_samples['first']['tool_admission']
    leaf = tmp_path / 'runtime'
    leaf.mkdir()
    (leaf / 'memory.numa_stat').write_text(f'inactive_anon N0={75*MIB} N2={300*MIB}\n')

    def resolve():
        assert not c._condition._is_owned()
        return ((leaf, 0),)

    reader.runtime = MemoryChargeSample(resolve)
    return c, ticket, state, reader


def test_first_runtime_only_reserves_measured_role_and_reprices_prewarm(tmp_path):
    c, ticket, state, _ = first_runtime(tmp_path)
    vm = state.runtime_lifecycle
    calls = []
    state.lifecycle.reserve_checkpoint = lambda **kw: pytest.fail('Tool reservation')
    state.lifecycle.checkpoint_and_evict = lambda: pytest.fail('Tool pause')
    state.pair_before_pause = lambda: calls.append('pid')
    state.runtime_before_pause = lambda: calls.append('delivery')

    def save():
        assert state.eviction_in_progress and state.lifecycle.resident
        assert c._pending_reclaim_locked('local') == 75*MIB
        assert c._pending_reclaim_locked('global') == 375*MIB
        assert c.blocked_creation({}) == 'incoming'
        calls.append('checkpoint')
        vm.resident = False
        return .71

    vm.checkpoint_and_evict = save
    c.on_pressure_pause = lambda s, t, r, why: calls.append((t, r))
    item = c.victim_plan('incoming', gap=100*MIB, creation=True)[0]
    assert item.selected_runtime is vm and item.retained_tool_local_bytes == 6*MIB
    assert c.evict_one_for_watermark(exclude='incoming', candidate=item, gap=100*MIB, ticket=ticket)
    assert calls == ['pid', 'delivery', 'checkpoint', (None, .71)]
    assert state.snapshot_victim_selection['primary_role'] == 'runtime'
    assert state.snapshot_victim_selection['estimated_bytes'] == 75*MIB
    assert not state.eviction_in_progress and not state.eviction_eligible and not c.demand.reclaiming
    assert state.runtime_saves == c.pause_count == 1 and state.lifecycle.resident
    assert c._runtime_release_mean[1024*MIB, False][0] == 67*MIB
    plan = c.prewarm_plan('first', 'request')
    assert [v['role'] for v in plan['estimates']] == ['runtime']
    assert plan['reservation_mib'] == 1024
    vm.resident = True
    assert c.prewarm_plan('first', 'request') is None


@pytest.mark.parametrize('change', ['shared', 'busy', 'reply', 'eta', 'smaller_gap',
                                    'saves', 'reader', 'runtime', 'progress'])
def test_runtime_only_rechecks_before_claim(tmp_path, change):
    c, ticket, state, _ = first_runtime(tmp_path)
    item = c.victim_plan('incoming', gap=100*MIB, creation=True)[0]
    assert item.selected_runtime is not None
    if change == 'shared':
        c.protect_shared_runtime('first')
    elif change == 'busy':
        c.set_tool_active('first', True)
    elif change == 'reply':
        c.complete_model_wait('first', 'request')
    elif change == 'eta':
        signal(c, sid='first', remaining_s=.1)
    elif change == 'saves':
        state.runtime_saves += 1
    elif change == 'reader':
        c._memory_samples['first'].pop('tool_admission')
    elif change == 'runtime':
        state.runtime_lifecycle.resident = False
    elif change == 'progress':
        c._progress_waiters.add(object())
    gap = 6*MIB if change == 'smaller_gap' else 100*MIB
    assert not c.evict_one_for_watermark(candidate=item, gap=gap, ticket=ticket)
    assert not state.eviction_in_progress and not c.demand.reclaiming and not c.pause_count


@pytest.mark.parametrize('change', ['reply', 'shared', 'imminent'])
def test_runtime_only_rechecks_after_pid_probe(tmp_path, change):
    c, ticket, state, _ = first_runtime(tmp_path)
    item = c.victim_plan('incoming', gap=100*MIB, creation=True)[0]
    assert item.selected_runtime is not None

    def probe():
        if change == 'reply':
            state.peer_restore_waiter = Event()
            response = pool.submit(c.complete_model_wait, 'first', 'request')
            assert state.peer_restore_waiter.wait(2) and not response.done()
        elif change == 'shared':
            state.shared_runtime = True
        else:
            signal(c, sid='first', remaining_s=.1)

    state.pair_before_pause = probe
    state.runtime_before_pause = lambda: pytest.fail('too late to pause')
    with ThreadPoolExecutor(1) as pool:
        assert not c.evict_one_for_watermark(candidate=item, gap=100*MIB, ticket=ticket)
    assert not state.eviction_in_progress and not c.demand.reclaiming and not c.pause_count
    assert state.lifecycle.resident and state.runtime_lifecycle.resident


@pytest.mark.parametrize('case', ['peer', 'repeat', 'shared', 'scope', 'small', 'progress',
                                  'no_local', 'slow_save', 'slow_resume', 'miss', 'no_history'])
def test_unprofitable_or_unavailable_runtime_keeps_tool_path(tmp_path, case):
    c, _, state, reader = first_runtime(tmp_path)
    if case == 'peer':
        reader.runtime = None
    elif case == 'repeat':
        state.runtime_saves = 1
        c._record_runtime_release(state.runtime_lifecycle, True, 80*MIB, .8)
    elif case == 'shared':
        state.shared_runtime = True
    elif case == 'no_local':
        (tmp_path/'runtime'/'memory.numa_stat').write_text(f'inactive_anon N0={2*MIB} N2={300*MIB}\n')
    elif case == 'miss':
        (tmp_path/'runtime'/'memory.numa_stat').unlink()
        (tmp_path/'runtime').rmdir()
    elif case == 'no_history':
        c._runtime_release_mean.clear()
    elif case in ('slow_save', 'slow_resume'):
        c.snapshot_costs.observe(c.snapshot_cost_key('first', 'runtime'),
                                 'checkpoint' if case == 'slow_save' else 'restore', 25.)
    if case in ('repeat', 'shared', 'small', 'scope', 'progress', 'no_history'):
        reader.runtime.resolve = lambda: pytest.fail('unnecessary Runtime read')
    plan = c.victim_plan('incoming', scope='global' if case == 'scope' else 'local',
                         gap=MIB if case == 'small' else 100*MIB, creation=case != 'progress')
    assert plan[0].selected_runtime is None and plan[0].estimates['local'] == 6*MIB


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
