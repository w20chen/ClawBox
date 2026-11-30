from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time
import pytest
from clawbox.experiments.spec import IdlePageReclaimSpec
from test_runtime_checkpoint import setup, VM


class PageVM(VM):
    role = 'tool'
    def __init__(self, reclaimed=64*1024**2, action=lambda: None):
        super().__init__()
        self.reclaims = 0
        self.reclaimed = reclaimed
        self.reclaim_action = action
    def reclaim_idle_pages(self, spec):
        self.reclaims += 1
        self.reclaim_action()
        return {'observed_reclaimed_bytes': self.reclaimed, 'native': {'rebased_bytes': self.reclaimed}}


def coordinator(tool=None, reclaimed=64*1024**2):
    c = setup('always', tool or PageVM(reclaimed))
    c._sessions['session'].runtime_lifecycle = PageVM(reclaimed)
    c.idle_page_reclaim = IdlePageReclaimSpec()
    return c


def test_reclaim_preserves_vms_then_allows_checkpoint_without_repeat_write():
    c = coordinator()
    state = c._sessions['session']
    assert c.evict_one_for_watermark()
    assert state.lifecycle.resident and state.runtime_lifecycle.resident
    assert c.pause_count == 0 and state.eviction_eligible
    assert c.evict_one_for_watermark()
    assert not state.lifecycle.resident and not state.runtime_lifecycle.resident
    assert state.lifecycle.reclaims == state.runtime_lifecycle.reclaims == 1
    assert c.pause_count == 2


def test_insufficient_release_immediately_checkpoints_pair():
    c = coordinator(reclaimed=0)
    assert c.evict_one_for_watermark()
    assert c.pause_count == 2


def test_reclaim_failure_propagates_without_silent_checkpoint_fallback():
    def fail(): raise RuntimeError('native rebase failure')
    c = coordinator(PageVM(action=fail))
    with pytest.raises(RuntimeError, match='native rebase failure'):
        c.evict_one_for_watermark()
    assert c.pause_count == 0
    assert not c._sessions['session'].eviction_in_progress


def test_model_response_is_fenced_during_page_reclaim():
    entered, finish, delivered = Event(), Event(), Event()
    def reclaim():
        entered.set()
        assert finish.wait(3)
    c = coordinator(PageVM(action=reclaim))
    with ThreadPoolExecutor(2) as pool:
        operation = pool.submit(c.evict_one_for_watermark)
        assert entered.wait(1)
        def response():
            c.complete_model_wait('session', 'request')
            delivered.set()
        returned = pool.submit(response)
        until = time.monotonic()+1
        while not c._sessions['session'].response_ready and time.monotonic()<until:
            time.sleep(.001)
        assert not delivered.is_set()
        finish.set()
        assert operation.result(timeout=2)
        returned.result(timeout=2)
    assert delivered.is_set()


def test_untried_idle_pair_precedes_repeat_whole_checkpoint():
    c = coordinator()
    assert c.evict_one_for_watermark()
    c.register('other', PageVM())
    c.begin_model_wait('other', 'other-request')
    with c._condition:
        c._sessions['session'].last_used = 0
        assert c._select_victim_locked(exclude='').session_id == 'other'
