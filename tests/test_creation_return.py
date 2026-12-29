"""An optional NUMA return must not consume space for a waiting VM pair."""
from types import SimpleNamespace

import pytest

from clawbox.experiments.numa_borrow import NumaBorrowRecord, NumaResidencyObservation
from clawbox.experiments.policy import AdmissionRequest, AdmissionTimeout, MIB
from test_numa_joint import controller
from test_numa_placement import scheduler


def borrowed():
    placement, ledger, _ = scheduler()
    wm, calls, _ = controller('joint')
    c = placement.domains['n0'].coordinator
    wm.coordinator, wm.placement_waiting = c, placement.waiting
    wm.high = c.budget_bytes
    wm.return_cooldown = 0
    wm.borrower.borrowed = lambda: ('vm',)
    wm.borrower.shared_node = 2

    def observe(*, wait):
        assert not wait and not ledger.condition._is_owned()
        calls.append('scan')
        return NumaResidencyObservation('vm', '/vm', '2', 0, 2*MIB, 0, 0, 2*MIB, 4*MIB, 1.)

    def migrate():
        assert not ledger.condition._is_owned()
        calls.append('move')
        return NumaBorrowRecord('vm', '/vm', 4*MIB, 2, 0, 1., 1.2, .2,
                                0, 2*MIB, 2*MIB, 1, reservation_released=False)

    vm = SimpleNamespace(sandbox_id='vm', role='tool', resident=True,
                         observe_borrow_candidate=observe, return_local_memory=migrate)
    c.register('existing', vm)
    wm.register('existing', vm, SimpleNamespace(sandbox_id='other', resident=False))
    return placement, c, wm, vm, calls


def test_real_placement_retries_keep_waiting_demand_between_tickets():
    placement, c, wm, _, calls = borrowed()
    acquire = c.acquire
    attempts = []

    def retry(*args, **kwargs):
        assert kwargs['blocked_head_timeout_s'] == .2
        assert not c._waiters and not c.demand.claims
        assert not wm._return_one(6*MIB)
        attempts.append(args[0])
        if len(attempts) == 1:
            raise AdmissionTimeout('re-rank')
        return acquire(*args, **kwargs)

    c.acquire = retry
    assert placement.acquire('new', vcpus=1, memory_mib=4, timeout=2) == 'n0'
    assert attempts == ['new', 'new'] and not calls
    assert not placement.waiting and placement.session_placement_count == 1
    c.release('new', 4, wait_class='create')
    placement.release('new')
    assert wm._return_one(6*MIB)
    assert calls == ['scan', 'move']
    assert wm.return_count == 1 and wm.return_release_count == 0


@pytest.mark.parametrize('fixed,allowed', [(None, False), ('n0', False), ('n1', True)])
def test_scope_and_real_surplus(fixed, allowed):
    placement, c, wm, _, calls = borrowed()
    with c._condition:
        placement.waiting['new'] = fixed, 3*MIB
    assert wm._return_one(6*MIB) is allowed
    if not allowed:
        assert calls == ['scan']
        assert wm._return_one(5*MIB)  # 5 used + 3 waiting + 2 returning == 10
    assert not c.demand.claims


def test_actual_local_ticket_and_margins_take_priority_over_smaller_remote_waiter():
    placement, c, wm, _, calls = borrowed()
    with c._condition:
        placement.waiting.update(older=(None, MIB), local=(None, 3*MIB))
        ticket = object()
        c._waiters.append(ticket)
        c._waiter_requests[ticket] = AdmissionRequest('local', 3*MIB, 'create', False)
        c.operation_headroom_bytes = c.startup_headroom_bytes = MIB
        c.demand.add(('other', 'restore'), scope='n0', amount=MIB, local_amount=MIB)
        c.demand.add(('peer', 'restore'), scope='n1', amount=5*MIB, local_amount=5*MIB)
    assert not wm._return_one(3*MIB)
    assert calls == ['scan']
    assert wm._return_one(2*MIB)
    assert list(c._waiters) == [ticket]
    assert len(c.demand.claims) == 2 and c.demand.pending_upper_bound('n0') == MIB


def test_recheck_after_scan_and_skip_placement_already_funded():
    placement, c, wm, vm, calls = borrowed()
    observe = vm.observe_borrow_candidate

    def arrival(*, wait):
        result = observe(wait=wait)
        with c._condition:
            placement.waiting['new'] = None, 4*MIB
        return result

    vm.observe_borrow_candidate = arrival
    assert not wm._return_one(6*MIB)
    assert calls == ['scan'] and not c._sessions['existing'].eviction_in_progress
    with c._condition:
        c.demand.add(('new', 'create'), scope='n1', amount=4*MIB, local_amount=4*MIB)
    assert wm._return_one(6*MIB)
