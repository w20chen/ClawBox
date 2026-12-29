from experiment_fixtures import policy as fixture_policy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
import time

import pytest

from clawbox.experiments.admission import DemandLedger
from clawbox.experiments.numa_placement import CpuMonitor, SessionPlacement
from clawbox.experiments.policy import PolicyCoordinator, AdmissionTimeout
from clawbox.experiments.spec import ExecutionSpec, ExperimentSpec
from test_supernode import nodes

MIB=1024**2


def scheduler(*, used=(0,0), cpu=(0.,0.), overcommit=1, capacity=20):
    ledger=DemandLedger(sample=lambda:(sum(used)*MIB,100*MIB),capacity=capacity*MIB)
    domains={}
    for i in range(2):
        coordinator=PolicyCoordinator(fixture_policy('fixed-resident'),
            budget_mib=10,emergency_free_mib=0,operation_headroom_mib=0,
            physical_sample=lambda i=i:(used[i]*MIB,100*MIB),
            demand_ledger=ledger,demand_scope=f'n{i}')
        domains[f'n{i}']=SimpleNamespace(coordinator=coordinator,cpus=f'{2*i}-{2*i+1}')
    monitor=SimpleNamespace(sample=lambda:{f'n{i}':{'cpu_utilization':cpu[i],
        'scheduling_pressure':None} for i in range(2)})
    events=[]
    return SessionPlacement(domains,cpu_overcommit=overcommit,monitor=monitor,emit=events.append),ledger,events


def test_pressure_spacing_uses_fresh_native_first_tokens_and_measured_cpu():
    from test_gpu_policy import signal, waiting
    from test_snapshot_timing import return_coordinator
    c = return_coordinator()
    waiting(c)
    assert c.creation_spacing(time.monotonic(), 1., 16, 2) == (0., None)
    for seq, (phase, stamp) in enumerate([('queued', 4.), ('queued', 5.), ('first_token', 6.)]):
        signal(c, event=phase, signal_sequence=seq, t=stamp)
    now = time.monotonic()
    assert c.creation_spacing(now, 0., 16, 2) == (1., 2.)
    assert c.creation_spacing(now, .8125, 16, 2) == (1.5, 2.)
    assert c.creation_spacing(now, 1., 16, 2) == (3., 2.)
    assert c.creation_spacing(now + c.policy.gpu_signal_max_age_seconds, 1., 16, 2) == (0., None)
    assert len(c._first_tokens) == 1


@pytest.mark.parametrize('role,engine,age', [('P', 'A', 0.), ('A', 'other', 0.), ('A', 'A', 60.)])
def test_no_spacing_from_partial_or_stale_signals(role, engine, age):
    from test_gpu_policy import signal, waiting
    from test_snapshot_timing import return_coordinator
    c = return_coordinator()
    waiting(c)
    signal(c, event='queued', t=1.)
    signal(c, event='first_token', t=5., role=role, engine_id=engine, signal_age_seconds=age)
    assert c.creation_spacing(time.monotonic(), 1., 16, 2) == (0., None)


def test_pacing_prefers_free_node_and_waits_without_holding_memory(monkeypatch):
    from clawbox.experiments.control_timing import timing_details, trace_scope
    s, ledger, events = scheduler(overcommit=10)
    for domain in s.domains.values():
        monkeypatch.setattr(domain.coordinator, 'creation_spacing', lambda *args: (.05, 1.))
    assert s.acquire('one', vcpus=1, memory_mib=1, timeout=1) == 'n0'
    assert s.acquire('two', vcpus=1, memory_mib=1, timeout=1) == 'n1'
    s._last_creation['n0'] = time.monotonic()
    with timing_details(False), trace_scope('session_placement_timing', events.append, 'next'):
        assert s.acquire('next', vcpus=1, memory_mib=1, timeout=1, fixed='n0') == 'n0'
    assert events[-1]['queue_wait_seconds_by_reason']['placement.return_pressure_wait'] > .02
    assert events[-2]['return_pressure_wait_seconds'] > .02
    assert ledger.pending() == 3*MIB


