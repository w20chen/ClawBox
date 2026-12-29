from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from clawbox.experiments.policy import AdmissionTimeout, MIB, PolicyCoordinator
from clawbox.experiments.spec import PolicySpec


class Lifecycle:
    resident = True

    def __init__(self):
        self.next_use = []

    def set_snapshot_next_use(self, deadline, revision=0, *, expires_at=None):
        self.next_use.append((deadline, revision, expires_at))


def coordinator(**options):
    options.setdefault('gpu_prewarm', 'eta')
    policy = PolicySpec(
        name="gpu", admission="predicted", reclamation="snapshot_pause",
        eviction="gpu_aware_pressure", restore="reactive", **options,
    )
    return PolicyCoordinator(policy, budget_mib=32, emergency_free_mib=0,
                             operation_headroom_mib=0)


def waiting(c, sid="session", rid="request"):
    c.register(sid, Lifecycle())
    c.register_runtime(sid, Lifecycle())
    c.begin_model_wait(sid, rid)


def forecast():
    return dict(event="response_forecast", role="A", engine_id="A",
                source="conditional_median_online_rate", forecast_protocol=2,
                target="native_response_ready", output_length_source="completed_responses",
                phase="decoding", remaining_s=1., valid_for_s=2.)


def signal(c, *, sid="session", rid="request", **fields):
    event = forecast()
    event.update(request_id=rid, session_id=sid, **fields)
    return c.observe_gpu_signal(sid, rid, event)


def test_runtime_promotion_publishes_learned_wait_then_forecast_and_cancellation(monkeypatch):
    from types import SimpleNamespace
    now = [10.]
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: now[0])
    coordinator_instance = coordinator(gpu_prewarm='off')
    waiting(coordinator_instance)
    state = coordinator_instance._sessions['session']
    runtime = state.runtime_lifecycle
    runtime.managed_snapshot_store = SimpleNamespace(runtime_warm_promotion=True)
    now[0] += 10
    coordinator_instance.complete_model_wait('session', 'request')
    coordinator_instance.begin_model_wait('session', 'next')
    assert runtime.next_use[-1] == (30., 3, 30.)
    signal(coordinator_instance, rid='next', remaining_s=5.)
    assert runtime.next_use[-1] == (25., 4, 22.)
    coordinator_instance.complete_model_wait('session', 'next')
    assert runtime.next_use[-1] == (None, 5, None)
    assert not state.lifecycle.next_use


def test_finished_request_does_not_queue_for_admission():
    c = coordinator()
    waiting(c)
    c.complete_model_wait("session", "request")
    with ThreadPoolExecutor(max_workers=1) as pool, c._condition:
        assert pool.submit(signal, c).result(timeout=1)["reason"] == "request_not_waiting"


def test_concurrent_signals_share_handoff_without_extending_validity(monkeypatch):
    c = coordinator()
    for sid in ("expired", "bad", "fresh"):
        waiting(c, sid)
    now = [10.]
    monkeypatch.setattr("clawbox.experiments.policy.time.monotonic", lambda: now[0])
    joined = Event()
    handoffs = []
    original = c.demand.progress_lock

    class Handoff:
        def __enter__(self):
            handoffs.append(1)
            assert joined.wait(2)
            now[0] += 3
            original.acquire()

        def __exit__(self, *_):
            original.release()

    class Batch(list):
        def append(self, item):
            super().append(item)
            if len(self) == 3:
                joined.set()

    monkeypatch.setattr(c.demand, "progress_lock", Handoff())
    monkeypatch.setattr(c, "_gpu_updates", Batch())
    with ThreadPoolExecutor(max_workers=3) as pool:
        expired = pool.submit(signal, c, sid="expired")
        invalid = pool.submit(signal, c, sid="bad", signal_sequence=-1)
        fresh = pool.submit(signal, c, sid="fresh", remaining_s=8., valid_for_s=5.)
        assert expired.result(timeout=3)["estimated_response_remaining_seconds"] is None
        with pytest.raises(ValueError, match="signal_sequence"):
            invalid.result(timeout=3)
        assert fresh.result(timeout=3)["estimated_response_remaining_seconds"] == 5.
        assert len(handoffs) == 1


