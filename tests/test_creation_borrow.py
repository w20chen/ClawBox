"""Only an undersized active creation batch may overlap a shared rebind."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from clawbox.experiments.numa_borrow import NumaBorrowRecord
from clawbox.experiments.policy import AdmissionRequest, MIB
from clawbox.experiments.snapshot_pool import WarmCapacityError
from test_creation_reclaim import blocked
from test_gpu_policy import waiting, signal


def relieve(wm, context='idle_reclaim'):
    return wm._joint_relieve_pressure(reason='memory_admission', exclude='incoming',
                                      context=context)


@contextmanager
def saving(tmp_path, need=20):
    c, ticket, wm = blocked(tmp_path, need)
    wm.shared_pool.borrow_capacity_bytes = 100*MIB
    wm.borrower = SimpleNamespace(borrowed=lambda: ())
    gate = Event()
    started = [Event(), Event()]
    for i, state in enumerate(c._sessions.values()):
        def save(index=i):
            started[index].set()
            assert gate.wait(8)
            return .1
        state.lifecycle.checkpoint_and_evict = save
    with ThreadPoolExecutor(2) as pool:
        wm.set_reclaim_executor(pool)
        try:
            assert relieve(wm) == 'reclaim'
            assert all(ev.wait(3) for ev in started)
            assert c._pending_reclaim_locked('local') == 12*MIB
            waiting(c, 'other')
            signal(c, sid='other', remaining_s=100)
            s = c._sessions['other']
            vm = s.lifecycle
            vm.role, vm.sandbox_id, vm.configured_memory_bytes = 'tool', 'other', 8*MIB
            s.runtime_lifecycle.resident = False
            wm.register('other', vm, s.runtime_lifecycle)
            calls = []
            def observe(*, wait):
                assert not wait and not c._condition._is_owned()
                calls.append('scan')
                return SimpleNamespace(local_bytes=3*MIB)
            def borrow():
                assert s.eviction_in_progress and not c._condition._is_owned()
                calls.append('borrow')
                return NumaBorrowRecord('other','/vm',8*MIB,0,2,1.,1.5,.5,
                                        3*MIB,MIB,0,2*MIB, local_relief_bytes=2*MIB)
            vm.observe_borrow_candidate = observe
            vm.borrow_shared = borrow
            yield c, ticket, wm, vm, calls
        finally:
            gate.set()
    wm.stop()
    assert not wm._creation_jobs and not c.demand.reclaiming
    assert wm._creation_borrow is None


def test_one_borrow_per_batch_and_no_estimated_credit(tmp_path):
    with saving(tmp_path) as (c, ticket, wm, vm, calls):
        saving_vm = c._sessions['first']
        saving_vm.lifecycle.configured_memory_bytes = MIB
        saving_vm.lifecycle.observe_borrow_candidate = lambda **kw: pytest.fail('busy VM')
        wm.register('first', saving_vm.lifecycle, saving_vm.runtime_lifecycle)
        assert relieve(wm) == 'borrow'
        assert not c._sessions['other'].eviction_in_progress
        assert relieve(wm) == 'wait'
        assert calls == ['scan', 'borrow']
        assert wm.borrow_count == 1
        deficit = {}
        assert c.blocked_creation(deficit) == 'incoming'
        assert deficit['gap_bytes'] == 20*MIB


def test_concurrent_pressure_does_not_scan_the_same_batch_twice(tmp_path):
    with saving(tmp_path) as (c, _, wm, vm, calls):
        entered, done = Event(), Event()
        orig = vm.observe_borrow_candidate
        def observe(*, wait):
            entered.set()
            assert done.wait(3)
            return orig(wait=wait)
        vm.observe_borrow_candidate = observe
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(relieve, wm)
            try:
                assert entered.wait(2)
                assert relieve(wm) == 'wait'
            finally:
                done.set()
            assert result.result(timeout=2) == 'borrow'
        assert calls == ['scan', 'borrow']


def test_disabled_borrow_never_observes_vms(tmp_path):
    with saving(tmp_path) as (_, _, wm, _, calls):
        wm.shared_pool.borrow_capacity_bytes = 0
        assert relieve(wm) == 'wait'
        assert calls == []


@pytest.mark.parametrize('change', ['fits', 'covered', 'replaced', 'progress', 'emergency',
                                     'global', 'no_room', 'checkpoint', 'stop', 'finished'])
def test_recheck_after_unlocked_observation(tmp_path, change):
    with saving(tmp_path) as (c, ticket, wm, vm, calls):
        observe = vm.observe_borrow_candidate
        def race(*, wait):
            result = observe(wait=wait)
            if change == 'fits':
                c.physical_sample = lambda: (0, 64*MIB)
            elif change == 'covered':
                c.physical_sample = lambda: (24*MIB, 64*MIB)
            elif change == 'replaced':
                new = object()
                c._waiter_requests[new] = c._waiter_requests.pop(ticket)
                c._waiters[0] = new
            elif change == 'progress':
                urgent = object()
                c._waiter_requests[urgent] = AdmissionRequest('urgent', MIB, 'restore', False)
                c._waiters.append(urgent)
                c._progress_waiters.add(urgent)
            elif change == 'emergency':
                c.emergency_free_bytes = 65*MIB
            elif change == 'global':
                c.demand.sample = lambda: (125*MIB, 128*MIB)
            elif change == 'no_room':
                wm.shared_pool.reserve_borrow('busy', 99*MIB)
            elif change == 'checkpoint':
                c._sessions['other'].eviction_in_progress = True
            elif change == 'finished':
                with c._condition:
                    c.demand.reclaiming.clear()
            else:
                wm.request_stop()
            return result
        vm.observe_borrow_candidate = race
        assert relieve(wm) == 'wait'
        assert calls == ['scan']
        assert c._sessions['other'].eviction_in_progress == (change == 'checkpoint')


def test_covered_gap_and_global_context_do_not_scan(tmp_path):
    with saving(tmp_path, need=12) as (_, _, wm, _, calls):
        assert relieve(wm) == 'wait'
        assert calls == []
    (tmp_path/'global').mkdir()
    with saving(tmp_path/'global', need=20) as (_, _, wm, _, calls):
        assert relieve(wm, 'global_reclaim') == 'wait'
        assert calls == []


def test_borrow_reservation_rejected_releases_fence(tmp_path):
    with saving(tmp_path) as (c, _, wm, vm, calls):
        def reject():
            raise WarmCapacityError('pool changed')
        vm.borrow_shared = reject
        assert relieve(wm) == 'wait'
        assert not c._sessions['other'].eviction_in_progress
        assert wm.borrow_count == 0
        assert relieve(wm) == 'wait'
        assert calls == ['scan']
