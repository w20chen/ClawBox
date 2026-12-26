from types import SimpleNamespace

import pytest

from clawbox.experiments.measurements import observed_tool_concurrency
from clawbox.experiments.watermark import WatermarkController
from clawbox.experiments.policy import PressureCheckpointTimeout, PressureReclaimRejected
from clawbox.experiments.snapshot_pool import WarmSnapshotPool
from clawbox.experiments.snapshot_pool import SnapshotKey
from clawbox.experiments.numa_borrow import (
    NumaBorrowRecord, NumaBorrowUnavailable, NumaRebindIncomplete,
    NumaResidencyObservation,
)
from clawbox.experiments.spec import (
    ExperimentSpec, ReclamationPolicy, SnapshotTier,
    expand_matrix,
)
from test_experiments_v2 import raw_spec


def controller(mode, *, idle=False):
    events = []
    calls = []
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=28, local_memory_high_watermark_mib=32,
        local_memory_capacity_mib=36, memory_scheduling=mode,
        borrow_cooldown_seconds=5, return_cooldown_seconds=5),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    def evict(**_kwargs):
        calls.append('reclaim')
        return idle
    c = WatermarkController(arm, SimpleNamespace(
        set_new_session_admission_blocked=lambda _: None,
        evict_one_for_watermark=evict, reclaim_pending=lambda *_: False, blocked_demand_pressure=lambda: True),
        SimpleNamespace(tier_usage=lambda: (33*1024**2, 0, 33*1024**2),
                        pressure_usage=lambda local: (local, 100*1024**2)),
        SimpleNamespace(node_id='n0', shared_pool=WarmSnapshotPool(100*1024**2)),
        SimpleNamespace(write=events.append))
    c._borrow_one = lambda: calls.append('borrow') or True
    return c, calls, events


def test_joint_reclaims_idle_before_considering_borrow():
    c, calls, events = controller('joint', idle=True)
    c._sample_once(.2, False)
    assert calls == ['reclaim']
    assert events[-1]['action'] == 'reclaim'


def test_cutoff_during_reclaim_does_not_rank_a_new_borrow():
    c, calls, events = controller('joint')
    def reclaim(**kwargs):
        calls.append('reclaim')
        c.request_stop()
        return False
    c.coordinator.evict_one_for_watermark = reclaim
    c._sample_once(.2, False)
    assert calls == ['reclaim']
    assert events[-1]['reason'] == 'controller_stopping'
    assert events[-1]['attempted_actions'] == ['reclaim']


def test_joint_ranking_skips_busy_vm_without_waiting_for_teardown():
    from concurrent.futures import ThreadPoolExecutor
    from threading import RLock
    from clawbox.cube.lifecycle import CubeSandboxLifecycle, SandboxState
    c, _, _ = controller('joint')
    c.shared_pool = WarmSnapshotPool(10, borrow_capacity_bytes=10)
    c.borrower.borrowed = lambda: ()
    busy = object.__new__(CubeSandboxLifecycle)
    busy._lock = RLock()
    busy._state = SandboxState.RUNNING
    busy.sandbox_id = 'busy'
    busy.configured_memory_bytes = 1
    ready = SimpleNamespace(sandbox_id='ready', resident=True, configured_memory_bytes=1,
                            observe_borrow_candidate=lambda *, wait: SimpleNamespace(local_bytes=3))
    c.register('one', busy, ready)
    with ThreadPoolExecutor(1) as pool, busy._lock:
        assert pool.submit(c._next_borrow_candidate).result(timeout=2) is ready
        c.borrower.borrowed = lambda: ('busy',)
        assert not pool.submit(c._return_one, 0).result(timeout=2)


def test_cutoff_drains_sampler_and_tool_borrow_before_vm_cleanup():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    c, _, events = controller('joint')
    sampling, release_sample, borrowing, release_borrow = (Event() for _ in range(4))
    c.coordinator.restore_headroom = lambda *_: False
    c.borrower.borrowed = lambda: ()
    c.sampler.interval_s = .001

    def sample(*_):
        sampling.set()
        assert release_sample.wait(3)
        return False

    def borrow():
        borrowing.set()
        assert release_borrow.wait(3)
        return None

    vm = SimpleNamespace(sandbox_id='vm', borrow_shared=borrow)
    c._sample_once = sample
    c.start()
    with ThreadPoolExecutor(2) as pool:
        try:
            assert sampling.wait(3)
            active = pool.submit(c._record_borrow, vm, reason='tool')
            assert borrowing.wait(3)
            c.request_stop()
            drained = pool.submit(c.drain_placement)
            assert not drained.done()
            release_sample.set()
            c._thread.join(3)
            assert not c._thread.is_alive() and not drained.done()
        finally:
            release_sample.set()
            release_borrow.set()
        assert active.result(3) is False
        drained.result(3)
    # A stale candidate may now refer to an empty or reused pooled leaf.
    c.borrower.borrowed = lambda: pytest.fail('read after teardown')
    assert not c._record_borrow(vm, reason='stale')
    assert c._borrow_result.rejection == 'controller_stopping'
    assert not c.route_progress_to_shared(vm, 1, session_id='s')
    c.stop()
    assert not events


def test_cutoff_still_reports_controller_failure_on_final_stop():
    c, _, _ = controller('joint')
    c._error = RuntimeError('invalid cpuset')
    c.request_stop()
    c.drain_placement()
    with pytest.raises(RuntimeError, match='invalid cpuset'):
        c.stop()