def test_reclaim_uses_longest_fresh_response_eta(monkeypatch):
    now = [10.]
    monkeypatch.setattr("clawbox.experiments.policy.time.monotonic", lambda: now[0])
    c = coordinator(gpu_reclaim_min_remaining_seconds=3)
    for sid in ("unknown", "short", "long"):
        waiting(c, sid)
    signal(c, sid="short", remaining_s=5)
    signal(c, sid="long", remaining_s=20)
    victim = c.victim_for_restore("other")
    assert victim.session_id == "long"
    c.release_victim(victim)
    c.set_eviction_eligible("long", True)
    signal(c, sid="long", remaining_s=None, phase="blocked")
    assert c.victim_for_restore("other").session_id == "short"
    now[0] += 3
    assert c.victim_for_restore("other") is None


def _priced_tools(tmp_path, tools):
    from types import SimpleNamespace
    from clawbox.experiments.memory_charge import MemoryChargeSample
    from clawbox.experiments.spec import SnapshotTimingSpec
    c = coordinator(snapshot_timing=SnapshotTimingSpec(
        initial_checkpoint_seconds=1, initial_restore_seconds=1, prewarm_memory_budget_mib=4096))
    for sid, size, eta, cost in tools:
        waiting(c, sid)
        state = c._sessions[sid]
        state.lifecycle.template = sid
        state.lifecycle.sandbox_id = sid
        state.lifecycle.numa_borrower = SimpleNamespace(shared_node=2)
        state.lifecycle.checkpoint_and_evict = lambda: .1
        state.runtime_lifecycle.resident = False
        c.snapshot_costs.observe(c.snapshot_cost_key(sid, 'tool'), 'checkpoint', cost)
        signal(c, sid=sid, remaining_s=eta)
        leaf = tmp_path / sid
        leaf.mkdir()
        (leaf / 'memory.current').write_text(str(size + 3000*MIB))
        (leaf / 'memory.numa_stat').write_text(
            f'inactive_anon N0={size} N2={3000*MIB}\nactive_anon N0=0 N2=0\n'
            f'inactive_file N0={4000*MIB} N2=0\n')
        sample = MemoryChargeSample(lambda leaf=leaf: ((leaf, 0),))
        c.register_memory(sid, tool=sample, lifecycle=sample)
    return c


def test_local_victim_prices_only_home_anonymous_bytes_and_rechecks(tmp_path):
    c = _priced_tools(tmp_path, [
        ('tiny', 8192, 200, .01), ('large', 400*MIB, 120, 4),
        ('fast', 300*MIB, 100, 1), ('urgent', 500*MIB, 125, .1),
        ('imminent', 600*MIB, .1, .1)])
    plan = c.victim_plan('urgent', gap=450*MIB, limit=8)
    assert [v.state.session_id for v in plan] == ['fast', 'large']
    assert len(c.victim_plan('urgent', gap=299*MIB, limit=8)) == 1
    assert len(c.victim_plan('urgent', gap=800*MIB, limit=1)) == 1
    c.set_tool_active('fast', True)
    assert not c.evict_one_for_watermark(exclude='urgent', candidate=plan[0])
    assert c.evict_one_for_watermark(exclude='urgent')
    assert c._sessions['large'].snapshot_victim_selection['local_bytes'] == 400*MIB


def test_local_victim_sampling_outside_lock_and_stale_signal(tmp_path):
    c = _priced_tools(tmp_path, [('tool', 100*MIB, 120, 1)])
    reader = c._memory_samples['tool']['tool_admission']
    def sample(*_):
        assert not c._condition._is_owned()
        signal(c, sid='tool', remaining_s=.1)
        return {'local': 100*MIB, 'global': 100*MIB, 'shared_anon': 0}
    reader.reclaim_bytes = sample
    assert not c.evict_one_for_watermark()
    assert not c._sessions['tool'].eviction_in_progress


def test_local_victim_avoids_repeated_tiny_evictions(tmp_path):
    c = _priced_tools(tmp_path, [('tiny', 12288, 200, 1)])
    assert not c.evict_one_for_watermark()
    assert not c.pause_count


def test_net_release_prices_idle_warm_and_repeated_short_restores(tmp_path, monkeypatch):
    from clawbox.experiments.spec_types import SnapshotTier
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: 100.)
    coordinator = _priced_tools(tmp_path, [('short', 400*MIB, 10, 1), ('warm', 400*MIB, 50, 1),
                                         ('churn', 400*MIB, 50, 1), ('good', 300*MIB, 40, 1)])
    warm = coordinator._sessions['warm'].lifecycle
    warm.default_snapshot_tier = SnapshotTier.WARM
    warm.snapshot_reservation_bytes = 350*MIB
    churn = coordinator._sessions['churn']
    key = coordinator.snapshot_cost_key('churn', 'tool')
    for _ in range(3):
        churn.tool_evicted_at = 98.5
        coordinator.observe_restore_cost('churn', 'tool', key, 1., 0.)
    assert coordinator.victim_plan('')[0].state.session_id == 'good'
    assert coordinator.victim_plan('', tier=SnapshotTier.COLD)[0].state.session_id == 'warm'
    churn.short_restores.clear()
    assert coordinator.victim_plan('')[0].state is churn


