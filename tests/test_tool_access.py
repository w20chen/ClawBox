from types import SimpleNamespace
from threading import Event
import json

import numpy as np
import pytest

from clawbox.experiments.tool_access import ToolAccessHistory, tool_profile_key
from clawbox.experiments.spec import SnapshotPageManagementSpec
from clawbox.experiments.page_prefetch import SnapshotPagePrefetchController


class VM:
    role = 'tool'
    template = 'tool-template'
    sandbox_id = 'test'
    _generation = 0
    resident = True


class Backend:
    def __init__(self):
        self.rows = {}
        self.idle = set()
        self.armed = []
    def scan(self, vm, cgroup):
        return np.array(self.rows[vm], dtype=np.uint64).reshape((-1, 2))
    def arm(self, pfns):
        self.armed.append(set(pfns))
        self.idle.update(pfns)
    def accessed(self, pfns):
        return set(pfns) - self.idle
    def close(self):
        pass


def tracker(steps=2):
    backend, events = Backend(), []
    history = ToolAccessHistory(SimpleNamespace(access_history_steps=steps), events.append, backend=backend)
    return history, backend, events


def test_read_access_is_hot_but_untouched_resident_page_is_not():
    history, backend, events = tracker()
    vm = VM()
    backend.rows[vm] = [(4096, 10), (8192, 11)]
    history.begin(vm, 'read', None)
    backend.idle.remove(10)  # A read: no dirty bit or PFN change.
    history.finish(vm, 'read')
    assert history.profile(vm) == {4096: 1}
    assert events[-1]['present_pages'] == 2
    assert events[-1]['accessed_pages'] == 1


def test_cow_and_new_faults_are_conservatively_hot_and_history_expires():
    history, backend, _ = tracker()
    vm = VM()
    backend.rows[vm] = [(4096, 10)]
    history.begin(vm, 'a', None)
    backend.rows[vm] = [(4096, 12), (8192, 13)]
    backend.idle.update({12, 13})  # Migration/new PFNs must not be called cold.
    history.finish(vm, 'a')
    assert history.profile(vm) == {4096: 1, 8192: 1}
    for name in ('b', 'c'):
        history.begin(vm, name, None)
        history.finish(vm, name)
    assert history.profile(vm) == {}


def test_tool_keys_keep_distinct_histories_and_publish_comparable_reuse():
    history, backend, events = tracker(steps=3)
    vm = VM()
    backend.rows[vm] = [(4096, 10), (8192, 11)]
    history.begin(vm, 'pytest-1', None, 'exec:pytest')
    backend.idle.remove(10)
    history.finish(vm, 'pytest-1')
    history.begin(vm, 'git', None, 'exec:git')
    backend.idle.remove(11)
    history.finish(vm, 'git')
    history.begin(vm, 'pytest-2', None, 'exec:pytest')
    backend.idle.remove(10)
    history.finish(vm, 'pytest-2')
    assert history.profile(vm, 'exec:pytest') == {4096: 2}
    assert history.profile(vm, 'exec:git') == {8192: 1}
    row = [event for event in events if event.get('event') == 'snapshot_tool_access'][-1]
    assert row['tool_profile_key'] == 'exec:pytest'
    assert row['same_key_current_coverage'] == 1
    assert row['previous_window_same_key'] is False
    assert row['previous_window_current_coverage'] == 0


def test_same_template_tool_history_bootstraps_a_new_vm_before_generic_fallback():
    history, backend, _ = tracker(steps=3)
    learned = VM()
    fresh = VM()
    backend.rows[learned] = [(4096, 10), (8192, 11)]
    history.begin(learned, 'pytest', None, 'exec:pytest')
    backend.idle.remove(10)
    history.finish(learned, 'pytest')

    assert history.profile(fresh, 'exec:pytest') == {4096: 1}
    assert history.profile_source(fresh, 'exec:pytest') == 'template_tool_key'
    fresh.template = 'other-template'
    assert history.profile(fresh, 'exec:pytest') == {}
    assert history.profile_source(fresh, 'exec:pytest') == 'vm_history'