def test_stopped_static_controller_does_not_require_one_more_borrow():
    c, _, _ = controller('static')
    c.arm.policy.reclamation = ReclamationPolicy.RESIDENT
    c.sampler.tier_usage = lambda: (c.hard, 0, c.hard)
    c._borrow_one = lambda: False
    with pytest.raises(RuntimeError, match='no borrowable VM'):
        c._sample_once(.2, True)
    c.request_stop()
    assert c._sample_once(.2, True)


def test_borrow_ranking_skips_unaffordable_vms_before_residency_reads():
    c, _, _ = controller('joint')
    c.shared_pool = WarmSnapshotPool(10, borrow_capacity_bytes=10)
    c.shared_pool.reserve(SnapshotKey('warm', 'tool', 1), 8)
    c.borrower.borrowed = lambda: ()
    reads = []

    def candidate(sandbox_id, configured, local):
        def observe(*, wait):
            reads.append(sandbox_id)
            return SimpleNamespace(local_bytes=local)
        return SimpleNamespace(sandbox_id=sandbox_id, resident=True,
                               configured_memory_bytes=configured,
                               observe_borrow_candidate=observe)

    large = candidate('large', 3, 100)
    small = candidate('small', 1, 20)
    other = candidate('other', 2, 10)
    c.register('one', large, small)
    c.register('two', other, SimpleNamespace(resident=False))
    assert c._next_borrow_candidate() is small
    assert reads == ['small', 'other']

    # Once capacity is exhausted, even the eligible VM files are untouched.
    c.shared_pool.reserve_borrow('new-borrow', 2)
    reads.clear()
    assert c._next_borrow_candidate() is None
    assert reads == []


def test_borrow_ranking_survives_quarantine_after_registry_snapshot():
    from threading import RLock
    from clawbox.cube.lifecycle import CubeSandboxLifecycle, SandboxState

    c, _, _ = controller('joint')
    c.shared_pool = WarmSnapshotPool(10, borrow_capacity_bytes=10)
    c.borrower.borrowed = lambda: ()
    quarantined = object.__new__(CubeSandboxLifecycle)
    quarantined._lock = RLock()
    quarantined._state = SandboxState.RUNNING
    quarantined.sandbox_id = 'failed-migration'
    quarantined.configured_memory_bytes = 1

    def observe_first(*, wait):
        # Both were resident when the controller built its candidate list.
        # A concurrent admission can quarantine the second before its read.
        assert quarantined.quarantine_incomplete_rebind()
        return SimpleNamespace(local_bytes=10)

    healthy = SimpleNamespace(sandbox_id='healthy', resident=True,
                              configured_memory_bytes=1,
                              observe_borrow_candidate=observe_first)
    c.register('one', healthy, quarantined)
    assert c._next_borrow_candidate() is healthy
    assert quarantined.state is SandboxState.UNKNOWN


def test_shared_guard_counts_current_cache_once_and_preexisting_warm_files():
    c, _, _ = controller('joint', idle=True)
    c.shared_pool = WarmSnapshotPool(
        100, borrow_capacity_bytes=100,
        external_shared_live_bytes=4, external_warm_bytes=2,
    )
    c.shared_pool.reserve_borrow('vm', 3)
    c.shared_pool.reserve(SnapshotKey('session', 'tool', 1), 91)
    c.sampler.tier_usage = lambda: (33*1024**2, 7, 33*1024**2+7)
    c._sample_once(.2, False)
    assert c.peak_shared_total_bytes == 100
    # New physical growth remains a hard failure, not an accounting waiver.
    c.sampler.tier_usage = lambda: (33*1024**2, 8, 33*1024**2+8)
    with pytest.raises(RuntimeError, match='external_warm=2'):
        c._sample_once(.2, True)


def test_shared_peak_includes_managed_snapshot_charge():
    c, _, _ = controller('joint', idle=True)
    c.shared_pool = WarmSnapshotPool(100, borrow_capacity_bytes=100)
    c.shared_pool.set_managed_store_charge(60)
    c.sampler.tier_usage = lambda: (33*1024**2, 10, 33*1024**2+10)
    c._sample_once(.2, False)
    assert c.peak_shared_total_bytes == 70


def test_borrow_candidate_can_reclaim_managed_storage_before_reserving():
    c, _, _ = controller('joint')
    pool = c.shared_pool = WarmSnapshotPool(100, borrow_capacity_bytes=100)
    pool.set_managed_store_charge(99)
    calls = []
    def reclaim(amount):
        calls.append(amount)
        pool.set_managed_store_charge(90)
    pool.managed_store_reclaim = reclaim
    c.borrower.borrowed = lambda: ()
    vm = SimpleNamespace(resident=True, sandbox_id='vm', configured_memory_bytes=3,
                         observe_borrow_candidate=lambda *, wait: SimpleNamespace(local_bytes=3))
    c.register('s', vm, SimpleNamespace(resident=False))
    assert pool.borrow_headroom_bytes == 1
    assert c._next_borrow_candidate() is vm
    pool.reserve_borrow('vm', vm.configured_memory_bytes)
    assert calls == [3] and pool.borrowed_bytes == 3


def test_managed_reclaim_includes_first_borrow_resident_headroom():
    pool = WarmSnapshotPool(100, borrow_capacity_bytes=100, borrow_resident_headroom_bytes=10)
    pool.set_managed_store_charge(95)
    requested = []
    def reclaim(amount):
        requested.append(amount)
        pool.set_managed_store_charge(100-amount)
    pool.managed_store_reclaim = reclaim
    pool.reserve_borrow('vm', 3)
    assert requested == [13]