@pytest.mark.parametrize('fixed', [None, 'n0'])
def test_arbitration_wait_is_queue_in_light_timing(fixed):
    from clawbox.experiments.control_timing import timing_details, trace_scope
    placement, _, _ = scheduler()
    gate = (placement._load_placement_gate if fixed is None
            else placement._fixed_placement_gates[fixed])
    permits = len(placement.domains) if fixed is None else 1
    for _ in range(permits):
        assert gate.acquire(blocking=False)
    events = []
    try:
        with timing_details(False), trace_scope('session_placement_timing', events.append, 'queued'):
            with pytest.raises(AdmissionTimeout, match='arbitration'):
                placement.acquire('queued', vcpus=2, memory_mib=1, timeout=.05, fixed=fixed)
    finally:
        for _ in range(permits):
            gate.release()
    event = events[0]
    assert event['resource_queue_wait_seconds'] >= .04
    assert event['duration_seconds'] - event['resource_queue_wait_seconds'] < .04
    assert event['resource_queue_intervals']
    assert not placement.waiting
    assert not placement.sessions


@pytest.mark.parametrize('wait_class,queued_mib,expected_blocked,queue_reason', [
    ('restore', 1, True, 'fifo_predecessor'),
    ('create', 1, True, 'fifo_predecessor'),
    ('create', 11, False, None),  # Existing progress bypasses blocked creation.
    ('tool_admission', 1, False, None),  # Feasible bounded progress prefix.
    ('tool_admission', 9, True, 'configured_memory_budget'),
])
def test_resume_candidate_observes_admission_predecessors_when_own_restore_fits(
    wait_class, queued_mib, expected_blocked, queue_reason,
):
    from clawbox.experiments.policy import AdmissionRequest
    from clawbox.experiments.session_binding import choose_resume
    placement, ledger, _ = scheduler()
    source = placement.domains['n0'].coordinator
    placement.suspended['session'] = ('n0', 2, 'template')
    ticket = object()
    with ledger.condition:
        source._waiters.append(ticket)
        source._waiter_requests[ticket] = AdmissionRequest('older',queued_mib*MIB,wait_class,False)
        if wait_class != 'create':
            source._progress_waiters.add(ticket)
        source._lifecycle_wait_samples['restore'].extend([8.,12.])
    before = (tuple(source._waiters), dict(source._waiter_requests), set(source._progress_waiters))
    candidates = placement.resume_candidates('session',memory_mib=2)
    home = candidates['n0']
    assert home['safety_reasons'] == []  # The individual restore fits available capacity.
    assert home['eligible'] is True
    assert home['blocked'] is expected_blocked
    assert home['restore_admission_queue']['blocked'] is expected_blocked
    assert home['restore_admission_queue']['reasons'] == ([queue_reason] if queue_reason else [])
    assert home['resource_wait_seconds'] == (10. if expected_blocked else 0.)
    assert candidates['n1']['resource_wait_seconds'] == 0.
    selected,_ = choose_resume('n0',candidates,policy='load-aware',threshold_seconds=0.)
    assert selected == ('n1' if expected_blocked else 'n0')
    assert (tuple(source._waiters),dict(source._waiter_requests),set(source._progress_waiters)) == before
    assert not ledger.claims
    assert not placement.sessions  # Selection observes; it does not acquire CPU or memory.


def test_resume_candidate_uses_demand_headroom_only_for_real_restores():
    placement, _, _ = scheduler()
    placement.suspended['session'] = ('n0', 2, 'template')
    for domain in placement.domains.values():
        coordinator = domain.coordinator
        coordinator.policy = fixture_policy('predicted-wait-snapshot', snapshot_timing=dict(
            initial_checkpoint_seconds=2., initial_restore_seconds=3., prewarm_memory_budget_mib=16,
            demand_restore_headroom=True))
        coordinator.progress_budget_bytes = 12 * MIB
    demand = placement.resume_candidates('session', memory_mib=11)['n1']
    assert demand['blocked'] is False
    assert demand['eligible'] is True
    speculative = placement.resume_candidates('session', memory_mib=11, speculative=True)['n1']
    assert speculative['blocked'] is True
    assert speculative['eligible'] is False


