from experiment_fixtures import policy as fixture_policy
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from clawbox.experiments.admission import DemandLedger
from clawbox.experiments.policy import PolicyCoordinator, AdmissionTimeout

MIB = 1024**2


@pytest.mark.parametrize('head_class', ['restore', 'tool_admission'])
@pytest.mark.parametrize('blocker', ['configured_memory_budget', 'global_memory_budget'])
def test_blocked_progress_grants_only_two_fitting_demands_before_head(head_class, blocker):
    used = [8 * MIB]

    def sample():
        return used[0], 100 * MIB

    ledger = DemandLedger(sample=sample, capacity=(10 if blocker == 'global_memory_budget' else 100) * MIB)
    coordinator = PolicyCoordinator(
        fixture_policy('fixed-resident'), budget_mib=10 if blocker == 'configured_memory_budget' else 100,
        emergency_free_mib=0, operation_headroom_mib=0, demand_ledger=ledger, physical_sample=sample)

    def wait_blocked(count):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with ledger.condition:
                if len(coordinator._waiter_blockers) == count:
                    head = coordinator._waiters[0]
                    assert blocker in coordinator._waiter_blockers[head]
                    return head
            time.sleep(.001)
        pytest.fail('waiters did not reach admission')

    with ThreadPoolExecutor(3) as pool:
        large = pool.submit(coordinator.acquire, 'large', 10, 5, wait_class=head_class)
        head = wait_blocked(1)
        medium = pool.submit(coordinator.acquire, 'medium', 3, 5, wait_class='restore')
        wait_blocked(2)
        with pytest.raises(AdmissionTimeout):
            coordinator.acquire('eta', 1, .03, wait_class='restore', speculative=True)
        for index, kind in enumerate(('restore', 'tool_admission'), 1):
            info = {}
            coordinator.acquire('small', 1, 1, wait_class=kind, admission_info=info)
            assert info['bypassed_class'] == head_class
            assert coordinator._waiter_requests[head].demand_bypasses == index
            coordinator.release('small', 1, wait_class=kind)
        third = pool.submit(coordinator.acquire, 'third', 1, 5, wait_class='restore')
        wait_blocked(3)
        with ledger.condition:
            assert not ledger.claims and coordinator._waiters[0] is head
            used[0] = 0
            coordinator._signal_admission_waiters_locked()
        large.result(timeout=2)
        assert not medium.done() and not third.done()
        coordinator.release('large', 10, wait_class=head_class)
        medium.result(timeout=2)
        third.result(timeout=2)
        coordinator.release('medium', 3, wait_class='restore')
        coordinator.release('third', 1, wait_class='restore')
    assert not ledger.claims and not coordinator._waiters


def test_blocked_prefix_uses_one_snapshot_and_respects_first_fit(monkeypatch):
    from clawbox.experiments.policy import AdmissionRequest

    used = [7 * MIB]
    reads = []

    def sample():
        assert not ledger.condition._is_owned()
        reads.append(used[0])
        return used[0], 100 * MIB

    ledger = DemandLedger(sample=sample, capacity=10 * MIB)
    coordinator = PolicyCoordinator(fixture_policy('fixed-resident'), budget_mib=10,
        emergency_free_mib=0, operation_headroom_mib=0, demand_ledger=ledger, physical_sample=sample)
    for name, size in (('head', 8), ('earlier', 3)):
        coordinator._waiters.append(name)
        coordinator._progress_waiters.add(name)
        coordinator._waiter_requests[name] = AdmissionRequest(name, size * MIB, 'restore', False)
    coordinator._waiter_blockers['head'] = ('configured_memory_budget',)
    monkeypatch.setattr(ledger, 'pending_breakdown_without_condition',
                        lambda scope: pytest.fail('prefix resampled pending claims'))
    for occupied in (0, 7):
        used[0] = occupied * MIB
        probe = coordinator.restore_queue_observation('later', 1, speculative=False)
        assert probe['reasons'] == ['fifo_predecessor']
    used[0] = 8 * MIB
    reads.clear()
    coordinator.acquire('later', 1, .5, wait_class='restore')
    assert reads == [8 * MIB, 8 * MIB]
    assert coordinator._waiter_requests['head'].demand_bypasses == 1
    coordinator.release('later', 1, wait_class='restore')


def test_changed_admission_head_wakes_its_sleeping_predecessor(monkeypatch):
    """Different memory observations must not leave every ticket behind a head."""
    c = PolicyCoordinator(
        fixture_policy('predicted-resident'), budget_mib=10,
        emergency_free_mib=0, operation_headroom_mib=0,
        physical_sample=lambda: (0, 100 * MIB),
    )
    high = ((9 * MIB, 100 * MIB), (9 * MIB, 100 * MIB), {})
    low = ((0, 100 * MIB), (0, 100 * MIB), {})
    stale_refresh = [True]

    def observe(*args, **kwargs):
        # The creation poll began with an older high-use observation. Restore
        # already saw the released memory and yielded to FIFO creation.
        if threading.current_thread().name == 'creation' and stale_refresh[0]:
            stale_refresh[0] = False
            return high
        return low

    monkeypatch.setattr(c, '_admission_snapshot', observe)
    order, errors = [], []
    finished = threading.Event()

    def acquire(name, amount, kind, observation):
        try:
            c.acquire(name, amount, 2., wait_class=kind, _observations=observation)
            order.append(name)
            if len(order) == 2:
                finished.set()
        except Exception as exc:
            errors.append(exc)

    creation = threading.Thread(target=acquire, name='creation',
        args=('creation', 6, 'create', high))
    restore = threading.Thread(target=acquire, name='restore',
        args=('restore', 1, 'restore', low))
    creation.start()
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with c._condition:
                if c._waiter_blockers:
                    break
            time.sleep(.001)
        else:
            pytest.fail('creation did not reach its capacity wait')
        restore.start()
        progressed = finished.wait(1.)
    finally:
        creation.join(3)
        if restore.ident is not None:
            restore.join(3)
    assert progressed, 'both waiters slept behind each other until their timeout'
    assert not errors
    assert order == ['creation', 'restore']
    assert c.demand.pending_upper_bound() == 7 * MIB