def test_short_release_rechecked_at_claim_and_allowed_at_hard_limit(tmp_path, monkeypatch):
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: 100.)
    coordinator = _priced_tools(tmp_path, [('tool', 100*MIB, 10, 1)])
    coordinator.snapshot_costs.observe(coordinator.snapshot_cost_key('tool', 'tool'), 'queue', 2.)
    signal(coordinator, sid='tool', remaining_s=7.5)
    candidate = coordinator.victim_plan('')[0]
    assert candidate.window.idle_s == 1.
    signal(coordinator, sid='tool', remaining_s=7.4)
    assert not coordinator.evict_one_for_watermark(candidate=candidate)
    assert not coordinator.evict_one_for_watermark()
    coordinator.physical_sample = lambda: (coordinator.progress_budget_bytes, 0)
    assert coordinator.evict_one_for_watermark()
    assert coordinator._sessions['tool'].snapshot_victim_selection['effective_idle_seconds'] < 1.


def test_missing_local_sample_does_not_hide_measured_victim(tmp_path):
    c = _priced_tools(tmp_path, [('missing', 0, 200, 1), ('home', 200*MIB, 120, 1)])
    (tmp_path / 'missing' / 'memory.numa_stat').write_text('inactive_file N0=1\n')
    (tmp_path / 'missing' / 'memory.current').write_text(str(5000*MIB))
    assert c.victim_plan('')[0].state.session_id == 'home'
    assert c.victim_plan('', scope='global')[0].state.session_id == 'missing'
    del c._memory_samples['missing']
    assert c.victim_plan('')[0].state.session_id == 'home'


def test_rejected_live_borrow_targets_existing_borrower(tmp_path):
    from types import SimpleNamespace
    from test_numa_joint import controller
    from clawbox.experiments.snapshot_pool import WarmSnapshotPool
    c = _priced_tools(tmp_path, [('borrowed', 8192, 100, 1), ('other', 4096, 200, 1)])
    wm, _, events = controller('joint')
    wm.coordinator = c
    wm.shared_pool = WarmSnapshotPool(3*MIB, borrow_capacity_bytes=3*MIB)
    wm.shared_pool.reserve_borrow('borrowed', 3*MIB)
    wm.borrower.borrowed = lambda: ('borrowed',)
    tool = SimpleNamespace(sandbox_id='active',
                           borrow_shared=lambda: wm.shared_pool.reserve_borrow('active', MIB))
    assert wm._joint_relieve_pressure(context='active_progress', preferred_borrow=tool,
                                      exclude='active', reason='memory_admission') == 'reclaim'
    assert events[-1]['reason'] == 'borrow_capacity'
    assert c._sessions['borrowed'].snapshot_victim_selection['pressure_scope'] == 'warm'
    assert c._sessions['other'].snapshot_victim_selection is None
    # Only the lifecycle can release a loan, never the victim planner.
    assert wm.shared_pool.borrow_reservations() == {'borrowed': 3*MIB}


def test_requeued_restore_does_not_inherit_old_borrow_request(tmp_path):
    from test_numa_joint import controller
    c = _priced_tools(tmp_path, [('tiny', 4096, 120, 1)])
    wm, _, _ = controller('joint')
    wm.coordinator = c
    def blocked(info):
        info.update(gap_bytes=MIB, ticket=object())
        return 'urgent'
    c.blocked_restore = blocked
    wm._next_borrow_candidate = lambda **_: pytest.fail('stale borrow')
    assert wm._joint_relieve_pressure(context='demand_restore', exclude='urgent',
                                      deficit=dict(gap_bytes=MIB, ticket=object()),
                                      reason='restore_local_deficit') == 'wait'