def test_resume_queue_observation_skips_duplicate_inflight_lifecycle_waiter():
    from clawbox.experiments.policy import AdmissionRequest
    placement,ledger,_ = scheduler()
    source = placement.domains['n0'].coordinator
    placement.suspended['session'] = ('n0',2,'template')
    ticket = object()
    with ledger.condition:
        source._waiters.append(ticket)
        source._waiter_requests[ticket] = AdmissionRequest('other',MIB,'restore',False)
        source._progress_waiters.add(ticket)
        ledger.add(('other','restore'),scope='n0',amount=MIB,local_amount=MIB)
    candidates = placement.resume_candidates('session',memory_mib=1)
    assert candidates['n0']['blocked'] is False
    assert candidates['n0']['restore_admission_queue']['queued_requests'] == 1
    assert len(ledger.claims) == 1


def test_resume_queue_batch_limit_has_unknown_wait_without_measured_history():
    from clawbox.experiments.policy import AdmissionRequest
    placement,ledger,_ = scheduler()
    source = placement.domains['n0'].coordinator
    source._PROGRESS_WAKE_BATCH = 1
    placement.suspended['session'] = ('n0',2,'template')
    ticket = object()
    with ledger.condition:
        source._waiters.append(ticket)
        source._waiter_requests[ticket] = AdmissionRequest('other',MIB,'tool_admission',False)
        source._progress_waiters.add(ticket)
    row = placement.resume_candidates('session',memory_mib=1)['n0']
    assert row['safety_reasons'] == []
    assert row['restore_admission_queue']['reasons'] == ['fifo_predecessor']
    assert row['blocked'] is True
    assert row['resource_wait_seconds'] is None
    assert row['resource_wait_source'] == 'unknown'


def test_reporting_does_not_probe_live_claims():
    s,ledger,_=scheduler()
    def slow_charge():
        pytest.fail('periodic reporting must reuse admission observations')
    with ledger.condition:
        ledger.add(('old','create'),scope='n0',amount=MIB,local_amount=MIB)
        ledger.claims['old','create'].sample=slow_charge
    report = s.sample()['n0']
    assert report['outstanding_bytes'] is None
    assert report['remaining_budget_bytes'] is None
    assert report['outstanding_nominal_upper_bound_bytes'] == MIB


def test_periodic_reporting_never_waits_behind_admission_lock():
    scheduler_state, ledger, _ = scheduler()
    entered, release = Event(), Event()

    def hold_admission():
        with ledger.condition:
            entered.set()
            assert release.wait(2)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold_admission)
        assert entered.wait(1)
        started = time.monotonic()
        row = scheduler_state.sample(blocking=False)
        assert time.monotonic() - started < .1
        assert all(value == {"measurement": "unavailable_admission_lock_busy"}
                   for value in row.values())
        release.set()
        holder.result()


def test_queue_snapshot_separates_requests_tasks_and_resident_vms():
    from clawbox.experiments.policy import AdmissionRequest
    s, ledger, _ = scheduler()
    c = s.domains['n0'].coordinator
    c.register('tool-task', SimpleNamespace(resident=True))
    c.register_runtime('tool-task', SimpleNamespace(resident=True))
    c.register('restore-task', SimpleNamespace(resident=False))
    c.register_runtime('restore-task', SimpleNamespace(resident=True))
    requests = [AdmissionRequest('new-task', MIB, 'create', False),
                AdmissionRequest('tool-task', MIB, 'tool_admission', False),
                AdmissionRequest('tool-task', MIB, 'tool_admission', False),
                AdmissionRequest('restore-task', MIB, 'restore', False)]
    with ledger.condition:
        for ticket, request in enumerate(requests):
            c._waiters.append(ticket)
            c._waiter_requests[ticket] = request
    row = s.sample()['n0']
    assert row['admission_queue_depth'] == 4
    assert row['admission_queue_depth_by_class'] == {'create': 1, 'tool_admission': 2, 'restore': 1}
    assert row['admission_queue_tasks'] == 3
    assert row['tool_admission_queue_tasks'] == 1
    assert row['admission_queue_resident_vms'] == 3
    assert row['admission_queue_oldest_seconds'] >= 0


