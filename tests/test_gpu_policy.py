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


def test_tool_warm_publishes_preparation_time_even_if_protected(monkeypatch):
    from clawbox.experiments.spec import SnapshotTimingSpec
    monkeypatch.setattr('clawbox.experiments.policy.time.monotonic', lambda: 100.)
    c = coordinator(snapshot_next_use_residency=True, snapshot_timing=SnapshotTimingSpec(
        initial_checkpoint_seconds=1, initial_restore_seconds=2,
        initial_queue_seconds=3, prewarm_memory_budget_mib=4096))
    waiting(c)
    vm = c._sessions['session'].lifecycle
    vm.uses_tool_warm = True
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