def test_reclaim_distinguishes_local_global_and_warm(tmp_path):
    from test_numa_joint import controller
    c = _priced_tools(tmp_path, [('home', 400*MIB, 150, 1),
                                ('shared', 8192, 100, 1), ('borrowed', 8192, 110, 1)])
    (tmp_path / 'shared' / 'memory.current').write_text(str(4096*MIB))
    assert c.victim_plan('')[0].state.session_id == 'home'
    assert c.victim_plan('', scope='global')[0].state.session_id == 'shared'
    wm, calls, events = controller('joint')
    wm.coordinator = c
    assert wm._joint_relieve_pressure(context='global_reclaim', reason='memory_admission') == 'reclaim'
    assert calls == []
    assert c._sessions['shared'].snapshot_victim_selection['estimated_bytes'] == 4096*MIB
    reservations = {'borrowed': 3*MIB}
    assert c.victim_plan('borrowed', scope='warm', reservations=reservations) == []
    assert c.evict_one_for_watermark(scope='warm', reservations=reservations)
    selection = c._sessions['borrowed'].snapshot_victim_selection
    assert selection['pressure_scope'] == 'warm'
    assert selection['estimated_bytes'] == 3*MIB
    assert selection['shared_anon_bytes'] == 3000*MIB
    assert not c.demand.reclaiming


def test_inflight_claim_covers_only_remaining_gap_without_funding_admission(tmp_path):
    c = _priced_tools(tmp_path, [('first', 200*MIB, 160, 1), ('second', 150*MIB, 120, 1)])
    peer = PolicyCoordinator(c.policy, budget_mib=32, emergency_free_mib=0,
                             operation_headroom_mib=0, demand_scope='peer', demand_ledger=c.demand)
    started, finish = Event(), Event()
    first, second = c.victim_plan('', gap=300*MIB, limit=2)
    def pause():
        started.set()
        assert finish.wait(3)
        return .2
    first.state.lifecycle.checkpoint_and_evict = pause
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(c.evict_one_for_watermark, candidate=first, gap=200*MIB)
        try:
            assert started.wait(1)
            assert c.reclaim_pending('local', 200*MIB)
            assert not peer.reclaim_pending('local')
            assert peer.reclaim_pending('global', 200*MIB)
            assert c.victim_plan('', gap=200*MIB) == []
            assert not c.evict_one_for_watermark(candidate=second, gap=180*MIB)
            assert not c.evict_one_for_watermark(reason='model_wait')
            assert c.victim_plan('', gap=300*MIB)[0].state is second.state
            c.physical_sample = lambda: (32*MIB, 500*MIB)
            with pytest.raises(AdmissionTimeout):
                c.restore('urgent', 1, lambda: pytest.fail('estimated credit'), .02)
            assert not c.demand.claims
        finally:
            finish.set()
        assert future.result(timeout=1)
    assert not c.demand.reclaiming
    assert c.evict_one_for_watermark(candidate=second, gap=150*MIB)


def test_failed_pause_releases_reclaim_estimate_and_fence(tmp_path):
    c = _priced_tools(tmp_path, [('tool', 200*MIB, 160, 1)])
    state = c._sessions['tool']
    def fail():
        assert c.reclaim_pending('local')
        raise RuntimeError('injected pause failure')
    state.lifecycle.checkpoint_and_evict = fail
    with pytest.raises(RuntimeError, match='injected pause'):
        c.evict_one_for_watermark()
    assert not c.demand.reclaiming and not state.eviction_in_progress


def test_unregister_drops_session_reclaim_estimate(tmp_path):
    c = _priced_tools(tmp_path, [('tool', 200*MIB, 160, 1)])
    c.demand.reclaiming[c.demand_scope, 'tool'] = {
        'local': 200*MIB, 'global': 200*MIB, 'shared_anon': 0,
    }
    assert c.reclaim_pending('local', 200*MIB)
    c.unregister('tool')
    assert not c.reclaim_pending('local', 200*MIB)


def test_victim_reads_are_bounded_and_rotate(tmp_path):
    c = _priced_tools(tmp_path, [(str(i), 2*MIB, 120, 1) for i in range(24)])
    reads = set()
    for sid, readers in c._memory_samples.items():
        reader = readers['tool_admission']
        original = reader.reclaim_bytes
        def record(*args, sid=sid, original=original):
            reads.add(sid)
            return original(*args)
        reader.reclaim_bytes = record
    for i in range(1, 4):
        assert c.victim_plan('')
        assert len(reads) == 8*i