def test_each_tool_key_is_sampled_once_before_its_interval():
    history, backend, _ = tracker()
    history.spec.access_sample_every = 8
    vm = VM()
    backend.rows[vm] = [(4096, 10)]
    assert history.begin(vm, 'pytest-1', None, 'exec:pytest') is True
    history.finish(vm, 'pytest-1')
    assert history.begin(vm, 'pytest-2', None, 'exec:pytest') is False
    history.finish(vm, 'pytest-2')
    assert history.begin(vm, 'git-1', None, 'exec:git') is True
    history.finish(vm, 'git-1')


def test_prefetch_hit_event_reports_only_pages_covered_by_the_sample():
    history, backend, events = tracker()
    vm = VM()
    backend.rows[vm] = [(4096, 10), (8192, 11)]
    history.register_prefetch(vm, {4096, 8192, 12288}, predicted_pages={4096, 12288},
                              profile_key='exec:pytest', profile_source='tool_key')
    history.begin(vm, 'pytest', None, 'exec:pytest')
    backend.idle.remove(10)
    history.finish(vm, 'pytest')
    row = [event for event in events
           if event.get('event') == 'snapshot_hot_prefetch_observed'][-1]
    assert row['planned_pages'] == 3
    assert row['sampled_planned_pages'] == 2
    assert row['unobserved_planned_pages'] == 1
    assert row['used_prefetched_pages'] == 1
    assert row['sampled_prefetch_hit_rate'] == .5
    assert row['sampled_predicted_pages'] == 1
    assert row['used_predicted_pages'] == 1
    assert row['sampled_predicted_hit_rate'] == 1
    assert row['sampled_spatial_pages'] == 1
    assert row['used_spatial_pages'] == 0
    assert row['sampled_spatial_hit_rate'] == 0


def test_tool_profile_key_uses_clawtune_normalized_command_heads(monkeypatch):
    monkeypatch.setattr('clawbox.tuning.clawtune.shell_command_heads',
                        lambda command: ['cd', 'pytest'] if command else [])
    assert tool_profile_key('exec', 'cd /repo && /usr/bin/pytest -q') == 'exec:pytest'
    assert tool_profile_key('filesystem', None) == 'filesystem'
    assert tool_profile_key('exec', None) == 'exec'


def test_shared_alias_begin_does_not_erase_another_vms_read():
    history, backend, _ = tracker()
    a, b = VM(), VM()
    backend.rows[a], backend.rows[b] = [(4096, 10)], [(8192, 10)]
    history.begin(a, 'a', None)
    backend.idle.remove(10)
    history.begin(b, 'b', None)
    assert backend.armed == [{10}, set()]
    history.finish(b, 'b')
    history.finish(a, 'a')
    assert history.profile(a) == {4096: 1}
    assert history.profile(b) == {8192: 1}
    assert not history._references


def test_overlapping_tools_form_one_window_and_cancel_does_not_learn():
    history, backend, events = tracker()
    vm = VM()
    backend.rows[vm] = [(4096, 10)]
    history.begin(vm, 'a', None)
    history.begin(vm, 'b', None)
    backend.idle.clear()
    history.finish(vm, 'a')
    assert not events
    history.finish(vm, 'b')
    assert events[-1]['tool_calls'] == 2
    history.begin(vm, 'c', None)
    history.cancel(vm)
    assert len(events) == 1 and not history._references


def test_generation_change_fails_and_releases_arming_ownership():
    history, backend, _ = tracker()
    vm = VM()
    backend.rows[vm] = [(4096, 10)]
    history.begin(vm, 'a', None)
    vm._generation += 1
    with pytest.raises(RuntimeError, match='VM changed'):
        history.finish(vm, 'a')
    assert not history._windows and not history._references


def test_scan_of_one_vm_does_not_serialize_other_vms():
    from concurrent.futures import ThreadPoolExecutor
    history, backend, _ = tracker()
    a,b=VM(),VM()
    backend.rows[a]=[(4096,10)];backend.rows[b]=[(4096,11)]
    entered,release=Event(),Event()
    original=backend.scan
    def scan(vm,cgroup):
        if vm is a:
            entered.set();assert release.wait(5)
        return original(vm,cgroup)
    backend.scan=scan
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(history.begin,a,'a',None)
        try:
            assert entered.wait(2)
            pool.submit(history.begin,b,'b',None).result(timeout=2)
        finally:release.set()
        first.result(timeout=2)
    history.cancel(a);history.cancel(b)