def test_low_pressure_placement_does_not_sample_live_claims():
    s, ledger, events = scheduler()
    with ledger.condition:
        ledger.add(('old', 'tool_admission'), scope='n0', amount=MIB, local_amount=MIB)
        ledger.claims['old', 'tool_admission'].sample = lambda: pytest.fail(
            'placement must not read every live VM when nominal demand fits')
    assert s.acquire('new', vcpus=1, memory_mib=1, timeout=.2) in s.domains
    assert events[-1]['outstanding_bytes_kind'] == 'nominal_upper_bound'


@pytest.mark.parametrize('used,capacity,reason', [
    ((10, 0), 20, 'configured_memory_budget'),
    ((4, 4), 9, 'global_memory_budget'),
])
def test_ranking_uses_one_unlocked_sample_when_base_usage_already_blocks(used, capacity, reason):
    s, ledger, _ = scheduler(used=used, capacity=capacity)
    c = s.domains['n0'].coordinator
    readings = []
    def read():
        readings.append(ledger.condition._is_owned())
        return used[0]*MIB, 100*MIB
    c.physical_sample = read
    with ledger.condition:
        ledger.add(('old', 'create'), scope='n0', amount=MIB, local_amount=MIB)
        _, resident, pending, blockers, _, _ = s._placement_memory('n0', 2)
    assert (resident, pending, blockers) == (used[0]*MIB, MIB, (reason,))
    assert readings == [False]
    assert ledger.pending_exact_count == 0


def test_return_growth_is_priced_in_ranking_and_rechecked_at_admission():
    from test_gpu_policy import waiting
    from test_snapshot_timing import return_coordinator

    placement, ledger, events = scheduler(used=(4, 5))
    for key, domain in placement.domains.items():
        c = domain.coordinator = PolicyCoordinator(
            return_coordinator().policy, budget_mib=10, emergency_free_mib=0,
            startup_headroom_mib=1, restore_growth_margin_mib=4,
            operation_headroom_mib=1, demand_scope=key, demand_ledger=ledger,
            physical_sample=domain.coordinator.physical_sample)
        waiting(c, 'resident-' + key)
    first = placement.domains['n0'].coordinator
    waiting(first, 'swapped')
    first._sessions['swapped'].lifecycle.resident = False
    assert placement.acquire('new', vcpus=2, memory_mib=2, timeout=.2) == 'n1'
    event = events[-1]
    a, b = (event['candidates'][node] for node in ('n0', 'n1'))
    assert a['return_headroom_bytes'] == 4*MIB
    assert a['safety_reasons'] == ['configured_memory_budget']
    assert b['return_headroom_bytes'] == 0 and b['safety_reasons'] == []
    assert b['startup_headroom_bytes'] == MIB
    assert event['creation_admission']['checked_request_bytes'] == 3*MIB
    assert event['creation_admission']['checked_charge_bytes'] == 9*MIB
    # Margins are headroom checks, not additional lifetime claims.
    assert ledger.pending() == 2*MIB


def test_ranking_rechecks_cpu_leases_after_global_memory_read():
    s, ledger, _ = scheduler()
    reading, resume = Event(), Event()
    def read():
        reading.set()
        assert resume.wait(3)
        return 0, 100*MIB
    ledger.sample = read
    s.suspended['returning'] = ('n0', 2, 'tpl')
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(s.acquire, 'new', vcpus=2, memory_mib=1, timeout=2)
        try:
            assert reading.wait(2)
            s.resume_cpu('returning', 'n0', timeout=1)
        finally:
            resume.set()
        assert task.result(3) == 'n1'
    assert len(ledger.claims) == 1
    assert s.sessions['returning'][0] == 'n0'