def test_kernel_observation_is_single_flight_without_becoming_a_cache():
    ledger = DemandLedger(sample=lambda: (0, 0), capacity=100 * MIB)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def kernel_read():
        calls.append(len(calls) + 1)
        entered.set()
        assert release.wait(2)
        return calls[-1]

    def observe():
        with ledger.condition:
            return ledger.sample_without_condition("local-0", kernel_read)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(observe)
        assert entered.wait(1)
        second = workers.submit(observe)
        deadline = time.monotonic() + 1
        while ledger.shared_sample_follower_count != 1 and time.monotonic() < deadline:
            time.sleep(.001)
        assert ledger.shared_sample_follower_count == 1
        # Both callers released the admission lock around the filesystem read.
        with ledger.condition:
            pass
        release.set()
        assert first.result(timeout=1) == second.result(timeout=1) == 1

    # A completed observation is not reused as a stale capacity sample.
    with ledger.condition:
        assert ledger.sample_without_condition("local-0", lambda: 2) == 2
    assert ledger.shared_sample_leader_count == 2


def test_exact_claim_observation_reads_independent_cgroups_in_parallel():
    ledger = DemandLedger(sample=lambda: (0, 0), capacity=100 * MIB)
    barrier = threading.Barrier(4)

    def sample():
        barrier.wait(timeout=1)
        return MIB, MIB

    with ledger.condition:
        for index in range(4):
            ledger.add(
                (str(index), 'tool_admission'), scope='local',
                amount=2 * MIB, local_amount=2 * MIB,
            )
            ledger.claims[str(index), 'tool_admission'].sample = sample

    measured = ledger.pending_observation()
    with ledger.condition:
        assert ledger.pending_from_observation_locked('local', measured) == (
            4 * MIB, 4 * MIB,
        )


def test_repeated_claim_scans_read_fresh_values_and_preserve_errors():
    ledger = DemandLedger(sample=lambda: (0, 0), capacity=100 * MIB)
    observed = []
    value = [1]
    def sample(index):
        observed.append(index)
        if index == 36 and value[0] == 2:
            raise OSError('counter read failed')
        return value[0], value[0]
    try:
        with ledger.condition:
            for index in range(37):
                ledger.add((str(index), 'create'), scope='local', amount=10, local_amount=10)
                ledger.claims[str(index), 'create'].sample = lambda index=index: sample(index)
        first = ledger.pending_observation()
        with ledger.condition:
            assert ledger.pending_from_observation_locked('local', first) == (37*9, 37*9)
        assert sorted(observed) == list(range(37))
        observed.clear()
        value[0] = 2
        second = ledger.pending_observation()
        assert sorted(observed) == list(range(37))
        with ledger.condition, pytest.raises(OSError, match='counter read failed'):
            ledger.pending_from_observation_locked('local', second)
        value[0] = 3
        third = ledger.pending_observation()
        with ledger.condition:
            assert ledger.pending_from_observation_locked('local', third) == (37*7, 37*7)
    finally:
        ledger.close()


def test_process_charge_reads_follow_current_binding_and_live_values(tmp_path):
    from clawbox.experiments.memory_charge import MemoryChargeSample
    first, second = tmp_path/'first', tmp_path/'second'
    for root in (first, second):
        root.mkdir()
        (root/'memory.current').write_text('100')
        (root/'memory.numa_stat').write_text('active_anon N0=60 N1=20\n')
    binding = [first]
    sampler = MemoryChargeSample(lambda: ((str(binding[0]), 0),))
    ledger = DemandLedger(sample=lambda: (0, 0), capacity=10000)
    try:
        with ledger.condition:
            ledger.add(('session', 'create'), scope='local', amount=100,
                       local_amount=100, sample=sampler)
        for root, total, expected in ((first, 120, (80, 80)), (second, 140, (60, 60))):
            binding[0] = root
            (root/'memory.current').write_text(str(total))
            observed = ledger.pending_observation()
            with ledger.condition:
                assert ledger.pending_from_observation_locked('local', observed) == expected
    finally:
        ledger.close()