def test_joint_checks_idle_reclaim_for_blocked_demand_below_high():
    c, calls, events = controller('joint', idle=True)
    c.sampler.tier_usage = lambda: (20*1024**2, 0, 20*1024**2)
    c._sample_once(.2, False)
    assert calls == ['reclaim']
    assert events[-1]['action'] == 'reclaim'


def test_joint_borrows_at_high_when_no_safe_idle_victim():
    c, calls, events = controller('joint')
    c._sample_once(.2, False)
    assert calls == ['reclaim', 'borrow']
    assert events[-1]['action'] == 'borrow'
    assert events[-1]['selection_policy'] == 'context-first'
    assert events[-1]['context'] == 'idle_reclaim'


def test_shared_migration_prevents_second_domain_scan_and_rebind():
    from concurrent.futures import ThreadPoolExecutor
    c, calls, _ = controller('joint')
    with ThreadPoolExecutor(1) as pool, c.shared_pool.rebind_lock:
        f = pool.submit(c._joint_relieve_pressure, context='active_progress',
                        preferred_borrow=SimpleNamespace(), reason='pressure')
        assert f.result(timeout=1) == 'wait'
    assert calls == []


@pytest.mark.parametrize('success', [True, False])
def test_blocked_restore_reclaims_then_falls_back_to_borrow(success):
    c, calls, events = controller('joint', idle=success)
    c._next_borrow_candidate = lambda *, exclude: 'candidate' if exclude == 'urgent' else None
    c._record_borrow = lambda vm, reason: calls.append(vm) or True
    action = c._joint_relieve_pressure(context='demand_restore', exclude='urgent',
                                       reason='restore_local_deficit')
    assert action == ('reclaim' if success else 'borrow')
    assert calls == (['reclaim'] if success else ['reclaim', 'candidate'])
    assert events[-1]['primary_action'] == 'reclaim'
    assert events[-1]['fallback_used'] is not success


def test_checkpoint_http_timeout_rejects_one_victim_without_killing_controller():
    class ApiError(RuntimeError):
        status_code = 408

    c, calls, events = controller('joint')
    c.coordinator.evict_one_for_watermark = lambda **_kwargs: (_ for _ in ()).throw(
        ApiError('HTTP 408')
    )

    assert c._joint_relieve_pressure(
        reason='test-pressure', context='idle_reclaim',
    ) == 'borrow'
    assert calls == ['borrow']
    assert c._error is None
    assert c.reclaim_rejection_count == 1
    assert c.checkpoint_timeout_count == 1
    assert events[0] == {
        'event': 'memory_pressure_reclaim_rejected',
        'compute_node': 'n0',
        'action': 'reclaim',
        'reason': 'test-pressure',
        'rejection_reason': 'cube_checkpoint_http_timeout',
        'status_code': 408,
        'error_type': 'ApiError',
        'error': 'HTTP 408',
        'controller_continues': True,
    }
    assert events[-1]['action'] == 'borrow'


def test_native_checkpoint_timeout_rejects_only_the_pressure_victim():
    c, calls, events = controller('joint')

    def timeout(**_kwargs):
        raise PressureCheckpointTimeout('victim: tool checkpoint g1: disk-0 drain timeout') from RuntimeError()

    c.coordinator.evict_one_for_watermark = timeout
    assert c._joint_relieve_pressure(reason='model_wait', context='idle_reclaim') == 'borrow'
    assert calls == ['borrow']
    assert c.checkpoint_timeout_count == c.reclaim_rejection_count == 1
    assert events[0]['rejection_reason'] == 'cube_checkpoint_native_timeout'
    assert 'victim' in events[0]['error'] and events[0]['controller_continues']


def test_stale_pressure_candidate_does_not_kill_shared_controller():
    c, calls, events = controller('joint')
    c.coordinator.evict_one_for_watermark = lambda **_kwargs: (_ for _ in ()).throw(
        PressureReclaimRejected('Runtime agent ended before pressure checkpoint')
    )

    assert c._joint_relieve_pressure(
        reason='test-pressure', context='idle_reclaim',
    ) == 'borrow'
    assert calls == ['borrow']
    assert c.reclaim_rejection_count == 1
    assert c.checkpoint_timeout_count == 0
    assert events[0]['rejection_reason'] == 'pressure_candidate_unavailable'
    assert events[0]['controller_continues'] is True


def test_non_timeout_checkpoint_failure_remains_controller_fatal():
    c, _, _ = controller('joint')
    c.coordinator.evict_one_for_watermark = lambda **_kwargs: (_ for _ in ()).throw(
        RuntimeError('snapshot accounting corrupt')
    )

    with pytest.raises(RuntimeError, match='snapshot accounting corrupt'):
        c._joint_relieve_pressure(
            reason='test-pressure', context='idle_reclaim',
        )


def test_concurrent_pressure_does_not_queue_behind_slow_borrow():
    c, calls, events = controller('joint')
    lifecycle = SimpleNamespace()
    c._borrow_lock.acquire()
    try:
        assert c._joint_relieve_pressure(
            preferred_borrow=lifecycle, context='active_progress',
            exclude='requester', reason='test-pressure',
        ) == 'wait'
    finally:
        c._borrow_lock.release()
    assert calls == []
    assert events[-1]['reason'] == 'borrow_in_progress'
    assert events[-1]['attempted_actions'] == []