def test_victim_scan_reuses_pair_prices_and_preserves_order(tmp_path, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: 100.)
    coordinator = _priced_tools(tmp_path, [
        ('short', 100*MIB, 60, 1), ('first', 100*MIB, 80, 1),
        ('second', 100*MIB, 80, 1), ('expensive', 100*MIB, 100, 4),
        ('protected', 100*MIB, 1, 1), ('busy', 100*MIB, 200, 1)])
    for name in ('first', 'second', 'protected'):
        coordinator._sessions[name].lifecycle.template = 'short'
    coordinator.set_tool_active('busy', True)
    costs = coordinator.snapshot_costs
    runtime = coordinator.snapshot_cost_key('first', 'runtime')
    for owner, method in ((coordinator, '_snapshot_budget'), (coordinator, 'snapshot_cost_key'),
                          (costs, 'reclaim_costs'), (costs, 'estimate'), (costs, '_window')):
        monkeypatch.setattr(owner, method, Mock(wraps=getattr(owner, method)))

    plan = coordinator.victim_plan('', gap=500*MIB, limit=8)
    assert [item.state.session_id for item in plan] == ['first', 'second', 'short', 'expensive']
    assert coordinator._snapshot_budget.call_count == 2
    assert costs.estimate.call_count == costs._window.call_count == 0
    prices = [call.args[0] for call in costs.reclaim_costs.call_args_list]
    assert len(prices) == len(set(prices)) == 3
    keys = [call.args for call in coordinator.snapshot_cost_key.call_args_list]
    assert len(keys) == len(set(keys)) and ('protected', 'tool') not in keys
    assert not any(name == 'busy' for name, role in keys)

    costs.observe(runtime, 'ready', 120.)
    assert not coordinator.evict_one_for_watermark(candidate=plan[0])
    assert coordinator.victim_plan('') == []


@pytest.mark.parametrize('fail_first', [False, True])
def test_parallel_restore_gap_is_bounded_and_rechecks_ticket(tmp_path, fail_first):
    from threading import Barrier
    from test_numa_joint import controller
    from clawbox.experiments.policy import AdmissionRequest
    c = _priced_tools(tmp_path, [('first', 256*MIB, 160, 1),
                               ('second', 256*MIB, 140, 1), ('extra', 256*MIB, 120, 1)])
    wm, _, _ = controller('joint')
    wm.coordinator = c
    wm.shared_pool.snapshot_transfer_concurrency = 2
    ticket = object()
    c._waiter_requests[ticket] = AdmissionRequest('urgent', 512*MIB, 'restore', False)
    deficit = dict(gap_bytes=512*MIB, ticket=ticket)
    def blocked(info):
        info.update(deficit)
        return 'urgent'
    c.blocked_restore = blocked
    barrier = Barrier(2, timeout=3)
    def checkpoint():
        barrier.wait()
        return .1
    for state in c._sessions.values():
        state.lifecycle.checkpoint_and_evict = checkpoint
    if fail_first:
        def fail():
            barrier.wait()
            raise RuntimeError('parallel pause failed')
        c._sessions['first'].lifecycle.checkpoint_and_evict = fail
    with ThreadPoolExecutor(2) as pool:
        wm.reclaim_executor = pool
        assert wm._reclaim_restore_gap('urgent', 'restore_local_deficit', deficit)
    if fail_first:
        with pytest.raises(RuntimeError, match='parallel pause failed'):
            wm.stop()
    else:
        wm.stop()
    assert c.pause_count == (1 if fail_first else 2)
    assert not c.demand.reclaiming
    assert not c._sessions['extra'].snapshot_victim_selection
    c.blocked_restore = lambda info: None
    assert not wm._reclaim_restore_gap('urgent', 'restore_local_deficit', deficit)
    assert not any(s.eviction_in_progress for s in c._sessions.values())


def test_restore_gap_does_not_block_controller_on_slow_checkpoint(tmp_path):
    from threading import Event
    from test_numa_joint import controller
    c = _priced_tools(tmp_path, [('slow', 256*MIB, 160, 1)])
    wm, _, _ = controller('joint')
    wm.coordinator = c
    wm.shared_pool.snapshot_transfer_concurrency = 1
    from clawbox.experiments.policy import AdmissionRequest
    deficit = dict(gap_bytes=256*MIB, ticket=object())
    c._waiter_requests[deficit['ticket']] = AdmissionRequest('urgent', 256*MIB, 'restore', False)
    c.blocked_restore = lambda info: (info.update(deficit), 'urgent')[1]
    entered, release = Event(), Event()
    def checkpoint():
        entered.set()
        assert release.wait(3)
        return .1
    c._sessions['slow'].lifecycle.checkpoint_and_evict = checkpoint
    with ThreadPoolExecutor(1) as pool:
        wm.reclaim_executor = pool
        try:
            assert wm._reclaim_restore_gap('urgent', 'restore_local_deficit', deficit)
            assert entered.wait(1)
            assert c.pause_count == 0
            assert not wm._reclaim_restore_gap('urgent', 'restore_local_deficit', deficit)
        finally:
            release.set()
    wm.stop()
    assert c.pause_count == 1
    assert not c.demand.reclaiming



