from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, local
import time
from types import SimpleNamespace

import pytest

from clawbox.experiments.admission import AdmissionCancelled, CreateGate, CreateSlot
from clawbox.experiments.admission_lock import AdmissionLock
from clawbox.experiments.policy import AdmissionTimeout
from test_numa_placement import MIB, scheduler


def wait_for(predicate):
    deadline = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(.005)


@pytest.mark.parametrize('workers', [64, 128])
def test_full_create_gate_holds_only_sixteen_claims_and_allows_progress(workers, monkeypatch):
    counts = local()
    acquire = AdmissionLock.acquire

    def counted(lock, *args, **kwargs):
        counts.holds = getattr(counts, 'holds', 0) + 1
        return acquire(lock, *args, **kwargs)

    monkeypatch.setattr(AdmissionLock, 'acquire', counted)
    placement, ledger, events = scheduler(capacity=1024 * 1024)
    coordinator = placement.domains['n0'].coordinator
    coordinator.budget_bytes = ledger.capacity
    gate = CreateGate(ledger.condition, 16)
    drain = Event()

    def create(index):
        name = str(index)
        slot = CreateSlot(gate, name, events.append)
        counts.holds = 0
        coordinator.acquire(name, 4096, 10, wait_class='create', create_slot=slot)
        try:
            assert counts.holds <= 2
            slot.report_acquired()
            with ledger.condition:
                assert len(ledger.claims) <= 16
            assert drain.wait(8)
        finally:
            coordinator.release(name, 4096, wait_class='create')
            slot.release()

    with ThreadPoolExecutor(workers) as pool:
        futures = [pool.submit(create, index) for index in range(workers)]
        try:
            wait_for(lambda: len(gate.waiters) == workers - 16 and gate.free == 0)
            with ledger.condition:
                assert not coordinator._waiter_events
                assert len(ledger.claims) == 16
                assert ledger.pending_upper_bound() == 16 * 4096 * MIB
            for kind in ('restore', 'tool_admission'):
                coordinator.acquire('existing', 1, 1, wait_class=kind)
                coordinator.release('existing', 1, wait_class=kind)
            with ledger.condition:
                assert not any(event.is_set() for event in gate.waiters.values())
        finally:
            drain.set()
        for future in futures:
            future.result(timeout=10)
    assert not ledger.claims and not coordinator._waiters and not gate.waiters
    assert gate.free == 16
    for index in range(workers):
        assert [row['event'] for row in events if row['session_id'] == str(index)] == [
            'session_create_ready', 'sandbox_create_gate_wait_started',
            'sandbox_create_gate_acquired', 'sandbox_create_gate_released']


def test_mixed_create_restore_and_tool_contention_drains_both_queues():
    placement, ledger, events = scheduler(capacity=32)
    coordinator = placement.domains['n0'].coordinator
    coordinator.budget_bytes = coordinator.progress_budget_bytes = ledger.capacity
    gate = CreateGate(ledger.condition, 16)
    start = Barrier(128, timeout=10)

    def run(index):
        name = str(index)
        kind = ('create', 'restore', 'create', 'tool_admission')[index % 4]
        slot = CreateSlot(gate, name, events.append) if kind == 'create' else None
        amount = 1 + index % 3
        start.wait()
        coordinator.acquire(name, amount, 10, wait_class=kind, create_slot=slot)
        try:
            with ledger.condition:
                assert ledger.pending_upper_bound() <= ledger.capacity
                assert sum(key[1] == 'create' for key in ledger.claims) <= 16
            time.sleep(.001)
        finally:
            coordinator.release(name, amount, wait_class=kind)
            if slot is not None:
                slot.release()

    with ThreadPoolExecutor(128) as pool:
        list(pool.map(run, range(128), timeout=15))
    assert coordinator.peak_commitment_bytes <= ledger.capacity
    assert not coordinator._waiters and not coordinator._waiter_events and not coordinator._reservations
    assert not ledger.claims and not ledger.pending_upper_bound()
    assert not gate.waiters and gate.free == 16


def test_memory_blocked_domain_never_holds_shared_slot():
    placement, ledger, events = scheduler()
    gate = CreateGate(ledger.condition, 1)
    first, second = (domain.coordinator for domain in placement.domains.values())
    first.acquire('busy', 10, 1, wait_class='restore')
    blocked = CreateSlot(gate, 'blocked', events.append)
    other = CreateSlot(gate, 'other', events.append)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(first.acquire, 'blocked', 2, 3, wait_class='create', create_slot=blocked)
        wait_for(lambda: first._waiter_blockers)
        second.acquire('other', 2, 1, wait_class='create', create_slot=other)
        first.release('busy', 10, wait_class='restore')
        wait_for(lambda: blocked in gate.waiters)
        assert ('blocked', 'create') not in ledger.claims
        second.release('other', 2, wait_class='create')
        other.release()
        future.result(timeout=2)
    first.release('blocked', 2, wait_class='create')
    blocked.release()
    assert gate.free == 1 and not ledger.claims


def test_slot_handoff_rechecks_memory_and_skips_newly_blocked_head():
    placement, ledger, events = scheduler()
    first, second = (domain.coordinator for domain in placement.domains.values())
    gate = CreateGate(ledger.condition, 1)
    holder, older, younger = [CreateSlot(gate, name, events.append)
                              for name in ('holder', 'older', 'younger')]
    first.acquire('holder', 1, 1, wait_class='create', create_slot=holder)
    with ThreadPoolExecutor(2) as pool:
        oldest = pool.submit(first.acquire, 'older', 2, 3, wait_class='create', create_slot=older)
        wait_for(lambda: older in gate.waiters)
        newest = pool.submit(second.acquire, 'younger', 2, 3, wait_class='create', create_slot=younger)
        wait_for(lambda: list(gate.waiters) == [older, younger])
        first.acquire('progress', 9, 1, wait_class='restore')
        first.release('holder', 1, wait_class='create')
        holder.release()
        newest.result(timeout=2)
        assert ('older', 'create') not in ledger.claims
        second.release('younger', 2, wait_class='create')
        younger.release()
        first.release('progress', 9, wait_class='restore')
        oldest.result(timeout=2)
    first.release('older', 2, wait_class='create')
    older.release()
    assert gate.free == 1 and not gate.waiters and not ledger.claims