def test_busy_sampling_skips_without_scan_then_retries_next_window():
    history, backend, events = tracker()
    history.spec.access_max_windows = 1
    history.spec.access_sample_every = 8
    a, b = VM(), VM()
    backend.rows[a] = [(4096, 10)]
    # No rows for b: a skipped window must not even scan it.
    history.begin(a, 'a', None)
    history.begin(b, 'b', None)
    history.finish(b, 'b')
    assert events[-1]['reason'] == 'sampling_capacity'
    assert history._active_samples == 1
    history.cancel(a)
    backend.rows[b] = [(4096, 11)]
    history.begin(b, 'retry', None)
    backend.idle.remove(11)
    history.finish(b, 'retry')
    assert history.profile(b) == {4096: 1}
    assert history._active_samples == 0 and not history._references


@pytest.mark.parametrize('operation', ['arm', 'accessed'])
def test_kernel_sampling_io_does_not_block_unsampled_tools(operation):
    from concurrent.futures import ThreadPoolExecutor
    history, backend, _ = tracker()
    history.spec.access_max_windows = 1
    a, b = VM(), VM()
    backend.rows[a] = [(4096, 10)]
    entered, release = Event(), Event()
    original = getattr(backend, operation)
    def blocked(pfns):
        entered.set()
        assert release.wait(5)
        return original(pfns)
    if operation == 'accessed':
        history.begin(a, 'a', None)
    setattr(backend, operation, blocked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = (pool.submit(history.begin, a, 'a', None) if operation == 'arm'
                 else pool.submit(history.finish, a, 'a'))
        try:
            assert entered.wait(2)
            pool.submit(history.begin, b, 'b', None).result(timeout=2)
            pool.submit(history.finish, b, 'b').result(timeout=2)
            assert history.profile(b) == {}
        finally:
            release.set()
        first.result(timeout=2)
    history.cancel(a)
    assert history._active_samples == 0


def test_failed_sampling_releases_capacity_and_propagates_error():
    history, backend, _ = tracker()
    history.spec.access_max_windows = 1
    a = VM()
    with pytest.raises(KeyError):
        history.begin(a, 'failed', None)
    assert not history._windows and history._active_samples == 0
    backend.rows[a] = [(4096, 10)]
    history.begin(a, 'retry', None)
    history.finish(a, 'retry')
    assert history._active_samples == 0


def test_linux_scan_limits_expensive_physical_tracking_with_stable_gpa_selection(monkeypatch):
    from pathlib import Path
    from threading import local
    from clawbox.experiments import tool_access
    from clawbox.experiments.page_access import _VirtualRange
    backend=tool_access.LinuxAccessBackend.__new__(tool_access.LinuxAccessBackend)
    backend.max_pages=32;backend._stats=local();backend.layouts={'template':{}}
    backend.storage=Path('/unused');backend.flags_fd=-1
    vm=VM();vm.template='template'
    ranges=[_VirtualRange(pid=1,hva=0x100000,gpa=0,length=10000*4096,
        path='/memory',file_offset=0,layer_index=0,layer_name='memory',layer_tier='base')]
    monkeypatch.setattr(tool_access,'discover_virtual_ranges',lambda **kw:(ranges,[1]))
    scanned=[]
    def scan_pages(selected):
        scanned.append(sum(item.length//4096 for item in selected))
        return np.array([(item.gpa, 10000+item.gpa//4096)
                         for item in selected],dtype=np.uint64)
    monkeypatch.setattr(tool_access,'scan_pages',scan_pages)
    inspected=[]
    def flags(fd,pfns):
        inspected.extend(pfns);return dict.fromkeys(pfns,0)
    monkeypatch.setattr(tool_access._PageIdleSegment,'_read_words',flags)
    first=backend.scan(vm,'/unused');second=backend.scan(vm,'/unused')
    assert np.array_equal(first,second)
    assert scanned == [32,32]
    assert len(first)==32 and len(inspected)==64 and backend.resident_pages==32
    assert backend.candidate_pages==10000 and backend.sampled_address_pages==32


def test_batched_pagemap_preserves_midpoints_across_holes_and_ranges(tmp_path, monkeypatch):
    from clawbox.experiments import tool_access as t
    from clawbox.experiments.page_access import _VirtualRange
    monkeypatch.setattr(t.os, 'sysconf', lambda _: 4096, raising=False)
    (tmp_path/'7').mkdir()
    data = np.arange(1, 90001, dtype=np.uint64) | np.uint64(t.PAGEMAP_PRESENT)
    data[::3] = 0
    data.tofile(tmp_path/'7'/'pagemap')
    ranges = [_VirtualRange(pid=7, hva=i*4096, gpa=(i+19)*4096, length=n*4096,
              path='/memory', file_offset=0, layer_index=0, layer_name='memory', layer_tier='base')
              for i,n in ((2,20000),(48000,41000))]
    selected,_ = t.sample_virtual_ranges(ranges, 256)
    if not hasattr(t.os, 'pread'):
        pytest.skip('requires POSIX pread')
    assert np.array_equal(t.scan_sampled_pages(ranges, 256, tmp_path), t.scan_pages(selected, tmp_path))


def test_hotset_prefetch_excludes_cold_and_superseded_pages(tmp_path):
    vm, backend = VM(), Backend()
    spec = SnapshotPageManagementSpec(candidate_source='tool_access', candidate_chunk_kib=4,
        prefetch_budget_mib=1, per_vm_prefetch_mib=1, max_inflight_mib=1)
    controller = SnapshotPagePrefetchController(spec, emit=lambda _: None, access_backend=backend)
    old, new = tmp_path / 'old', tmp_path / 'new'
    old.write_bytes(b'a' * 8192)
    new.write_bytes(b'b' * 8192)
    snapshot = tmp_path / 'head'
    (tmp_path / 'head.lineage.json').write_text(json.dumps(dict(schema_version=2, logical_bytes=8192,
        layers=[dict(name='000000.mem', external_path=str(old), ranges=[dict(gpa=4096, offset=0, length=8192)]),
                dict(name='000001.mem', external_path=str(new), ranges=[dict(gpa=4096, offset=0, length=4096)])])))
    selected = []
    controller._prepare_blocks = lambda _s, ranges, _m, _c, _v: selected.extend(ranges) or {}
    try:
        assert controller.prefetch_snapshot(snapshot, 'tool', Event(), vm=vm)['reason'] == 'working_set_unobserved'
        backend.rows[vm] = [(4096, 10), (8192, 11)]
        controller.tool_begin(vm, 'a', None)
        backend.idle.remove(10)
        controller.tool_end(vm, 'a')
        controller.prefetch_snapshot(snapshot, 'tool', Event(), vm=vm)
        assert [(r.path, r.gpa, r.length) for r in selected] == [(new, 4096, 4096)]
    finally:
        controller.close(wait=True)


@pytest.mark.parametrize('options', [dict(candidate_chunk_kib=128), dict(access_history_steps=0)])
def test_hotset_rejects_misleading_or_invalid_configuration(options):
    values = dict(candidate_source='tool_access', candidate_chunk_kib=4, prefetch_budget_mib=1)
    values.update(options)
    with pytest.raises(ValueError):
        SnapshotPageManagementSpec(**values)


@pytest.mark.parametrize('retained', [True, False])
def test_controller_prepares_same_ranges_and_releases_only_control(tmp_path, monkeypatch, retained):
    from clawbox.experiments import pinned_cache, memory
    from clawbox.experiments.snapshot_pool import WarmSnapshotPool
    from clawbox.experiments.page_prefetch import FileRange
    mapped = []
    class Mapping:
        def __init__(self, path, offset, length, node):
            self.offset, self.length, self.node = offset, length, node
            self.resident_before = 0
            self.closed = False
            mapped.append(self)
        def close(self, *, discard=True):
            self.closed, self.discard = True, discard
    monkeypatch.setattr(pinned_cache, 'FileMapping', Mapping)
    original = pinned_cache.PinnedPageCache
    monkeypatch.setattr(pinned_cache, 'PinnedPageCache',
        lambda *a, **kw: original(*a, **kw, mapping_factory=Mapping))
    monkeypatch.setattr(memory, 'read_numa_meminfo', lambda _: (8*1024*1024, 7*1024*1024))
    spec = SnapshotPageManagementSpec(candidate_source='tool_access', candidate_chunk_kib=4,
        backend='pinned_page_cache' if retained else 'page_cache', warm_cache_mib=1,
        shared_node_limit_mib=4, prefetch_budget_mib=1, per_vm_prefetch_mib=1,
        max_inflight_mib=1, prefetch_merge_kib=64)
    pool = WarmSnapshotPool(2*1024*1024)
    controller = SnapshotPagePrefetchController(spec, emit=lambda _: None,
        access_backend=Backend(), pool=pool, warm_node=2)
    path = tmp_path / 'ram'
    path.write_bytes(b'a'*8192)
    vm = VM()
    controller.working_set._profiles[vm] = {0: 1, 4096: 1}
    ranges = [FileRange(path, offset, 4096, 0, offset) for offset in (0, 4096)]
    try:
        result = controller._prepare_blocks(path, ranges, {}, Event(), vm)
        assert result['learned_selected_bytes'] == 8192
        assert result['prepared_io_range_count'] == 1
        assert result['preparation_io_metric'] == 'newly_resident_file_cache_bytes'
        assert len(mapped) == 1 and mapped[0].node == 2
        assert mapped[0].closed is not retained
        if not retained:
            assert mapped[0].discard is False
        cancel = Event()
        cancel.set()
        assert controller._prepare_blocks(path, ranges, {}, cancel, vm)['selected_bytes'] == 0
    finally:
        controller.close(wait=True)
    assert mapped[0].closed and pool.accounted_bytes == 0


def test_background_sampling_never_blocks_execution_and_discards_late_arm():
    from clawbox.experiments.tool_access import BackgroundAccessHistory
    history, backend, events = tracker()
    history.spec.access_max_windows = 1
    vm, other = VM(), VM()
    backend.rows[vm] = [(4096, 10)]
    entered, release = Event(), Event()
    scan = backend.scan
    def slow_scan(vm, cgroup):
        entered.set()
        assert release.wait(5)
        return scan(vm, cgroup)
    backend.scan = slow_scan
    background = BackgroundAccessHistory(history, events.append)
    try:
        background.begin(vm, 'a', None)
        assert entered.wait(2)
        background.begin(other, 'b', None)
        background.finish(vm, 'a')
        background.finish(other, 'b')
        assert not history.profile(vm)
        assert any(e.get('reason') == 'background_capacity' for e in events)
    finally:
        release.set();background.close()
    assert not history._windows and not history._references


def test_background_generation_change_discards_sample():
    from clawbox.experiments.tool_access import BackgroundAccessHistory
    history, backend, events = tracker()
    history.spec.access_max_windows = 1
    vm = VM();backend.rows[vm] = [(4096, 10)]
    armed = Event();arm = backend.arm
    def signal_arm(pfns):
        arm(pfns);armed.set()
    backend.arm = signal_arm
    background = BackgroundAccessHistory(history, events.append)
    background.begin(vm, 'a', None)
    assert armed.wait(2)
    vm._generation += 1
    background.finish(vm, 'a')
    background.close()
    assert not any(e.get('event') == 'snapshot_tool_access' for e in events)


def test_finish_scan_cannot_publish_into_a_new_generation():
    history, backend, events = tracker()
    vm = VM();backend.rows[vm] = [(4096, 10)]
    history.begin(vm, 'a', None)
    scan = backend.scan
    def change_generation(vm, cgroup):
        vm._generation += 1
        return scan(vm, cgroup)
    backend.scan = change_generation
    history.finish(vm, 'a')
    assert not history.profile(vm)
    assert events[-1]['reason'] == 'generation_changed_during_scan'
    assert not history._references


def test_long_tool_releases_observation_capacity_at_time_limit():
    from clawbox.experiments.tool_access import BackgroundAccessHistory
    history, backend, events = tracker()
    history.spec.access_max_windows = 1
    history.spec.access_window_seconds = .01
    vm, other = VM(), VM()
    backend.rows[vm] = [(4096, 10)];backend.rows[other] = [(8192, 20)]
    sampled = Event()
    def emit(event):
        events.append(event)
        if event.get('event') == 'snapshot_access_coverage':
            sampled.set()
    background = BackgroundAccessHistory(history, emit)
    try:
        background.begin(vm, 'long', None)
        assert sampled.wait(2)
        # The first command is still running; another VM can now be sampled.
        sampled.clear()
        background.begin(other, 'another', None)
        assert sampled.wait(2)
        assert background._coverage['sampled'] == 2
        assert background._coverage['time_bounded'] == 2
    finally:
        background.close()