@pytest.mark.parametrize('defer,borrow,expected', [
    (False, False, 'reclaim'), (True, False, 'defer'), (True, True, 'borrow'),
])
def test_predicted_high_guard_can_defer_to_actual_admission(defer, borrow, expected):
    c, calls, events = controller('joint', idle=True)
    c.arm.policy.defer_tool_reclaim = defer
    c.borrower.borrowed = lambda: ()
    c.progress_fits_below_low = lambda _: False
    c.coordinator.local_commitment_exceeds = lambda amount, limit: True
    c._record_borrow = lambda vm, reason: calls.append('borrow') or borrow
    assert c.route_progress_to_shared(
        SimpleNamespace(sandbox_id='vm', resident=True), 4, session_id='s') is borrow
    assert calls == (['borrow', 'reclaim'] if expected == 'reclaim' else ['borrow'])
    assert events[-1]['action'] == expected
    # A blocked admission still has its normal relief path.
    assert c._joint_relieve_pressure(context='active_progress', exclude='s',
                                     reason='memory_admission_or_model_wait') == 'reclaim'


def test_snapshot_only_never_borrows():
    c, calls, _ = controller('snapshot_only')
    c._sample_once(.2, False)
    assert calls == ['reclaim']


@pytest.mark.parametrize('mode', ['snapshot_only', 'local_only'])
def test_disabled_borrow_skips_candidate_scan(mode):
    c, calls, events = controller(mode)
    c.arm.resources.snapshot_destination = 'warm'
    c.coordinator.watermark_reclaim_candidate = lambda: None
    def unexpected_borrow_scan():
        pytest.fail('disabled borrowing must not inspect live VM candidates')
    c._next_borrow_candidate = unexpected_borrow_scan
    assert c._joint_relieve_pressure(
        preferred_borrow=SimpleNamespace(), context='active_progress',
        exclude='requester', reason='test-pressure') == 'wait'
    assert calls == ['reclaim']
    assert events[-1]['attempted_actions'] == ['reclaim']


def test_snapshot_watermarks_work_without_a_live_borrower():
    original, calls, events = controller('snapshot_only', idle=True)
    blocked = []
    original.coordinator.set_new_session_admission_blocked = blocked.append
    c = WatermarkController(original.arm, original.coordinator, original.sampler,
                            None, original.events, shared_pool=WarmSnapshotPool(100*1024**2),
                            node_id='node0')
    assert c._sample_once(.2, False) is True
    assert blocked == [True] and calls == ['reclaim']
    assert events[0]['compute_node'] == 'node0'
    assert c.route_progress_to_shared(
        SimpleNamespace(), 100, session_id='session',
    ) is False
    c.sampler.tier_usage = lambda: (27*1024**2, 0, 27*1024**2)
    assert c._sample_once(.2, True) is False
    assert blocked == [True, False]


def test_snapshot_only_preserves_managed_capacity_with_disk_staging():
    raw = raw_spec()
    raw['policies'] = [raw['policies'][1]]
    raw['resources'].update(memory_scheduling='snapshot_only',
        warm_memory_capacity_mib=8192, warm_snapshot_root='/warm',
        snapshot_mechanism='incremental-cow', snapshot_storage='tiered')
    spec = ExperimentSpec.model_validate(raw)
    arms = expand_matrix(spec)
    assert all(a.resources.warm_memory_capacity_mib == 8192 for a in arms)
    assert all(a.resources.default_snapshot_tier is SnapshotTier.COLD for a in arms)
    assert expand_matrix(spec)[0].resources.warm_memory_capacity_mib == 8192
    # The existing static non-oracle SSD baseline retains its former semantics.
    raw['resources'].update(memory_scheduling='static', snapshot_storage='tiered')
    assert all(a.resources.warm_memory_capacity_mib == 8192
               for a in expand_matrix(ExperimentSpec.model_validate(raw)))


@pytest.mark.parametrize('missing', ['warm_snapshot_root', 'cold_snapshot_root'])
def test_snapshot_only_validates_both_destinations_before_running(missing):
    raw = raw_spec()
    raw['policies'] = [raw['policies'][1]]
    raw['resources'].update(memory_scheduling='snapshot_only',
        snapshot_mechanism='incremental-cow', warm_memory_capacity_mib=8192,
        warm_snapshot_root='/warm', cold_snapshot_root='/cold')
    raw['resources'][missing] = None
    with pytest.raises(ValueError, match=missing):
        ExperimentSpec.model_validate(raw)


def test_joint_waits_when_no_capacity_or_candidate():
    c, _, events = controller('joint')
    c._borrow_one = lambda: False
    c._sample_once(.2, False)
    assert events[-1]['action'] == 'wait'


def test_removed_memory_cost_model_rejected_by_worker():
    raw = raw_spec()
    raw['resources']['memory_action_costs'] = {}
    with pytest.raises(ValueError, match='memory_action_costs'):
        ExperimentSpec.model_validate(raw)


def test_describe_exposes_joint_return_cooldown():
    raw = raw_spec()
    raw['policies'] = [raw['policies'][1]]
    raw['resources'].update(
        memory_scheduling='joint', pool_memory_budget_mib=100000,
        local_memory_low_watermark_mib=90000,
        local_memory_high_watermark_mib=100000,
        local_memory_capacity_mib=110000,
        shared_memory_borrow_limit_mib=8000,
        warm_memory_capacity_mib=16000,
        local_numa_node=0, warm_numa_node=1,
        warm_snapshot_root='/warm', cold_snapshot_root='/cold',
        return_cooldown_seconds=7,
    )
    overview = ExperimentSpec.model_validate(raw).resources.model_dump(mode="json")
    assert overview['return_cooldown_seconds'] == 7