@pytest.mark.parametrize('used,cpu', [((8,0),(0.,0.)),((0,0),(.9,.1))])
def test_load_aware_selects_lower_pressure_and_reserves_once(used,cpu):
    s,ledger,events=scheduler(used=used,cpu=cpu)
    assert s.acquire('a',vcpus=2,memory_mib=3,timeout=.1)=='n1'
    assert len(ledger.claims)==1 and ledger.pending()==3*MIB
    assert events[0]['compute_domain']=='n1'
    c=s.domains['n1'].coordinator
    charge=[0,0]
    c.register_memory('a',tool=lambda:tuple(charge),lifecycle=lambda:tuple(charge))
    charge[:]=[2*MIB,2*MIB]
    assert ledger.pending()==MIB
    c.release('a',3,wait_class='create');s.release('a')
    assert not ledger.claims and not s.sessions
    assert all(not d.coordinator._resident_capacity_claims for d in s.domains.values())


def test_same_template_does_not_override_lower_load():
    s,ledger,events=scheduler()
    assert s.acquire('a',vcpus=1,memory_mib=1,timeout=.1,template_id='tpl-a')=='n0'
    assert s.acquire('b',vcpus=1,memory_mib=1,timeout=.1,template_id='tpl-a')=='n1'
    assert 'same_template_peers' not in events[-1]
    assert s.session_placement_count == 2
    for sid in ('a','b'):
        node=s.sessions[sid][0]
        s.domains[node].coordinator.release(sid,1,wait_class='create')
        s.release(sid)
    assert not ledger.claims


def test_template_counters_exclude_retries_and_missing_template_ids(monkeypatch):
    s, _, events = scheduler()
    coordinator = s.domains['n0'].coordinator
    original = coordinator.acquire
    attempts = []

    def retry_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise AdmissionTimeout('retry')
        return original(*args, **kwargs)

    monkeypatch.setattr(coordinator, 'acquire', retry_once)
    s.acquire('a', vcpus=1, memory_mib=1, timeout=.2, template_id='tpl')
    assert len(attempts) == 2
    assert s.session_placement_count == 1
    for sid in ('b', 'c'):
        s.acquire(sid, vcpus=1, memory_mib=1, timeout=.2, fixed='n1')
    assert s.session_placement_count == 3


def test_static_placement_does_not_silently_reselect():
    s,ledger,_=scheduler(used=(10,0))
    with pytest.raises(AdmissionTimeout):
        s.acquire('a',vcpus=2,memory_mib=1,timeout=.01,fixed='n0')
    assert not ledger.claims and not s.sessions


def test_cpu_checks_and_memory_reservations_are_atomic():
    s,ledger,_=scheduler()
    barrier=Barrier(3)
    def reserve(i):
        barrier.wait()
        try:return s.acquire(str(i),vcpus=2,memory_mib=3,timeout=.05)
        except AdmissionTimeout:return None
    with ThreadPoolExecutor(3) as pool:
        selected=list(pool.map(reserve,range(3)))
    assert sorted(x for x in selected if x)==['n0','n1']
    assert selected.count(None)==1
    assert ledger.pending()==6*MIB and len(ledger.claims)==2


def test_global_memory_budget_rejects_cross_node_race():
    s,ledger,_=scheduler(capacity=5)
    s.acquire('a',vcpus=2,memory_mib=3,timeout=.05)
    with pytest.raises(AdmissionTimeout):
        s.acquire('b',vcpus=2,memory_mib=3,timeout=.02)
    assert ledger.pending()==3*MIB and len(s.sessions)==1


