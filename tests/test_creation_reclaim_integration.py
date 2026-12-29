"""Exercise the actual creation queue, watermark controller and reclaim workers together."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from clawbox.experiments.policy import MIB
from test_gpu_policy import _priced_tools
from test_numa_joint import controller


@pytest.mark.parametrize('need_mib', [8, 12])
def test_creation_rechecks_physical_usage_without_waiting_for_batch(tmp_path, need_mib):
    # Two estimates cover an 8 MiB hole. A 12 MiB hole would justify a
    # third save, but the ordinary batch must still leave workers for restores.
    c = _priced_tools(tmp_path, [('first', 5*MIB, 160, .2), ('second', 5*MIB, 120, .2),
                                ('third', 5*MIB, 90, .2)], snapshot_cost_aware_reclaim=True)
    wm, _, _ = controller('joint')
    wm.coordinator, wm.borrower = c, None
    wm.shared_pool.snapshot_transfer_concurrency = 8
    started = {sid: Event() for sid in c._sessions}
    finish = {sid: Event() for sid in c._sessions}
    rechecked = Event()
    used = 32*MIB
    c.physical_sample = lambda: (used, 64*MIB)

    def checkpoint(sid):
        nonlocal used
        started[sid].set()
        assert finish[sid].wait(5)
        c._sessions[sid].lifecycle.resident = False
        if sid == 'first':
            # The first VM and unrelated host progress now cover the gap.
            used -= need_mib*MIB
        return .2

    def relieve(context, exclude):
        action = wm._joint_relieve_pressure(context=context, exclude=exclude,
                                            reason='memory_admission')
        if started['first'].is_set() and started['second'].is_set() and action == 'wait':
            rechecked.set()
        return action != 'wait'

    for sid, state in c._sessions.items():
        state.lifecycle.checkpoint_and_evict = lambda sid=sid: checkpoint(sid)
    c.pressure_relief = relieve
    stale = c.victim_plan('other', gap=20*MIB, creation=True)[0]
    with ThreadPoolExecutor(4) as workers, ThreadPoolExecutor(1) as submitter:
        wm.set_reclaim_executor(workers)
        admission = submitter.submit(c.acquire, 'incoming', need_mib, 5, wait_class='create')
        try:
            assert started['first'].wait(2) and started['second'].wait(2)
            c.memory_released()  # a wakeup without any actual free pages
            assert rechecked.wait(2)
            assert c.reclaim_pending('local', 10*MIB)
            assert not admission.done() and not c.demand.claims
            assert not started['third'].is_set()
            # A second trigger with a larger shortfall cannot claim this VM twice.
            assert not c.evict_one_for_watermark(exclude='other', candidate=stale, gap=20*MIB)
            finish['first'].set()
            admission.result(timeout=2)
            assert ('incoming', 'create') in c.demand.claims
            assert c._sessions['second'].eviction_in_progress
            assert not started['third'].is_set()
            c.release('incoming', need_mib, wait_class='create')
        finally:
            for ready in finish.values():
                ready.set()
            wm.stop()
    assert c.pause_count == 2
    assert not c.demand.claims and not c.demand.reclaiming and not c._waiter_requests
    assert not wm._creation_jobs and not wm._reclaim_jobs
    assert not any(state.eviction_in_progress for state in c._sessions.values())