def test_active_progress_borrows_requester_before_checkpoint_fallback():
    gib = 1024**3
    events = []
    pool = WarmSnapshotPool(32*gib, borrow_capacity_bytes=16*gib)
    borrowed = set()

    class Borrower:
        node_id = 'node0'
        shared_node = 2
        shared_pool = pool
        def borrowed(self):
            return tuple(borrowed)
        def allocates_shared(self, sandbox_id):
            return sandbox_id in borrowed

    class Lifecycle:
        sandbox_id = 'tool-1'
        role = 'tool'
        resident = True
        configured_memory_bytes = 4*gib
        def borrow_shared(self):
            pool.reserve_borrow(self.sandbox_id, self.configured_memory_bytes)
            borrowed.add(self.sandbox_id)
            return NumaBorrowRecord(
                self.sandbox_id, '/cg/tool-1', self.configured_memory_bytes,
                0, 2, 1, 2, .1, 4*gib, 4*gib, 0, 0,
            )

    reclaim_calls = []
    coordinator = SimpleNamespace(
        evict_one_for_watermark=lambda **_kwargs: reclaim_calls.append(True) or True,
        watermark_reclaim_candidate=lambda: {
            'session_id': 'idle-1', 'configured_bytes': 4*gib, 'vm_count': 1,
            'snapshot_reservation_bytes': 5*gib,
            'predicted_idle_seconds_remaining': 10,
        },
    )
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=28*1024,
        local_memory_high_watermark_mib=32*1024,
        local_memory_capacity_mib=36*1024,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    c = WatermarkController(
        arm, coordinator, SimpleNamespace(), Borrower(),
        SimpleNamespace(write=events.append),
    )
    assert c._joint_relieve_pressure(
        preferred_borrow=Lifecycle(), context='active_progress',
        exclude='requester', reason='test_pressure',
    ) == 'borrow'
    assert reclaim_calls == []
    decision = events[-1]
    assert decision['selection_policy'] == 'context-first'
    assert decision['context'] == 'active_progress'
    assert decision['primary_action'] == 'borrow'
    assert decision['attempted_actions'] == ['borrow']
    assert decision['fallback_used'] is False


def test_active_borrow_failure_falls_back_once_and_excludes_requester():
    gib = 1024**3
    pool = WarmSnapshotPool(8*gib, borrow_capacity_bytes=8*gib)
    events, reclaims = [], []
    coordinator = SimpleNamespace(
        evict_one_for_watermark=lambda **kwargs: reclaims.append(kwargs) or True,
    )
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=28*1024,
        local_memory_high_watermark_mib=32*1024,
        local_memory_capacity_mib=36*1024,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    borrower = SimpleNamespace(
        node_id='node0', shared_pool=pool, borrowed=lambda: (),
        allocates_shared=lambda _sandbox_id: False,
    )
    c = WatermarkController(
        arm, coordinator, SimpleNamespace(), borrower,
        SimpleNamespace(write=events.append),
    )
    lifecycle = SimpleNamespace(
        sandbox_id='requester-tool', role='tool',
        borrow_shared=lambda: (_ for _ in ()).throw(
            NumaBorrowUnavailable('no shared capacity')
        ),
    )
    assert c._joint_relieve_pressure(
        preferred_borrow=lifecycle, context='active_progress',
        exclude='requester', reason='test_pressure',
    ) == 'reclaim'
    assert reclaims == [{'exclude': 'requester', 'tier': None, 'reason': 'test_pressure'}]
    assert events[0]['event'] == 'shared_memory_borrow_rejected'
    decision = events[-1]
    assert decision['attempted_actions'] == ['borrow', 'reclaim']
    assert decision['fallback_used'] is True


def test_low_watermark_returns_only_shared_residency_that_fits_below_high():
    mib = 1024**2
    pool = WarmSnapshotPool(128*mib, borrow_capacity_bytes=64*mib)
    events = []
    observation = NumaResidencyObservation(
        sandbox_id='tool-1', cgroup='/cg/tool-1', effective_mems='2',
        local_bytes=4*mib, shared_bytes=8*mib, other_numa_bytes=0,
        unattributed_bytes=0, charged_bytes=12*mib, reserved_bytes=16*mib,
        observed_unix_s=1,
    )

    class Borrower:
        node_id = 'node0'
        shared_node = 2
        shared_pool = pool
        def borrowed(self):
            return ('tool-1',)
        def residency(self, sandbox_id):
            assert sandbox_id == 'tool-1'
            return observation

    class Lifecycle:
        sandbox_id = 'tool-1'
        role = 'tool'
        resident = True
        configured_memory_bytes = 16*mib
        def observe_borrow_candidate(self, *, wait):
            return observation
        def return_local_memory(self):
            return NumaBorrowRecord(
                self.sandbox_id, '/cg/tool-1', 16*mib, 2, 0,
                1, 2, .2, 4*mib, 12*mib, 8*mib, 0,
                reservation_released=True,
                physical_effect='local_policy_restored_reservation_released',
            )

    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=20,
        local_memory_high_watermark_mib=32,
        local_memory_capacity_mib=36,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    c = WatermarkController(
        arm, SimpleNamespace(claim_memory_return=lambda _: True,
                             release_memory_return=lambda _: None),
        SimpleNamespace(), Borrower(),
        SimpleNamespace(write=events.append),
    )
    c.register('session-1', Lifecycle(), SimpleNamespace(
        sandbox_id='runtime-1', resident=False,
    ))
    assert c._return_one(25*mib) is False
    assert c._return_one(20*mib) is True
    assert c.return_count == 1 and c.return_release_count == 1
    assert events[-2]['event'] == 'shared_memory_returned'
    assert events[-1]['action'] == 'return'