def creation_pressure(*, release=True):
    policy = coordinator(runtime_snapshot=False, reuse_paused_capacity=True).policy
    used = [30 * MIB]
    saved = []
    c = PolicyCoordinator(policy, budget_mib=32, progress_budget_mib=64,
                          emergency_free_mib=0, operation_headroom_mib=0,
                          physical_sample=lambda: (used[0], 64 * MIB),
                          on_pressure_pause=lambda s, *_: saved.append(s.snapshot_victim_selection))
    c.set_new_session_admission_blocked(True)

    def add(sid, local, eta, *, during_sample=None):
        waiting(c, sid)
        signal(c, sid=sid, remaining_s=eta)
        vm = c._sessions[sid].lifecycle

        def sample():
            if during_sample:
                during_sample()
            return 8 * MIB, local * MIB

        def pause():
            vm.resident = False
            if release:
                used[0] -= local * MIB
            return 0.01

        vm.checkpoint_and_evict = pause
        c.register_memory(sid, tool=sample, lifecycle=sample)

    return c, saved, add


def test_creation_targets_local_shortfall_before_longest_wait():
    c, saved, add = creation_pressure()
    add('shared', 0, 60)
    add('small', 1, 40)
    add('fits', 2, 15)
    assert not c.evict_one_for_watermark()  # No new pair is queued.
    info = {}
    c.acquire('new', 4, 1, wait_class='create', admission_info=info)
    assert info['after_pause_session'] == 'fits'
    assert len(saved) == 1
    assert saved[0]['gap_bytes'] == saved[0]['local_bytes'] == 2 * MIB
    assert saved[0]['eligible_bytes'] == 3 * MIB


def test_creation_rechecks_after_each_pause():
    c, saved, add = creation_pressure()
    add('short', 1, 10)
    add('long', 1, 20)
    c.acquire('new', 4, 1, wait_class='create')
    assert [e['gap_bytes'] for e in saved] == [2 * MIB, MIB]


def test_insufficient_local_relief_does_not_start_unproductive_checkpoints():
    c, saved, add = creation_pressure()
    add('small', 1, 30)
    add('remote', 0, 30)
    with pytest.raises(AdmissionTimeout):
        c.acquire('new', 4, 0, wait_class='create')
    assert not saved


def test_creation_never_uses_estimated_relief_as_credit():
    c, saved, add = creation_pressure(release=False)
    add('fits', 3, 20)
    with pytest.raises(AdmissionTimeout):
        c.acquire('new', 4, 0, wait_class='create')
    assert len(saved) == 1
    assert ('new', 'create') not in c.demand.claims


def test_creation_revalidates_forecast_after_reading_numa_charge():
    c, saved, add = creation_pressure()
    add('late', 3, 20, during_sample=lambda: c.complete_model_wait('late', 'request'))
    with pytest.raises(AdmissionTimeout):
        c.acquire('new', 4, 0, wait_class='create')
    assert not saved


@pytest.mark.parametrize("fields", [
    dict(remaining_s=None), dict(remaining_s=True), dict(remaining_s=-1),
    dict(remaining_s=float("nan")), dict(remaining_s=float("inf")),
    dict(valid_for_s=0), dict(valid_for_s=float("nan")),
    dict(signal_age_seconds=3), dict(phase="blocked"), dict(target="first_token"),
    dict(source="trace"), dict(output_length_source="unknown"),
    dict(forecast_protocol=1), dict(output_length_source="recorded_current_call"),
])
def test_unusable_forecast_cannot_reclaim_or_prewarm(fields):
    c = coordinator()
    waiting(c)
    signal(c, **fields)
    assert c.victim_for_restore("other") is None
    assert not c.wait_for_gpu_prewarm("session", "request")


@pytest.mark.parametrize("event", ["queued", "prefill_start", "first_token", "think_start", "think_end", "finish"])
def test_native_boundaries_do_not_invent_eta_or_trigger_full_restore(event):
    c = coordinator()
    waiting(c)
    assert not signal(c, event=event, remaining_s=30)["should_prewarm"]
    assert c.victim_for_restore("other") is None