def test_process_charge_read_errors_are_claim_scoped_and_recoverable(tmp_path):
    from clawbox.experiments.memory_charge import MemoryChargeSample
    live = tmp_path/'live'
    live.mkdir()
    (live/'memory.current').write_text('10')
    sample = MemoryChargeSample(lambda: ((str(live), None),))
    ledger = DemandLedger(sample=lambda: (0, 0), capacity=10000)
    try:
        with ledger.condition:
            ledger.add(('session', 'create'), scope='local', amount=100,
                       local_amount=100, sample=sample)
        (live/'memory.current').unlink()
        observed = ledger.pending_observation()
        with ledger.condition, pytest.raises(FileNotFoundError):
            ledger.pending_from_observation_locked('local', observed)
        # Deleted cgroup is zero; a live cgroup with a missing counter is not.
        live.rmdir()
        observed = ledger.pending_observation()
        with ledger.condition:
            assert ledger.pending_from_observation_locked('local', observed) == (100, 100)
        live.mkdir()
        (live/'memory.current').write_text('40')
        observed = ledger.pending_observation()
        with ledger.condition:
            assert ledger.pending_from_observation_locked('local', observed) == (70, 70)
    finally:
        ledger.close()


def test_admission_revalidates_claims_added_after_unlocked_observation():
    reading, release = threading.Event(), threading.Event()

    def physical_sample():
        reading.set()
        assert release.wait(2)
        return 0, 100 * MIB

    coordinator = PolicyCoordinator(
        fixture_policy('predicted-resident'), budget_mib=10,
        emergency_free_mib=0, operation_headroom_mib=0,
        physical_sample=physical_sample,
    )
    result = []

    def admit():
        try:
            coordinator.acquire('new', 6, .05)
        except Exception as exc:
            result.append(exc)

    thread = threading.Thread(target=admit)
    thread.start()
    assert reading.wait(1)
    # Observation work happens before lock admission. Publish a concurrent
    # reservation and prove the later atomic decision accounts for it.
    with coordinator._condition:
        coordinator.demand.add(
            ('existing', 'tool_admission'), scope=coordinator.demand_scope,
            amount=6 * MIB, local_amount=6 * MIB,
        )
    release.set()
    thread.join(1)
    assert len(result) == 1
    assert isinstance(result[0], AdmissionTimeout)


@pytest.mark.parametrize('operation', ['projected', 'exceeds', 'feedback', 'nested'])
def test_pressure_observers_release_the_lock_during_exact_reads(operation):
    from clawbox.experiments.policy import AdmissionRequest
    reading, finish = threading.Event(), threading.Event()
    enabled = [False]
    def sample():
        if enabled[0]:
            reading.set()
            assert finish.wait(2)
        return 0, 0
    c = PolicyCoordinator(fixture_policy('predicted-resident'),
                          budget_mib=10, emergency_free_mib=0, operation_headroom_mib=0)
    with c._condition:
        c.demand.add(('busy', 'tool_admission'), scope=c.demand_scope,
                     amount=20*MIB, local_amount=20*MIB, sample=sample)
        ticket = object()
        c._waiters.append(ticket)
        c._waiter_requests[ticket] = AdmissionRequest('next', MIB, 'tool_admission', False, MIB)
    enabled[0] = True
    def observe():
        if operation == 'projected':
            return c.projected_local_commitment()
        if operation == 'exceeds':
            return c.local_commitment_exceeds(0, 10*MIB)
        if operation == 'feedback':
            # Feedback now derives the deficit from the real admission check.
            return c.resource_feedback()
        with c._condition:
            with c._condition:
                return c.demand.pending_breakdown_without_condition(c.demand_scope)
    def release():
        with c._condition:
            c.demand.release(('busy', 'tool_admission'))
    with ThreadPoolExecutor(2) as workers:
        result = workers.submit(observe)
        assert reading.wait(1)
        try:
            workers.submit(release).result(timeout=1)
        finally:
            finish.set()
        result.result(timeout=1)
    assert not c.demand.claims