def test_low_watermark_does_not_return_a_tool_with_inflight_growth():
    mib = 1024**2
    pool = WarmSnapshotPool(128*mib, borrow_capacity_bytes=64*mib)
    observation = NumaResidencyObservation(
        sandbox_id='tool-1', cgroup='/cg/tool-1', effective_mems='2',
        local_bytes=0, shared_bytes=mib, other_numa_bytes=0,
        unattributed_bytes=0, charged_bytes=mib, reserved_bytes=4*mib,
        observed_unix_s=1,
    )

    class Lifecycle:
        sandbox_id = 'tool-1'
        role = 'tool'
        resident = True
        returned = False
        def observe_borrow_candidate(self, *, wait):
            return observation
        def return_local_memory(self):
            self.returned = True
            return NumaBorrowRecord(
                self.sandbox_id, '/cg/tool-1', 4*mib, 2, 0,
                1, 2, .1, 0, mib, 0, mib,
                reservation_released=True,
                physical_effect='local_policy_restored_reservation_released',
            )

    from clawbox.experiments.policy import PolicyCoordinator
    from clawbox.experiments.spec import PolicySpec
    policy = PolicySpec(name='joint', admission='predicted',
                        reclamation='snapshot_pause',
                        eviction='wait_aware_pressure', restore='reactive')
    coordinator = PolicyCoordinator(
        policy, budget_mib=16, progress_budget_mib=18,
        emergency_free_mib=0, operation_headroom_mib=1,
        physical_sample=lambda: (10*mib, 100*mib),
    )
    lifecycle = Lifecycle()
    coordinator.register('session-1', lifecycle)
    coordinator.begin_tool_admission('session-1', 4, 0, total_mib=4)
    borrower = SimpleNamespace(
        node_id='node0', shared_node=2, shared_pool=pool,
        borrowed=lambda: ('tool-1',),
    )
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=12,
        local_memory_high_watermark_mib=16,
        local_memory_capacity_mib=18,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    controller = WatermarkController(
        arm, coordinator, SimpleNamespace(), borrower,
        SimpleNamespace(write=lambda event: None),
    )
    controller.register('session-1', lifecycle, SimpleNamespace(
        sandbox_id='runtime-1', resident=False,
    ))

    assert controller._return_one(10*mib) is False
    assert not lifecycle.returned
    coordinator.release('session-1', 4)
    coordinator.set_tool_active('session-1', False)
    assert controller._return_one(10*mib) is True
    assert lifecycle.returned


def test_low_watermark_releases_return_claim_when_return_fails():
    mib = 1024**2
    calls = []
    pool = WarmSnapshotPool(128*mib, borrow_capacity_bytes=64*mib)

    class Lifecycle:
        sandbox_id = 'tool-1'
        role = 'tool'
        resident = True
        def observe_borrow_candidate(self, *, wait):
            return NumaResidencyObservation(
                sandbox_id=self.sandbox_id, cgroup='/cg/tool-1', effective_mems='2',
                local_bytes=0, shared_bytes=mib, other_numa_bytes=0,
                unattributed_bytes=0, charged_bytes=mib, reserved_bytes=mib,
                observed_unix_s=1,
            )
        def return_local_memory(self):
            raise RuntimeError('return failed')

    coordinator = SimpleNamespace(
        claim_memory_return=lambda session_id: calls.append(('claim', session_id)) or True,
        release_memory_return=lambda session_id: calls.append(('release', session_id)),
    )
    borrower = SimpleNamespace(
        node_id='node0', shared_node=2, shared_pool=pool,
        borrowed=lambda: ('tool-1',),
    )
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=12,
        local_memory_high_watermark_mib=16,
        local_memory_capacity_mib=18,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    controller = WatermarkController(
        arm, coordinator, SimpleNamespace(), borrower,
        SimpleNamespace(write=lambda event: None),
    )
    controller.register('session-1', Lifecycle(), SimpleNamespace(
        sandbox_id='runtime-1', resident=False,
    ))

    with pytest.raises(RuntimeError, match='return failed'):
        controller._return_one(10*mib)

    assert calls == [('claim', 'session-1'), ('release', 'session-1')]


def test_incomplete_return_rebind_quarantines_vm_and_keeps_controller_healthy():
    mib = 1024**2
    calls = []
    events = []
    pool = WarmSnapshotPool(128*mib, borrow_capacity_bytes=64*mib)

    class Lifecycle:
        sandbox_id = 'tool-1'
        role = 'tool'
        resident = True
        def observe_borrow_candidate(self, *, wait):
            return NumaResidencyObservation(
                sandbox_id=self.sandbox_id, cgroup='/cg/tool-1', effective_mems='2',
                local_bytes=0, shared_bytes=mib, other_numa_bytes=0,
                unattributed_bytes=0, charged_bytes=mib, reserved_bytes=mib,
                observed_unix_s=1,
            )
        def return_local_memory(self):
            raise NumaRebindIncomplete('return migration outcome is uncertain')
        def quarantine_incomplete_rebind(self):
            calls.append(('quarantine', self.sandbox_id))
            self.resident = False
            return True

    coordinator = SimpleNamespace(
        claim_memory_return=lambda session_id: calls.append(('claim', session_id)) or True,
        release_memory_return=lambda session_id: calls.append(('release', session_id)),
    )
    borrower = SimpleNamespace(
        node_id='node0', shared_node=2, shared_pool=pool,
        borrowed=lambda: ('tool-1',),
    )
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=12,
        local_memory_high_watermark_mib=16,
        local_memory_capacity_mib=18,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    controller = WatermarkController(
        arm, coordinator, SimpleNamespace(), borrower,
        SimpleNamespace(write=events.append),
    )
    controller.register('session-1', Lifecycle(), SimpleNamespace(
        sandbox_id='runtime-1', resident=False,
    ))

    assert controller._return_one(10*mib) is False
    assert controller._error is None
    assert calls == [
        ('claim', 'session-1'),
        ('quarantine', 'tool-1'),
        ('release', 'session-1'),
    ]
    assert events == [{
        'event': 'shared_memory_return_rejected',
        'role': 'tool',
        'reason': 'return_rebind_incomplete',
        'sandbox_id': 'tool-1',
        'error': 'return migration outcome is uncertain',
        'quarantined': True,
        'reservation_retained': True,
    }]