def test_duplicate_forecast_does_not_renew_expiry(monkeypatch):
    now = [10.]
    monkeypatch.setattr("clawbox.experiments.policy.time.monotonic", lambda: now[0])
    c = coordinator()
    waiting(c)
    signal(c, remaining_s=30, signal_sequence=7)
    now[0] += 2
    assert signal(c, remaining_s=30, signal_sequence=7)["reason"] == "duplicate_or_stale_signal"
    assert c.victim_for_restore("other") is None


@pytest.mark.parametrize("invalidation", [
    dict(remaining_s=None, phase="blocked"), dict(remaining_s=30),
    dict(event="prefill_start"), dict(event="queued", layer="kv_transfer"),
])
def test_pending_prewarm_revalidates_before_claim(invalidation):
    c = coordinator()
    waiting(c)
    assert signal(c)["should_prewarm"]
    signal(c, **invalidation)
    assert not c.wait_for_gpu_prewarm("session", "request", claim=True)


def test_committed_prewarm_protects_residency_and_retries_deferred_tool():
    c = coordinator()
    waiting(c)
    assert signal(c)["should_prewarm"]
    assert c.wait_for_gpu_prewarm("session", "request", claim=True)
    signal(c, remaining_s=30)
    c.set_tool_active("session", False)
    assert c.victim_for_restore("other") is None
    assert signal(c)["should_prewarm"]
    c.complete_gpu_prewarm("session", "request")
    assert not signal(c)["should_prewarm"]
    c.complete_model_wait("session", "request")
    assert not signal(c)["accepted"]


def test_gpu_reclaim_preserves_tool_safety_and_request_binding():
    c = coordinator()
    waiting(c)
    assert not c.observe_gpu_signal("session", "request", {
        "session_id": "other", "event": "queued", "role": "A", "est_wait_s": 30,
    })["accepted"]
    assert c.victim_for_restore("other") is None
    signal(c, remaining_s=30)
    c.set_tool_active("session", True)
    assert c.victim_for_restore("other") is None


def test_gpu_prewarm_waits_for_claimed_checkpoint_without_blocking_its_release():
    c = coordinator()
    waiting(c)
    signal(c, remaining_s=30)
    victim = c.victim_for_restore("other")
    assert victim is not None
    assert signal(c, remaining_s=1.)["should_prewarm"]
    entered = Event()

    def wait():
        entered.set()
        return c.wait_for_gpu_prewarm("session", "request")

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(wait)
        assert entered.wait(1)
        assert not pending.done()
        c.release_victim(victim)
        assert pending.result(timeout=1)


def test_gpu_prewarm_wait_is_invalidated_by_model_completion():
    c = coordinator()
    waiting(c)
    signal(c, remaining_s=30)
    victim = c.victim_for_restore("other")
    signal(c, remaining_s=1.)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(c.wait_for_gpu_prewarm, "session", "request")
        completed = pool.submit(c.complete_model_wait, "session", "request")
        # complete_model_wait publishes response_ready before waiting for the
        # checkpoint to exit; both callbacks can then progress after release.
        with c._condition:
            assert c._condition.wait_for(lambda: c._sessions["session"].response_ready, timeout=1)
        c.release_victim(victim)
        assert not pending.result(timeout=1)
        completed.result(timeout=1)


def test_gpu_policy_does_not_change_wait_only_baseline():
    policy = PolicySpec(name="wait", admission="predicted", reclamation="snapshot_pause",
                        eviction="wait_aware_pressure", restore="reactive")
    c = PolicyCoordinator(policy, budget_mib=32, emergency_free_mib=0, operation_headroom_mib=0)
    waiting(c)
    assert not signal(c, remaining_s=1.)["accepted"]
    assert c.victim_for_restore("other").session_id == "session"


def test_alternating_queue_refresh_and_blocked_forecast_do_not_wake_waiters(monkeypatch):
    now = [100.]
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: now[0])
    c = coordinator()
    waiting(c)
    notifications = []
    monkeypatch.setattr(c._condition, 'notify_all', lambda: notifications.append(now[0]))
    first_queue = signal(c, event='queued', layer='kv_transfer')
    first_forecast = signal(c, phase='blocked', remaining_s=None)
    assert first_queue['phase_changed'] and first_forecast['should_recheck_pressure']
    assert len(notifications) == 2
    for _ in range(20):
        now[0] += .01
        queued = signal(c, event='queued', layer='kv_transfer')
        predicted = signal(c, phase='blocked', remaining_s=None)
        for result in (queued, predicted):
            assert result['accepted'] and not result['phase_changed']
            assert not result['should_recheck_pressure'] and not result['should_log']
            assert result['estimated_response_remaining_seconds'] is None
    assert len(notifications) == 2
    assert signal(c, event='queued', layer='decode')['phase_changed']
    assert len(notifications) == 3
    changed = signal(c, phase='decoding', remaining_s=30)
    assert changed['phase_changed'] and changed['should_recheck_pressure']
    assert len(notifications) == 4
    assert signal(c, remaining_s=1)['should_prewarm']
    assert len(notifications) == 5
    metrics = c.gpu_signal_metrics()
    assert metrics['progress_notifications'] == len(notifications)
    assert metrics['policy_log_records_suppressed'] >= 40