def test_commit_failure_returns_permit_and_cpu_lease(monkeypatch):
    placement, ledger, events = scheduler()
    gate = CreateGate(ledger.condition, 1)
    slot = CreateSlot(gate, 'failed', events.append)

    def fail(*args, **kwargs):
        assert gate.free == 0
        raise RuntimeError('claim failed')

    monkeypatch.setattr(ledger, 'add', fail)
    with pytest.raises(RuntimeError, match='claim failed'):
        placement.acquire('failed', vcpus=2, memory_mib=2, timeout=1, create_slot=slot)
    assert_counts(placement)
    assert gate.free == 1 and not gate.waiters and not ledger.claims
    assert not placement.sessions and not placement.waiting


@pytest.mark.parametrize('failure', ['timeout', 'cancel', 'emit'])
def test_create_gate_unwinds_on_error(failure):
    placement, ledger, events = scheduler()
    gate = CreateGate(ledger.condition, 1)
    coordinator = placement.domains['n0'].coordinator
    holder = CreateSlot(gate, 'holder', events.append)
    coordinator.acquire('holder', 1, 1, wait_class='create', create_slot=holder)
    cancelled = Event()

    def emit(row):
        if failure == 'emit':
            raise ValueError('write failed')
        if failure == 'cancel':
            cancelled.set()

    slot = CreateSlot(gate, 'queued', emit, cancelled)
    with pytest.raises({'cancel': AdmissionCancelled, 'timeout': AdmissionTimeout, 'emit': ValueError}[failure]):
        coordinator.acquire('queued', 1, .3, wait_class='create', create_slot=slot)
    assert not gate.waiters and not coordinator._waiters
    assert set(ledger.claims) == {('holder', 'create')}
    coordinator.release('holder', 1, wait_class='create')
    holder.release()
    assert gate.free == 1


def test_cancelled_gate_head_hands_released_slot_to_successor():
    placement, ledger, events = scheduler()
    coordinator = placement.domains['n0'].coordinator
    gate = CreateGate(ledger.condition, 1)
    cancelled = Event()
    holder = CreateSlot(gate, 'holder', events.append)
    first = CreateSlot(gate, 'first', events.append, cancelled)
    second = CreateSlot(gate, 'second', events.append)
    coordinator.acquire('holder', 1, 1, wait_class='create', create_slot=holder)
    with ThreadPoolExecutor(2) as pool:
        oldest = pool.submit(coordinator.acquire, 'first', 1, 3, wait_class='create', create_slot=first)
        wait_for(lambda: first in gate.waiters)
        next_up = pool.submit(coordinator.acquire, 'second', 1, 3, wait_class='create', create_slot=second)
        wait_for(lambda: list(gate.waiters) == [first, second])
        with ledger.condition:
            coordinator.release('holder', 1, wait_class='create')
            holder.release()
            cancelled.set()
        with pytest.raises(AdmissionCancelled):
            oldest.result(timeout=2)
        next_up.result(timeout=2)
    assert set(ledger.claims) == {('second', 'create')}
    coordinator.release('second', 1, wait_class='create')
    second.release()
    assert gate.free == 1 and not gate.waiters and not coordinator._waiters and not ledger.claims


def assert_counts(placement):
    with placement.condition:
        for node in placement.domains:
            rows = [row for row in placement.sessions.values() if row[0] == node]
            assert placement.sessions.offered[node] == sum(row[1] for row in rows)
            assert placement.sessions.counts[node] == len(rows)


def test_concurrent_placement_suspend_migrate_and_reset():
    placement, ledger, _ = scheduler(overcommit=16)
    swapped = SimpleNamespace(_state='swapped')

    def migrate(index):
        name = str(index)
        node = placement.acquire(name, vcpus=1 + index % 2, memory_mib=1, timeout=3)
        placement.domains[node].coordinator.release(name, 1, wait_class='create')
        assert_counts(placement)
        assert placement.suspend_pair(name, tool=swapped, runtime=swapped)
        assert_counts(placement)
        placement.resume_cpu(name, 'n1' if node == 'n0' else 'n0', timeout=3)
        assert_counts(placement)
        placement.release(name)
        assert_counts(placement)

    with ThreadPoolExecutor(12) as pool:
        list(pool.map(migrate, range(96)))
    assert not ledger.claims and not placement.sessions
    placement.sessions['replace'] = ('n0', 2, None)
    placement.sessions['replace'] = ('n1', 3, None)
    assert_counts(placement)
    placement.sessions.clear()
    assert_counts(placement)


def test_failed_placement_rolls_back_cpu_memory_and_slot():
    placement, ledger, events = scheduler()
    gate = CreateGate(ledger.condition, 1)
    slot = CreateSlot(gate, 'bad', events.append)

    def fail(row):
        assert_counts(placement)
        assert gate.free == 0 and ledger.claims
        raise RuntimeError('placement log failed')

    placement.emit = fail
    with pytest.raises(RuntimeError, match='placement log failed'):
        placement.acquire('bad', vcpus=2, memory_mib=2, timeout=1, create_slot=slot)
    assert_counts(placement)
    assert gate.free == 1 and not ledger.claims and not placement.sessions