def test_low_watermark_runtime_return_does_not_use_tool_coordination():
    mib = 1024**2
    pool = WarmSnapshotPool(128*mib, borrow_capacity_bytes=64*mib)

    class Lifecycle:
        sandbox_id = 'runtime-1'
        role = 'runtime'
        resident = True
        def observe_borrow_candidate(self, *, wait):
            return NumaResidencyObservation(
                sandbox_id=self.sandbox_id, cgroup='/cg/runtime-1', effective_mems='2',
                local_bytes=0, shared_bytes=mib, other_numa_bytes=0,
                unattributed_bytes=0, charged_bytes=mib, reserved_bytes=mib,
                observed_unix_s=1,
            )
        def return_local_memory(self):
            return NumaBorrowRecord(
                self.sandbox_id, '/cg/runtime-1', mib, 2, 0,
                1, 2, .1, 0, mib, 0, mib,
                reservation_released=True,
                physical_effect='local_policy_restored_reservation_released',
            )

    coordinator = SimpleNamespace(
        claim_memory_return=lambda _session_id: pytest.fail(
            'Runtime return must not use Tool coordination'
        ),
        release_memory_return=lambda _session_id: pytest.fail(
            'Runtime return must not use Tool coordination'
        ),
    )
    borrower = SimpleNamespace(
        node_id='node0', shared_node=2, shared_pool=pool,
        borrowed=lambda: ('runtime-1',),
    )
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=12,
        local_memory_high_watermark_mib=16,
        local_memory_capacity_mib=18,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    controller = WatermarkController(
        arm, coordinator, SimpleNamespace(), borrower,
        SimpleNamespace(write=lambda event: None),
    )
    controller.register('session-1', SimpleNamespace(
        sandbox_id='tool-1', resident=True,
    ), Lifecycle())

    assert controller._return_one(10*mib) is True


def test_low_watermark_does_not_return_an_already_local_residual_again():
    mib = 1024**2
    pool = WarmSnapshotPool(128*mib, borrow_capacity_bytes=64*mib)

    class Borrower:
        node_id = 'node0'
        shared_node = 2
        shared_pool = pool
        def borrowed(self):
            return ('tool-1',)
        def residency(self, sandbox_id):
            return NumaResidencyObservation(
                sandbox_id=sandbox_id, cgroup='/cg/tool-1',
                effective_mems='0', local_bytes=12*mib,
                shared_bytes=1, other_numa_bytes=0,
                unattributed_bytes=0, charged_bytes=12*mib,
                reserved_bytes=16*mib, observed_unix_s=1,
            )

    class Lifecycle:
        sandbox_id = 'tool-1'
        role = 'tool'
        resident = True
        configured_memory_bytes = 16*mib
        def observe_borrow_candidate(self, *, wait):
            return NumaResidencyObservation(
                sandbox_id=self.sandbox_id, cgroup='/cg/tool-1',
                effective_mems='0', local_bytes=12*mib,
                shared_bytes=1, other_numa_bytes=0,
                unattributed_bytes=0, charged_bytes=12*mib,
                reserved_bytes=16*mib, observed_unix_s=1,
            )
        def return_local_memory(self):
            raise AssertionError('an already-LOCAL VM must not be returned again')

    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=20,
        local_memory_high_watermark_mib=32,
        local_memory_capacity_mib=36,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    controller = WatermarkController(
        arm, SimpleNamespace(claim_memory_return=lambda _: True,
                             release_memory_return=lambda _: None),
        SimpleNamespace(), Borrower(),
        SimpleNamespace(write=lambda event: None),
    )
    controller.register('session-1', Lifecycle(), SimpleNamespace(
        sandbox_id='runtime-1', resident=False,
    ))

    assert controller._return_one(20*mib) is False
    assert controller.return_count == 0


def test_low_watermark_ignores_lifecycle_removed_after_registry_snapshot():
    """Normal session cleanup must not kill the shared policy controller."""
    mib = 1024**2
    pool = WarmSnapshotPool(128*mib, borrow_capacity_bytes=64*mib)

    class Lifecycle:
        sandbox_id = 'tool-1'
        role = 'tool'
        resident = True
        configured_memory_bytes = 16*mib
        def observe_borrow_candidate(self, *, wait):
            return None
        def return_local_memory(self):
            raise AssertionError('a removed lifecycle cannot be returned')

    borrower = SimpleNamespace(
        node_id='node0', shared_node=2, shared_pool=pool,
        borrowed=lambda: ('tool-1',),
    )
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=20,
        local_memory_high_watermark_mib=32,
        local_memory_capacity_mib=36,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    controller = WatermarkController(
        arm, SimpleNamespace(claim_memory_return=lambda _: True,
                             release_memory_return=lambda _: None),
        SimpleNamespace(), borrower,
        SimpleNamespace(write=lambda event: None),
    )
    controller.register('session-1', Lifecycle(), SimpleNamespace(
        sandbox_id='runtime-1', resident=False,
    ))

    assert controller._return_one(20*mib) is False
    assert controller._error is None