def test_queue_invalidation_and_forecast_thresholds_remain_effective(monkeypatch):
    now = [100.]
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: now[0])
    c = coordinator(gpu_reclaim_min_remaining_seconds=3)
    waiting(c)
    signal(c, event='queued', layer='queue')
    signal(c, phase='queued', remaining_s=30)
    # Even an unchanged queue phase retains the existing native-boundary
    # invalidation rule; diagnostics must record this eligibility crossing.
    queued = signal(c, event='queued', layer='queue')
    assert not queued['phase_changed'] and queued['should_log']
    assert queued['estimated_response_remaining_seconds'] is None
    refreshed = signal(c, phase='queued', remaining_s=30)
    assert not refreshed['phase_changed'] and refreshed['should_recheck_pressure']
    assert c.victim_for_restore('other') is not None


def test_next_use_deadline_is_age_adjusted_and_published_to_both_vms(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("clawbox.experiments.policy.time.monotonic", lambda: now[0])
    c = coordinator(snapshot_next_use_residency=True)
    waiting(c)
    state = c._sessions["session"]
    assert state.lifecycle.next_use[-1][0] is None
    assert state.runtime_lifecycle.next_use[-1][0] is None

    signal(c, remaining_s=20, signal_age_seconds=.5, signal_sequence=1)
    assert state.lifecycle.next_use[-1][0] == pytest.approx(119.5)
    assert state.runtime_lifecycle.next_use[-1][0] == pytest.approx(119.5)

    now[0] = 102
    signal(c, remaining_s=5, signal_sequence=2)
    assert state.lifecycle.next_use[-1][0] == pytest.approx(107)
    assert state.runtime_lifecycle.next_use[-1][0] == pytest.approx(107)

    signal(c, remaining_s=None, signal_sequence=3)
    assert state.lifecycle.next_use[-1][0] is None
    c.complete_model_wait("session", "request")
    assert state.runtime_lifecycle.next_use[-1][0] is None


@pytest.mark.parametrize('storage', ['uses_tool_warm', 'uses_encoded_storage'])
def test_storage_publishes_preparation_time_even_if_protected(monkeypatch, storage):
    from clawbox.experiments.spec import SnapshotTimingSpec
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: 100.)
    c = coordinator(snapshot_next_use_residency=True, snapshot_timing=SnapshotTimingSpec(
        initial_checkpoint_seconds=1, initial_restore_seconds=2,
        initial_queue_seconds=3, prewarm_memory_budget_mib=4096))
    waiting(c)
    vm = c._sessions['session'].lifecycle
    setattr(vm, storage, True)
    signal(c, remaining_s=20, signal_sequence=1)
    assert vm.next_use[-1][0] == 109.5
    signal(c, remaining_s=.1, signal_sequence=2)
    assert vm.next_use[-1][0] == 100.
    signal(c, remaining_s=None, signal_sequence=3)
    assert vm.next_use[-1][0] is None


def test_next_use_publication_is_outside_global_progress_lock():
    entered = Event()
    release = Event()

    class BlockingLifecycle(Lifecycle):
        def set_snapshot_next_use(self, deadline, revision=0, *, expires_at=None):
            if deadline is not None:
                entered.set()
                assert release.wait(1)
            super().set_snapshot_next_use(deadline, revision, expires_at=expires_at)

    c = coordinator(snapshot_next_use_residency=True)
    c.register("session", BlockingLifecycle())
    c.register_runtime("session", Lifecycle())
    c.begin_model_wait("session", "request")
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(signal, c, remaining_s=20)
        assert entered.wait(1)
        acquired = Event()

        def take_progress_lock():
            with c.demand.progress_lock:
                acquired.set()

        lock_user = executor.submit(take_progress_lock)
        assert acquired.wait(.1)
        release.set()
        assert pending.result(timeout=1)["accepted"]
        lock_user.result(timeout=1)