def test_tool_binding_does_not_block_other_sessions_or_revive_replaced_claim():
    c = PolicyCoordinator(fixture_policy('predicted-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0)
    reading, finish = threading.Event(), threading.Event()
    def sample():
        reading.set()
        assert finish.wait(2)
        return 20*MIB, 20*MIB
    c.register_memory('s', tool=sample, lifecycle=lambda: (0, 0))
    c.acquire('s', 10, .1)
    original = c.demand.claims['s', 'tool_admission']
    with ThreadPoolExecutor(2) as workers:
        binding = workers.submit(c.bind_tool_memory, 's')
        assert reading.wait(1)
        try:
            workers.submit(c.acquire, 'other', 10, .1).result(timeout=1)
            with c._condition:
                assert c.demand.pending() == 20*MIB
            c.release('s', 10)
            c.acquire('s', 10, .1)
            replacement = c.demand.claims['s', 'tool_admission']
        finally:
            finish.set()
        timing = binding.result(timeout=1)
        assert timing['status'] == 'claim_changed'
        assert timing['sample_seconds'] >= 0
        assert timing['service_seconds'] >= timing['sample_seconds']
        assert timing['lookup_lock_wait_seconds'] >= 0
        assert timing['publish_lock_wait_seconds'] >= 0
    assert replacement is not original
    assert replacement.sample is None
    assert replacement.baseline == (0, 0)


def test_tool_binding_publishes_exact_baseline_without_global_lock():
    c = PolicyCoordinator(fixture_policy('predicted-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0)
    observed = [10*MIB, 10*MIB]
    c.register_memory('s', tool=lambda: tuple(observed), lifecycle=lambda: (0, 0))
    c.acquire('s', 20, .1)

    timing = c.bind_tool_memory('s')
    observed[:] = [16*MIB, 16*MIB]
    with c._condition:
        assert c.demand.pending_breakdown_without_condition(c.demand_scope) == (
            14*MIB, 14*MIB,
        )
    assert timing['status'] == 'bound'
    assert timing['lookup_lock_wait_seconds'] == 0
    assert timing['publish_lock_wait_seconds'] == 0
    c.release('s', 20)


def test_same_vm_concurrent_tool_reservations_share_one_aggregate_claim():
    c = PolicyCoordinator(fixture_policy('fixed-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0)
    c.acquire('busy', 10, .1)
    c.acquire('busy', 15, .1, total_mib=20)
    claim = c.demand.claims['busy', 'tool_admission']
    assert claim.amount == 30 * MIB
    assert claim.local_amount == 25 * MIB
    assert c._reservations['busy'] == 25 * MIB

    c.release('busy', 10)
    claim = c.demand.claims['busy', 'tool_admission']
    assert claim.amount == 20 * MIB
    assert claim.local_amount == 15 * MIB
    c.release('busy', 15, total_mib=20)
    assert ('busy', 'tool_admission') not in c.demand.claims
    assert 'busy' not in c._reservations


def test_zero_tool_reservation_release_matches_zero_admission_fast_path():
    c = PolicyCoordinator(fixture_policy('predicted-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0)

    c.acquire('busy', 10, .1)
    c.acquire('busy', 0, .1, total_mib=0)
    c.release('busy', 0, total_mib=0)

    claim = c.demand.claims['busy', 'tool_admission']
    assert claim.amount == 10 * MIB
    assert claim.local_amount == 10 * MIB
    assert c._reservations['busy'] == 10 * MIB
    c.release('busy', 10)


def test_queued_creation_prefetch_tracks_waiters():
    used = [9 * MIB]
    c = PolicyCoordinator(fixture_policy('predicted-resident'), budget_mib=10,
                          emergency_free_mib=0, operation_headroom_mib=0,
                          physical_sample=lambda: (used[0], 100 * MIB))
    with c._condition:
        c.demand.add(('active', 'tool_admission'), scope=c.demand_scope,
                     amount=MIB, local_amount=MIB)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(c.acquire, 'new', 4, 2., wait_class='create')
        deadline = time.monotonic() + 1
        while not c._waiter_requests.creation_count:
            assert time.monotonic() < deadline
            time.sleep(.002)
        assert c._waiter_requests.creation_count == 1
        # A mixed queue prefetches the exact observation without scanning.
        assert c._admission_snapshot(4*MIB, 4*MIB, existing_progress=False)[2] is not None
        used[0] = 0
        with c._condition:
            c._signal_admission_waiters_locked()
        pending.result(timeout=2)
    assert c._waiter_requests.creation_count == 0
    c.release('new', 4, wait_class='create')
    with c._condition:
        c.demand.release(('active', 'tool_admission'))


def test_zero_local_shared_tier_reservation_does_not_block_progress_budget():
    c = PolicyCoordinator(fixture_policy('predicted-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0,
                          progress_budget_mib=200)
    c.acquire('shared', 0, .1, total_mib=10)
    assert 'shared' not in c._reservations
    assert c._local_budget(True, False) == c.progress_budget_bytes
    assert c.demand.claims['shared', 'tool_admission'].local_amount == 0
    c.release('shared', 0, total_mib=10)
    assert ('shared', 'tool_admission') not in c.demand.claims


def test_aggregate_tool_claim_keeps_first_memory_baseline():
    c = PolicyCoordinator(fixture_policy('fixed-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0)
    samples = [(10 * MIB, 10 * MIB)]
    c.register_memory('busy', tool=lambda: samples[-1], lifecycle=lambda: (0, 0))
    c.acquire('busy', 10, .1)
    c.bind_tool_memory('busy')
    claim = c.demand.claims['busy', 'tool_admission']
    assert claim.baseline == samples[-1]
    samples.append((13 * MIB, 13 * MIB))
    c.acquire('busy', 10, .1)
    c.bind_tool_memory('busy')
    assert claim.baseline == (10 * MIB, 10 * MIB)
    assert claim.remaining() == (17 * MIB, 17 * MIB)
    c.release('busy', 10)
    c.release('busy', 10)


def test_concurrent_same_vm_admissions_commit_without_an_inflight_convoy():
    count = 24
    c = PolicyCoordinator(fixture_policy('fixed-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0)
    barrier = threading.Barrier(count)

    def admit():
        barrier.wait()
        return c.acquire('busy', 1, 1)

    with ThreadPoolExecutor(count) as workers:
        waits = list(workers.map(lambda _index: admit(), range(count)))
    assert max(waits) < 1
    claim = c.demand.claims['busy', 'tool_admission']
    assert claim.amount == count * MIB
    assert claim.local_amount == count * MIB
    for _index in range(count):
        c.release('busy', 1)
    assert not c.demand.claims


def test_pending_upper_bound_tracks_claim_mutations_by_scope():
    c = PolicyCoordinator(fixture_policy('fixed-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0)
    with c._condition:
        c.demand.add(('a', 'tool'), scope='node0', amount=10*MIB,
                     local_amount=7*MIB)
        c.demand.add(('b', 'tool'), scope='node1', amount=20*MIB,
                     local_amount=11*MIB)
        assert c.demand.pending_upper_bound() == 30*MIB
        assert c.demand.pending_upper_bound('node0') == 7*MIB
        assert c.demand.pending_upper_bound('node1') == 11*MIB

        c.demand.extend(('a', 'tool'), amount=5*MIB, local_amount=3*MIB)
        c.demand.release_amount(('b', 'tool'), amount=4*MIB, local_amount=2*MIB)
        assert c.demand.pending_upper_bound() == 31*MIB
        assert c.demand.pending_upper_bound('node0') == 10*MIB
        assert c.demand.pending_upper_bound('node1') == 9*MIB

        c.demand.release(('a', 'tool'))
        c.demand.release(('b', 'tool'))
        assert c.demand.pending_upper_bound() == 0
        assert c.demand.pending_upper_bound('node0') == 0
        assert c.demand.pending_upper_bound('node1') == 0


def test_tool_admission_can_reuse_existing_active_claim():
    c = PolicyCoordinator(fixture_policy('fixed-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0)
    c.register('s', type('Lifecycle', (), {'resident': True})())
    c.set_tool_active('s', True)
    original = c.set_tool_active
    calls = []
    c.set_tool_active = lambda session_id, active: (
        calls.append((session_id, active)), original(session_id, active)
    )[1]

    c.begin_tool_admission('s', 1, .1, already_active=True)
    assert calls == []
    c.release('s', 1)


def test_realized_growth_is_not_reserved_twice_and_retained_pages_still_count():
    used = [100, 10]
    group = [10, 10]
    ledger = DemandLedger(sample=lambda: (used[0], 10000), capacity=1000)
    with ledger.condition:
        ledger.add(('a', 'tool'), scope='node-a', amount=500, local_amount=500,
                   sample=lambda: tuple(group))
        assert ledger.pending() == 500
        used[0] += 300; group[:] = [310, 310]
        assert ledger.pending() == 200
        assert not ledger.reasons(400)
        assert ledger.reasons(401) == ('global_memory_budget',)
        ledger.release(('a', 'tool'))
        assert used[0] == 400 and ledger.pending() == 0
        assert ledger.reasons(601)


def test_policy_skips_per_claim_samples_when_nominal_upper_bound_fits():
    calls = [0]
    def claim_sample():
        calls[0] += 1
        return 0, 0
    ledger = DemandLedger(sample=lambda: (0, 1000*MIB), capacity=1000*MIB)
    coordinator = PolicyCoordinator(
        fixture_policy('predicted-resident'), budget_mib=1000,
        emergency_free_mib=0, operation_headroom_mib=0,
        demand_ledger=ledger,
    )
    with ledger.condition:
        for index in range(160):
            ledger.add((str(index), 'tool_admission'), scope='local',
                       amount=MIB, local_amount=MIB, sample=claim_sample)
        assert coordinator._pressure_reasons(MIB) == ()
        assert not coordinator.local_commitment_exceeds(1,1000*MIB)
    assert calls[0] == 160  # add() establishes each claim baseline once.
    assert ledger.pending_upper_bound_fast_path_count == 2
    assert ledger.pending_exact_count == 0


def test_policy_uses_exact_claim_growth_when_upper_bound_nears_capacity():
    calls = [0]
    group = [0, 0]
    def claim_sample():
        calls[0] += 1
        return tuple(group)
    ledger = DemandLedger(sample=lambda: (5*MIB, 1000*MIB), capacity=10*MIB)
    coordinator = PolicyCoordinator(
        fixture_policy('predicted-resident'), budget_mib=10,
        emergency_free_mib=0, operation_headroom_mib=0,
        demand_ledger=ledger, physical_sample=ledger.sample,
    )
    with ledger.condition:
        ledger.add(('a', 'tool_admission'), scope='local',
                   amount=6*MIB, local_amount=6*MIB, sample=claim_sample)
        group[:] = [6*MIB, 6*MIB]
        assert coordinator._pressure_reasons(4*MIB) == ()
        assert not coordinator.local_commitment_exceeds(4,10*MIB)
        assert coordinator.local_commitment_exceeds(6,10*MIB)
    assert calls[0] == 4  # baseline, one policy scan, and two exact borrow guards.
    assert ledger.pending_upper_bound_fast_path_count == 0
    assert ledger.pending_exact_count == 3


@pytest.mark.parametrize('change, expected', [('extend', 5), ('release', 0), ('rebase', 2)])
def test_exact_scan_reconciles_mutated_claim_after_its_sample(change, expected):
    entered, finish = threading.Event(), threading.Event()
    ledger = DemandLedger(sample=lambda: (0, 100*MIB), capacity=100*MIB)
    first_sample = lambda: (MIB, MIB)
    def slow_sample():
        entered.set()
        assert finish.wait(2)
        return 0, 0
    with ledger.condition:
        ledger.add(('first', 'tool'), scope='local', amount=2*MIB, local_amount=2*MIB)
        ledger.claims['first', 'tool'].sample = first_sample
        ledger.add(('slow', 'tool'), scope='local', amount=0, local_amount=0)
        ledger.claims['slow', 'tool'].sample = slow_sample

    def check():
        with ledger.condition:
            return ledger.pending_breakdown_without_condition('local')

    with ThreadPoolExecutor(1) as workers:
        pending = workers.submit(check)
        try:
            assert entered.wait(1)  # first claim has already been sampled
            with ledger.condition:
                if change == 'extend':
                    ledger.extend(('first', 'tool'), amount=4*MIB, local_amount=4*MIB)
                elif change == 'release':
                    ledger.release_amount(('first', 'tool'), amount=MIB, local_amount=MIB)
                else:
                    ledger.rebase(('first', 'tool'))
        finally:
            finish.set()
        assert pending.result(timeout=1) == (expected*MIB, expected*MIB)


def test_exact_claim_reads_do_not_hold_the_admission_condition():
    entered = threading.Event()
    finish = threading.Event()
    calls = [0]

    def slow_sample():
        calls[0] += 1
        entered.set()
        assert finish.wait(2)
        return 6 * MIB, 6 * MIB

    ledger = DemandLedger(sample=lambda: (5 * MIB, 1000 * MIB), capacity=10 * MIB)
    coordinator = PolicyCoordinator(
        fixture_policy('predicted-resident'), budget_mib=10,
        emergency_free_mib=0, operation_headroom_mib=0,
        demand_ledger=ledger, physical_sample=ledger.sample,
    )
    with ledger.condition:
        ledger.add(('slow', 'tool_admission'), scope='local',
                   amount=6 * MIB, local_amount=6 * MIB, sample=lambda: (0, 0))
        ledger.claims['slow', 'tool_admission'].sample = slow_sample

    def exact_check():
        with coordinator._condition:
            return coordinator._pressure_reasons(4 * MIB)

    with ThreadPoolExecutor(3) as workers:
        exact = workers.submit(exact_check)
        assert entered.wait(1)
        coalesced = workers.submit(exact_check)
        try:
            # A release must be publishable while the slow cgroup read is in
            # flight; this was blocked by the former lock convoy.
            def release_claim():
                with coordinator._condition:
                    ledger.release(('slow', 'tool_admission'))

            released = workers.submit(release_claim)
            released.result(timeout=.5)
        finally:
            finish.set()
        assert exact.result(timeout=1) == ()
        assert coalesced.result(timeout=1) == ()
    assert calls[0] == 1


def test_global_claims_are_shared_but_local_claims_do_not_spend_other_nodes():
    ledger = DemandLedger(sample=lambda: (200, 10000), capacity=1000)
    with ledger.condition:
        ledger.add(('a', 'tool'), scope='node-a', amount=500, local_amount=500)
        ledger.add(('b', 'tool'), scope='node-b', amount=100, local_amount=0)
        assert ledger.pending('node-a') == 500
        assert ledger.pending('node-b') == 0
        assert ledger.pending() == 600
        assert ledger.reasons(201)


def test_off_bypasses_tool_gate_but_not_lifecycle_accounting():
    c = PolicyCoordinator(fixture_policy('uncontrolled-resident'), budget_mib=10,
                          emergency_free_mib=0, operation_headroom_mib=0,
                          physical_sample=lambda: (10*MIB, 100*MIB))
    c.acquire('off', 0, .01)
    assert not c.demand.claims
    with pytest.raises(AdmissionTimeout):
        c.acquire('create', 1, .01, wait_class='create')
    assert not c.demand.claims


def test_two_nodes_cannot_race_past_global_budget():
    ledger = DemandLedger(sample=lambda: (0, 1000*MIB), capacity=10*MIB)
    coords = [PolicyCoordinator(fixture_policy('fixed-resident'), budget_mib=10,
                                emergency_free_mib=0, operation_headroom_mib=0,
                                demand_ledger=ledger, demand_scope=f'n{i}') for i in range(2)]
    barrier = threading.Barrier(2)
    def admit(i):
        barrier.wait()
        try:
            coords[i].acquire(str(i), 6, .05)
            return True
        except AdmissionTimeout:
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(admit, range(2))) == [False, True]
    assert len(ledger.claims) == 1


def test_feedback_zero_deficit_uses_safe_nominal_bound(monkeypatch):
    from clawbox.experiments.policy import AdmissionRequest
    c=PolicyCoordinator(fixture_policy('fixed-resident'), budget_mib=100,
                        emergency_free_mib=0, operation_headroom_mib=0)
    with c._condition:
        c.demand.add(('old','create'),scope=c.demand_scope,amount=MIB,local_amount=MIB)
        ticket=object()
        c._waiters.append(ticket)
        c._waiter_requests[ticket]=AdmissionRequest('new',MIB,'create',True)
        monkeypatch.setattr(c.demand,'pending',lambda *args:pytest.fail('unneeded exact read'))
        assert c.resource_feedback()['deficit_bytes']==0


def test_shared_only_request_is_visible_to_pressure_and_feedback():
    ledger = DemandLedger(sample=lambda: (94*MIB, 50*MIB), capacity=100*MIB, margin=MIB)
    c = PolicyCoordinator(fixture_policy('predicted-resident'), budget_mib=50,
                          operation_headroom_mib=1, emergency_free_mib=1,
                          demand_ledger=ledger)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(c.acquire, 'shared', 0, 2, total_mib=5)
        try:
            deadline = time.monotonic()+1
            while not c.queue_snapshot()['admission_queue_last_blockers']:
                assert time.monotonic() < deadline
                time.sleep(.002)
            assert c.blocked_demand_pressure() == 'global'
            feedback = c.resource_feedback()
            assert feedback['memory_blocked']
            assert feedback['reasons'] == ['global_memory_budget']
            assert feedback['deficit_bytes'] == 0
        finally:
            ledger.sample = lambda: (93*MIB, 50*MIB)
            with c._condition:
                c._signal_admission_waiters_locked()
        pending.result(timeout=1)
    c.release('shared', 0, total_mib=5)


def test_idle_high_and_queued_create_price_different_headroom():
    from types import SimpleNamespace
    from clawbox.experiments.policy import AdmissionRequest
    used = [99]
    c = PolicyCoordinator(fixture_policy('predicted-resident'), budget_mib=100,
                          operation_headroom_mib=4, emergency_free_mib=1,
                          progress_budget_mib=120, startup_headroom_mib=2,
                          physical_sample=lambda: (used[0]*MIB, 20*MIB))
    assert not c.blocked_demand_pressure()
    used[0] = 100
    assert c.blocked_demand_pressure()
    used[0] = 94
    c._waiters.append('new')
    c._waiter_requests['new'] = AdmissionRequest('new', MIB, 'create', False)
    assert not c.blocked_demand_pressure()
    c.register('older', SimpleNamespace(resident=True))
    assert c.blocked_demand_pressure()
    assert c.resource_feedback()['deficit_bytes'] == MIB


def test_restore_base_is_not_mistaken_for_tool_execution_growth():
    c = PolicyCoordinator(fixture_policy('predicted-resident'), budget_mib=100,
                          emergency_free_mib=0, operation_headroom_mib=0)
    group = [0, 0]
    c.register_memory('s', tool=lambda: tuple(group), lifecycle=lambda: tuple(group))
    c.acquire('s', 10, .1)
    c.acquire('s', 40, .1, wait_class='restore')
    group[:] = [40*MIB, 40*MIB]
    assert c.demand.pending() == 10*MIB
    c.release('s', 40, wait_class='restore')
    c.bind_tool_memory('s')
    group[:] = [46*MIB, 46*MIB]
    assert c.demand.pending() == 4*MIB
    c.release('s', 10)
    assert not c.demand.claims


def test_severe_pressure_uses_sustained_stall_deltas_and_hysteresis(tmp_path, monkeypatch):
    from clawbox.experiments import admission
    now = [0.0]; used = [950]
    monkeypatch.setattr(admission.time, 'monotonic', lambda: now[0])
    (tmp_path / 'memory.stat').write_text('pgscan 0\npgsteal 0\n')
    psi = tmp_path / 'memory.pressure'
    psi.write_text('some avg10=0 total=0\n')
    ledger = DemandLedger(sample=lambda: (used[0], 1000), capacity=1000, cgroup=tmp_path)
    with ledger.condition:
        assert not ledger.reasons(0)
        now[0] = .2; psi.write_text('some avg10=0 total=40000\n')
        assert ledger.reasons(0) == ('sustained_memory_congestion',)
        now[0] = .4; used[0] = 850
        assert ledger.reasons(0) == ('sustained_memory_congestion',)
        now[0] = .6; used[0] = 799
        assert not ledger.reasons(0)


def test_pressure_interval_reuses_decision_without_kernel_reads(tmp_path, monkeypatch):
    from pathlib import Path
    from clawbox.experiments import admission
    now = [0.0]
    monkeypatch.setattr(admission.time, 'monotonic', lambda: now[0])
    (tmp_path / 'memory.stat').write_text('pgscan 0\npgsteal 0\n')
    psi = tmp_path / 'memory.pressure'
    psi.write_text('some avg10=0 total=0\n')
    ledger = DemandLedger(sample=lambda: (950, 1000), capacity=1000, cgroup=tmp_path)
    with ledger.condition:
        assert not ledger.reasons(0)
        now[0] = .2
        psi.write_text('some avg10=0 total=40000\n')
        assert ledger.reasons(0) == ('sustained_memory_congestion',)
        def failed_read(*args, **kwargs):
            raise OSError('pressure counters unavailable')
        monkeypatch.setattr(Path, 'read_text', failed_read)
        now[0] = .25
        # Reuse only the congestion sample, not capacity/admission decisions.
        assert ledger.reasons(0) == ('sustained_memory_congestion',)
        assert ledger.reasons(51) == ('global_memory_budget', 'sustained_memory_congestion')
        now[0] = .31
        with pytest.raises(OSError, match='pressure counters unavailable'):
            ledger.reasons(0)


def test_controller_failure_propagates_through_admission():
    ledger = DemandLedger(sample=lambda: (0, 100*MIB), capacity=10*MIB)
    def fail():
        raise RuntimeError('controller stopped')
    ledger.check = fail
    c = PolicyCoordinator(fixture_policy('fixed-resident'), budget_mib=10,
        emergency_free_mib=0, operation_headroom_mib=0, demand_ledger=ledger)
    with pytest.raises(RuntimeError, match='controller stopped'):
        c.acquire('s', 1, .1)
    assert not ledger.claims


@pytest.mark.parametrize('local_used,global_used,create_amount', [
    (95, 95, 10), (20, 195, 10),
])
def test_blocked_creation_head_does_not_resample_existing_vm_claims(
        local_used, global_used, create_amount):
    from clawbox.experiments.policy import AdmissionRequest
    ledger = DemandLedger(sample=lambda: (global_used*MIB, 1000*MIB), capacity=200*MIB)
    c = PolicyCoordinator(fixture_policy('predicted-resident'),
        budget_mib=100, emergency_free_mib=0, operation_headroom_mib=0,
        physical_sample=lambda: (local_used*MIB, 1000*MIB), demand_ledger=ledger)
    reads = []
    def sample():
        reads.append(True)
        return 0, 0
    with c._condition:
        ledger.add(('active', 'tool_admission'), scope=c.demand_scope,
                   amount=MIB, local_amount=MIB, sample=sample)
        reads.clear()
        create, tool = object(), object()
        c._waiters.extend((create, tool))
        c._waiter_requests[create] = AdmissionRequest('new', create_amount*MIB, 'create', False)
        c._waiter_requests[tool] = AdmissionRequest('active', MIB, 'tool_admission', False)
        c._progress_waiters.add(tool)
        assert c._admission_head_locked() is tool
        assert not reads


def test_creation_head_still_samples_pending_growth_when_it_can_change_decision():
    from clawbox.experiments.policy import AdmissionRequest
    c = PolicyCoordinator(fixture_policy('predicted-resident'),
        budget_mib=100, emergency_free_mib=0, operation_headroom_mib=0,
        physical_sample=lambda: (80*MIB, 1000*MIB))
    observed = [0]
    with c._condition:
        c.demand.add(('active', 'tool_admission'), scope=c.demand_scope,
            amount=30*MIB, local_amount=30*MIB, sample=lambda: (observed[0], observed[0]))
        create, tool = object(), object()
        c._waiters.extend((create, tool))
        c._waiter_requests[create] = AdmissionRequest('new', 10*MIB, 'create', False)
        c._waiter_requests[tool] = AdmissionRequest('active', MIB, 'tool_admission', False)
        c._progress_waiters.add(tool)
        assert c._admission_head_locked() is tool  # Unmaterialized growth still blocks creation.
        observed[0] = 30*MIB
        assert c._admission_head_locked() is create  # Already-resident growth is not charged twice.


def test_no_psi_reclaim_signal_recovers_without_assuming_guest_backing_is_freed(tmp_path, monkeypatch):
    from clawbox.experiments import admission
    now = [0.0]
    monkeypatch.setattr(admission.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(admission.os, 'sysconf', lambda _: 4096, raising=False)
    stats = tmp_path / 'memory.stat'
    stats.write_text('pgscan 0\npgsteal 0\n')
    ledger = DemandLedger(sample=lambda: (950, 1000), capacity=1000, cgroup=tmp_path)
    with ledger.condition:
        assert not ledger.reasons(0)
        now[0] = .2; stats.write_text('pgscan 4000\npgsteal 20\n')
        assert 'sustained_memory_congestion' in ledger.reasons(0)
        now[0] = .5
        assert 'sustained_memory_congestion' in ledger.reasons(0)
        for stamp in (.51, .52, .53, .54):
            now[0] = stamp
            assert 'sustained_memory_congestion' in ledger.reasons(0)
        now[0] = 1.3
        assert not ledger.reasons(40)  # retained charge unchanged; predicted demand still fits
        assert ledger.reasons(51) == ('global_memory_budget',)


@pytest.mark.parametrize('scale,expected', [(1, 21), (.8, 26), (.75, 28)])
def test_resident_capacity_survives_creation_until_cleanup(scale, expected):
    from math import ceil
    c = PolicyCoordinator(fixture_policy('uncontrolled-resident'),
                          budget_mib=128*1024, emergency_free_mib=0, operation_headroom_mib=0,
                          resident_capacity_accounting=True,
                          physical_sample=lambda: (0, 128*1024*MIB))
    charge = ceil(6144 * scale)
    for i in range(expected):
        c.acquire(str(i), charge, .1, wait_class='create')
        c.release(str(i), charge, wait_class='create')
    # Creation completed and RSS is zero; nominal capacity must still be held.
    with pytest.raises(AdmissionTimeout):
        c.acquire('extra', charge, .01, wait_class='create')
    c.unregister('0')
    c.acquire('extra', charge, .1, wait_class='create')
    c.release('extra', charge, wait_class='create')
    c.unregister('extra')
    assert len(c._resident_capacity_claims) == expected - 1


@pytest.mark.parametrize('pure_ledger', [False, True])
def test_resident_capacity_admission_ignores_physical_pressure_only_when_enabled(pure_ledger):
    c = PolicyCoordinator(fixture_policy('uncontrolled-resident'),
                          budget_mib=100, emergency_free_mib=10, operation_headroom_mib=0,
                          startup_headroom_mib=200,
                          resident_capacity_accounting=pure_ledger,
                          physical_sample=lambda: (150*MIB, 0))
    c.set_new_session_admission_blocked(True)
    c.demand.congested = True
    if not pure_ledger:
        with pytest.raises(AdmissionTimeout):
            c.acquire('extra', 100, .01, wait_class='create')
        return
    c.acquire('extra', 100, .1, wait_class='create')
    assert c.startup_headroom_bytes == 0
    c.release('extra', 100, wait_class='create')
    with pytest.raises(AdmissionTimeout):
        c.acquire('blocked', 1, .01, wait_class='create')
    c.unregister('extra')
    c.acquire('next', 100, .1, wait_class='create')


def test_pure_ledger_does_not_read_physical_admission_samplers():
    def unexpected():
        raise AssertionError('physical admission must not run')
    c = PolicyCoordinator(fixture_policy('uncontrolled-resident'),
                          budget_mib=10, emergency_free_mib=10, operation_headroom_mib=0,
                          resident_capacity_accounting=True, physical_sample=unexpected)
    c.demand.sample = unexpected
    c.demand.check = unexpected
    c.pressure_relief = unexpected
    c.acquire('a', 10, .1, wait_class='create')
    with pytest.raises(AdmissionTimeout):
        c.acquire('b', 1, .01, wait_class='create')