def test_snapshot_policies_cannot_be_labeled_local_only():
    raw = raw_spec()
    raw['resources']['memory_scheduling'] = 'local_only'
    raw['policies'][0].update(reclamation='snapshot_pause', eviction='wait_aware_pressure', restore='reactive')
    with pytest.raises(ValueError, match='local_only'):
        ExperimentSpec.model_validate(raw)


def test_transfer_timeout_and_failure_release_slot():
    pool = WarmSnapshotPool(100, transfer_concurrency=1, transfer_timeout_seconds=.01)
    with pool.transfer('checkpoint'):
        with pytest.raises(TimeoutError):
            with pool.transfer('rebind'):
                pytest.fail('overcommitted transfer slots')
    with pytest.raises(ValueError):
        with pool.transfer('restore'):
            raise ValueError('injected VMM failure')
    with pool.transfer('spill'):
        assert sum(pool.snapshot()['active_transfers'].values()) == 1
    assert sum(pool.snapshot()['active_transfers'].values()) == 0


def test_rebind_timeout_is_a_recoverable_borrow_rejection():
    events = []
    pool = WarmSnapshotPool(100, borrow_capacity_bytes=100)
    borrower = SimpleNamespace(
        node_id='node0', shared_pool=pool, borrowed=lambda: (),
        allocates_shared=lambda _sandbox_id: False,
    )
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=20,
        local_memory_high_watermark_mib=32,
        local_memory_capacity_mib=36,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    controller = WatermarkController(
        arm, SimpleNamespace(), SimpleNamespace(), borrower,
        SimpleNamespace(write=events.append),
    )
    lifecycle = SimpleNamespace(
        sandbox_id='tool-1', role='tool',
        borrow_shared=lambda: (_ for _ in ()).throw(
            NumaBorrowUnavailable('timed out updating cpuset.mems')
        ),
    )

    assert controller._record_borrow(lifecycle, reason='pressure') is False
    assert controller._borrow_result.rejection == 'borrow_rebind_unavailable'
    assert events == [{
        'event': 'shared_memory_borrow_rejected',
        'role': 'tool',
        'reason': 'borrow_rebind_unavailable',
        'sandbox_id': 'tool-1',
        'error': 'timed out updating cpuset.mems',
    }]


def test_incomplete_rebind_quarantines_one_vm_without_failing_controller():
    events = []
    pool = WarmSnapshotPool(100, borrow_capacity_bytes=100)
    borrower = SimpleNamespace(
        node_id='node0', shared_pool=pool, borrowed=lambda: ('tool-1',),
        allocates_shared=lambda _sandbox_id: False,
    )
    arm = SimpleNamespace(resources=SimpleNamespace(
        local_memory_low_watermark_mib=20,
        local_memory_high_watermark_mib=32,
        local_memory_capacity_mib=36,
        memory_scheduling='joint', borrow_cooldown_seconds=0,
        return_cooldown_seconds=0),
        policy=SimpleNamespace(reclamation=ReclamationPolicy.SNAPSHOT_PAUSE))
    controller = WatermarkController(
        arm, SimpleNamespace(), SimpleNamespace(), borrower,
        SimpleNamespace(write=events.append),
    )
    quarantined = []
    lifecycle = SimpleNamespace(
        sandbox_id='tool-1', role='tool',
        borrow_shared=lambda: (_ for _ in ()).throw(
            NumaRebindIncomplete('migration outcome is uncertain')
        ),
        quarantine_incomplete_rebind=lambda: quarantined.append(True) or True,
    )

    assert controller._record_borrow(lifecycle, reason='pressure') is False
    assert controller._error is None
    assert controller._borrow_result.rejection == 'borrow_rebind_incomplete'
    assert quarantined == [True]
    assert events == [{
        'event': 'shared_memory_borrow_rejected',
        'role': 'tool',
        'reason': 'borrow_rebind_incomplete',
        'sandbox_id': 'tool-1',
        'error': 'migration outcome is uncertain',
        'quarantined': True,
        'reservation_retained': True,
    }]


def test_tool_concurrency_counts_overlapping_intervals_not_agents():
    sessions = [{'timeline': {'recorded_time_spans': [
        {'name': 'tool.operation', 'start_unix_s': start, 'end_unix_s': end}]}}
        for start, end in [(1, 3), (2, 4), (4, 5)]]
    result = observed_tool_concurrency(sessions)
    assert result['peak'] == 2
    assert result['mean_over_tool_window'] == 1.25
    assert result['interval_count'] == 3
    assert observed_tool_concurrency([])['peak'] is None


def test_agent_tool_concurrency_excludes_backend_maintenance():
    sessions = [{'timeline': {'recorded_time_spans': [
        {'name': 'tool.operation', 'start_unix_s': 1, 'end_unix_s': 4,
         'execution_scope': 'agent-tool'},
        {'name': 'tool.operation', 'start_unix_s': 2, 'end_unix_s': 3,
         'execution_scope': 'backend-maintenance'}]}}]
    assert observed_tool_concurrency(sessions)['peak'] == 2
    filtered = observed_tool_concurrency(sessions, execution_scope='agent-tool')
    assert filtered['peak'] == 1
    assert filtered['interval_count'] == 1