def test_waiting_placement_read_cost_is_bounded_by_sampling_epoch(monkeypatch):
    from clawbox.experiments import numa_placement
    now=[100.]
    monkeypatch.setattr(numa_placement.time,'monotonic',lambda:now[0])
    s,ledger,_=scheduler()
    reads=[0]
    def charge():
        reads[0]+=1
        return 0,0
    with ledger.condition:
        for i in range(60):
            ledger.add((str(i),'create'),scope='n0',amount=MIB,local_amount=MIB,sample=charge)
        reads[0]=0
        s._placement_memory('n0',1)
        first=reads[0]
        assert first>0
        for _ in range(300):
            s._placement_memory('n0',1)
        assert reads[0]==first
        now[0]+=.21
        s._placement_memory('n0',1)
        assert reads[0]>first


def test_stale_placement_ranking_never_bypasses_live_memory_admission():
    used=[0,0]
    s,ledger,_=scheduler(used=used)
    with ledger.condition:
        for key in s.domains:
            s._placement_memory(key,1)
    used[:]=[10,10]
    with pytest.raises(AdmissionTimeout):
        s.acquire('new',vcpus=1,memory_mib=1,timeout=.01)
    assert not ledger.claims and not s.sessions


def test_placement_event_failure_releases_claim_and_cpu_slot():
    s,ledger,_=scheduler()
    for domain in s.domains.values():
        domain.coordinator.resident_capacity_accounting = True
    def fail(_):raise OSError('event sink failed')
    s.emit=fail
    with pytest.raises(OSError,match='event sink'):
        s.acquire('a',vcpus=2,memory_mib=3,timeout=.1)
    assert not ledger.claims and not s.sessions
    assert s.session_placement_count == 0


def test_impossible_cpu_request_fails_actionably():
    s,ledger,_=scheduler()
    with pytest.raises(ValueError,match='placement_cpu_overcommit'):
        s.acquire('a',vcpus=3,memory_mib=1,timeout=.1)
    assert not ledger.claims


def test_impossible_memory_request_fails_without_waiting_for_timeout():
    s,ledger,_=scheduler()
    with pytest.raises(ValueError, match='compute-node HIGH watermark'):
        s.acquire('a',vcpus=2,memory_mib=11,timeout=.1)
    assert not ledger.claims




def test_cpu_monitor_measures_deltas_and_reports_missing_pressure(tmp_path):
    (tmp_path/'stat').write_text('cpu0 10 0 0 90 0 0 0 0 0 0\n')
    m=CpuMonitor({'n':'0'},proc=tmp_path,interval=0)
    assert m.values['n']['cpu_utilization'] is None
    (tmp_path/'stat').write_text('cpu0 40 0 0 160 0 0 0 0 0 0\n')
    measured=m.sample()['n']
    assert measured['cpu_utilization']==pytest.approx(.3)
    assert measured['scheduling_pressure'] is None
    with pytest.raises(RuntimeError,match='missing'):
        CpuMonitor({'n':'1'},proc=tmp_path)




@pytest.mark.parametrize('value',[0,float('inf'),float('nan')])
def test_cpu_overcommit_must_be_finite_and_at_least_one(value):
    with pytest.raises(ValueError):ExecutionSpec(placement_cpu_overcommit=value)


def test_resident_capacity_placement_ignores_physical_pressure_and_watermark():
    s, ledger, events = scheduler(used=(100, 100), capacity=1, overcommit=100)
    for domain in s.domains.values():
        domain.coordinator.resident_capacity_accounting = True
        domain.coordinator.set_new_session_admission_blocked(True)
    assert s.acquire('a', vcpus=2, memory_mib=10, timeout=.1, fixed='n0') == 'n0'
    c = s.domains['n0'].coordinator
    c.release('a', 10, wait_class='create')
    with pytest.raises(AdmissionTimeout):
        s.acquire('b', vcpus=2, memory_mib=1, timeout=.01, fixed='n0')
    c.unregister('a')
    s.release('a')
    assert s.acquire('b', vcpus=2, memory_mib=10, timeout=.5, fixed='n0') == 'n0'
