from pathlib import Path
import json
import os
from threading import Event

import pytest

from clawbox.experiments.snapshot_cache import WarmBlockCache, manifest_path, cleanup_owned_cache
from clawbox.experiments.snapshot_pool import WarmSnapshotPool, WarmCapacityError
from clawbox.experiments.page_prefetch import FileRange, resolve_lineage_ranges, SnapshotPagePrefetchController
from clawbox.experiments.spec import SnapshotPageManagementSpec

PAGE = 4096


class FootprintVM:
    role = 'tool'
    template = 'template'
    _generation = 1


def test_cleanup_owned_cache_preserves_other_runs_and_repeats(tmp_path):
    proc = tmp_path / 'proc'
    proc.mkdir()
    target = tmp_path / '.clawbox-blocks-run-arm'
    target.mkdir()
    (target / ('a' * 64)).write_bytes(b'cache')
    other = tmp_path / '.clawbox-blocks-other-arm'
    other.mkdir()
    (other / ('b' * 64)).write_bytes(b'preserve')
    result = cleanup_owned_cache(tmp_path, 'run', 'arm', proc_root=proc)
    assert result['removed_bytes'] == 5 and result['removed_blocks'] == 1
    assert (other / ('b' * 64)).read_bytes() == b'preserve'
    assert cleanup_owned_cache(tmp_path, 'run', 'arm', proc_root=proc)['removed_blocks'] == 0


@pytest.mark.parametrize('hazard', ['mapped', 'foreign', 'symlink', 'dangling'])
def test_cleanup_owned_cache_refuses_unsafe_deletion(tmp_path, hazard):
    if hazard in ('symlink', 'dangling') and os.name != 'posix':
        pytest.skip('Linux symlink semantics')
    proc = tmp_path / 'proc'
    (proc / '123').mkdir(parents=True)
    target = tmp_path / '.clawbox-blocks-run-arm'
    if hazard == 'dangling':
        target.symlink_to(tmp_path / 'absent', target_is_directory=True)
    else:
        target.mkdir()
        block = target / ('a' * 64)
        block.write_bytes(b'cache')
        if hazard == 'mapped':
            (proc / '123' / 'maps').write_text(f'0-1000 r--p 0 0:1 1 {target}/{block.name}\n')
        elif hazard == 'foreign':
            (target / 'unexpected').write_bytes(b'preserve')
        else:
            (target / ('b' * 64)).symlink_to(block)
    with pytest.raises(RuntimeError, match='mapped|unexpected|unsafe'):
        cleanup_owned_cache(tmp_path, 'run', 'arm', proc_root=proc)
    assert target.exists() or target.is_symlink()


def test_cleanup_owned_cache_rejects_path_escape(tmp_path):
    with pytest.raises(ValueError, match='identity'):
        cleanup_owned_cache(tmp_path, '../run', 'arm')


def read(item):
    with item.path.open('rb') as file:
        file.seek(item.offset)
        return file.read(item.length)


@pytest.fixture
def cache(tmp_path):
    if os.name != 'posix':
        pytest.skip('immutable cache files require POSIX unlink semantics')
    pool = WarmSnapshotPool(3 * PAGE, external_warm_bytes=PAGE)
    value = WarmBlockCache(tmp_path / 'warm', 2 * PAGE, pool)
    yield value
    for owner in list(value._owners):
        value.release(Path(owner))
    value.close()
    assert pool.usage_snapshot()['cache_reserved_bytes'] == 0


def test_cache_reservation_preserves_external_occupancy(tmp_path):
    pool = WarmSnapshotPool(3 * PAGE, external_warm_bytes=PAGE)
    with pytest.raises(WarmCapacityError):
        WarmBlockCache(tmp_path / 'too-large', 3 * PAGE, pool)
    assert not (tmp_path / 'too-large').exists()
    assert pool.usage_snapshot()['accounted_bytes'] == PAGE


def test_pinned_entries_cannot_be_evicted_and_unpin_needs_no_writeback(tmp_path, cache):
    source = tmp_path / 'source'
    data = b'A' * PAGE + b'B' * PAGE + b'\0' * PAGE
    source.write_bytes(data)
    owner = tmp_path / 'snapshot'
    first, hit = cache.add(owner, FileRange(source, 0, PAGE, 0, PAGE), read)
    second, _ = cache.add(owner, FileRange(source, PAGE, PAGE, 0, 2 * PAGE), read)
    cache.publish(owner, [first, second])
    assert not hit
    assert cache.add(owner, FileRange(source, 2 * PAGE, PAGE, 0, 3 * PAGE), read)[0] is None
    with pytest.raises(RuntimeError, match='still pinned'):
        cache.close()
    cache.release(owner)
    third, _ = cache.add(owner, FileRange(source, 2 * PAGE, PAGE, 0, 3 * PAGE), read)
    assert Path(third['cache_path']).read_bytes() == b'\0' * PAGE
    assert not Path(first['cache_path']).exists()
    assert not manifest_path(owner).exists()
    assert source.read_bytes() == data
    assert cache.metrics()['cache_evicted_bytes'] == PAGE


def test_shared_blocks_charge_once_and_keep_each_owner_pinned(tmp_path, cache):
    source = tmp_path / 'source'
    source.write_bytes(b'A' * PAGE)
    item = FileRange(source, 0, PAGE, 0, PAGE)
    a, _ = cache.add(tmp_path / 'a', item, read)
    b, hit = cache.add(tmp_path / 'b', item, lambda _: pytest.fail('duplicate read'))
    assert hit and a['cache_path'] == b['cache_path']
    cache.release(tmp_path / 'a')
    assert cache.metrics()['cache_pinned_bytes'] == PAGE
    cache.release(tmp_path / 'b')
    assert cache.metrics()['cache_pinned_bytes'] == 0


def test_current_zero_owner_replaces_previous_nonzero_page(tmp_path, cache):
    base, head, snapshot = (tmp_path / name for name in ('base', 'head', 'snapshot'))
    base.write_bytes(b'A' * (2 * PAGE))
    head.write_bytes(b'\0' * (2 * PAGE))
    Path(str(snapshot) + '.lineage.json').write_text(json.dumps(dict(
        schema_version=2, logical_bytes=2*PAGE, layers=[
            dict(name='base', external_path=str(base), ranges=[dict(gpa=4*PAGE, offset=0, length=2*PAGE)]),
            dict(name='head', external_path=str(head), ranges=[dict(gpa=5*PAGE, offset=PAGE, length=PAGE)]),
        ])))
    ranges, _ = resolve_lineage_ranges(snapshot, chunk_bytes=PAGE)
    assert {(r.gpa, r.path) for r in ranges} == {(4*PAGE, base), (5*PAGE, head)}
    selected = [cache.add(snapshot, item, read)[0] for item in ranges]
    zero = next(entry for entry in selected if entry['gpa'] == 5*PAGE)
    assert Path(zero['cache_path']).read_bytes() == b'\0' * PAGE
    cache.publish(snapshot, selected)
    assert json.loads(manifest_path(snapshot).read_text())['entries'] == selected


def test_working_set_selects_current_owner_by_gpa(tmp_path):
    base = tmp_path / 'base'
    base.write_bytes(b'A' * 2 * PAGE)
    snapshot = tmp_path / 'snapshot'
    Path(str(snapshot) + '.lineage.json').write_text(json.dumps(dict(
        schema_version=2, logical_bytes=2*PAGE, layers=[dict(name='base', external_path=str(base),
        ranges=[dict(gpa=1024**3, offset=0, length=2*PAGE)])])))
    spec = SnapshotPageManagementSpec(candidate_source='restore_resident', prefetch_budget_mib=1,
        max_inflight_mib=1, per_vm_prefetch_mib=1, candidate_chunk_kib=4, max_ranges_per_vm=1)
    vm = FootprintVM()
    controller = SnapshotPagePrefetchController(spec, emit=lambda _: None)
    try:
        controller.working_set._profiles[vm] = {1024**3+PAGE: 1}
        result = controller.prefetch_snapshot(snapshot, 'tool', Event(), vm=vm)
        assert result['learned_selected_bytes'] == PAGE
        assert result['read_bytes'] == PAGE
        assert not result['working_set_bootstrap']
        assert result['working_set_scope'] == 'vm_lifecycle'
    finally:
        controller.close(wait=True)


def test_footprint_isolation_generation_reuse_and_session_collection(tmp_path):
    import gc
    import weakref
    from clawbox.experiments.snapshot_working_set import RestoreWorkingSet

    spec = SnapshotPageManagementSpec(prefetch_budget_mib=128, candidate_chunk_kib=4)
    working_set = RestoreWorkingSet(spec, lambda _: None)
    vm, unrelated = FootprintVM(), FootprintVM()
    item = FileRange(tmp_path / 'backing', 0, PAGE, 0, 1024**3)
    try:
        working_set._profiles[vm] = {item.gpa: 7}
        assert working_set.score(vm, item) == 7
        assert working_set.score(unrelated, item) == 0
        assert working_set.score(None, item) == 0
        # Checkpoint cancellation must retain the previous generation's hint.
        working_set.cancel(vm)
        vm._generation += 1
        assert working_set.score(vm, item) == 7
        reference = weakref.ref(vm)
        del vm
        gc.collect()
        assert reference() is None
        assert not working_set._profiles
    finally:
        working_set.close()


def test_page_selection_merges_reads_without_extra_pages(tmp_path, monkeypatch):
    from clawbox.experiments import page_prefetch
    base, snapshot = tmp_path/'base', tmp_path/'snapshot'
    base.write_bytes(b'A' * (32 * PAGE))
    Path(str(snapshot)+'.lineage.json').write_text(json.dumps(dict(
        schema_version=2, logical_bytes=32*PAGE, layers=[dict(name='base', external_path=str(base),
        ranges=[dict(gpa=1024**3, offset=0, length=32*PAGE)])])))
    spec = SnapshotPageManagementSpec(candidate_source='restore_resident', prefetch_budget_mib=1,
        max_inflight_mib=1, per_vm_prefetch_mib=1, candidate_chunk_kib=4,
        prefetch_merge_kib=64, max_ranges_per_vm=5)
    vm = FootprintVM()
    reads = []
    original = page_prefetch._pread
    def record(fd, amount, offset):
        reads.append((offset, amount))
        return original(fd, amount, offset)
    monkeypatch.setattr(page_prefetch, '_pread', record)
    controller = SnapshotPagePrefetchController(spec, emit=lambda _: None)
    try:
        cold = controller.prefetch_snapshot(snapshot, 'tool', Event(), vm=vm)
        assert cold['reason'] == 'working_set_unobserved'
        assert cold['read_bytes'] == 0 and not reads
        controller.working_set._profiles[vm] = {1024**3+i*PAGE: 1 for i in (0,1,2,3,7)}
        result = controller.prefetch_snapshot(snapshot, 'tool', Event(), vm=vm)
        assert sorted(reads) == [(0, 4*PAGE), (7*PAGE, PAGE)]
        assert result['selected_range_count'] == 5
        assert result['physical_candidate_count'] == 5
        assert result['profile_filtered_candidates']
        assert result['prepared_io_range_count'] == 2
        assert result['learned_selected_bytes'] == result['read_bytes'] == 5*PAGE
    finally:
        controller.close(wait=True)


def test_prefetch_merge_respects_owner_discontinuity_and_size(tmp_path):
    from clawbox.experiments.page_prefetch import merge_prefetch_ranges
    source = tmp_path/'base'
    # Contiguous offset but discontinuous GPA, another layer, and a gap.
    selected = [FileRange(source, i*PAGE, PAGE, layer, gpa*PAGE)
                for i,layer,gpa in [(0,0,0),(1,0,1),(2,0,2),(3,0,4),
                                    (4,1,5),(6,1,7)]]
    groups = merge_prefetch_ranges(selected, max_bytes=2*PAGE)
    assert [item.length for item,_ in groups] == [2*PAGE,PAGE,PAGE,PAGE,PAGE]
    assert sum(item.length for item,_ in groups) == len(selected)*PAGE
    assert [member for _,members in groups for member in members] == selected


@pytest.mark.parametrize('overrides', [dict(candidate_source='shared_lineage'),
    dict(prefetch_merge_kib=6), dict(candidate_chunk_kib=128),
    dict(prefetch_merge_kib=2048, max_inflight_mib=1)])
def test_prefetch_merge_rejects_inapplicable_or_unsafe_configuration(overrides):
    values = dict(candidate_source='restore_resident', candidate_chunk_kib=4,
                  prefetch_merge_kib=64, prefetch_budget_mib=128)
    values.update(overrides)
    with pytest.raises(ValueError, match='prefetch_merge_kib'):
        SnapshotPageManagementSpec(**values)


def test_warm_backend_requires_explicit_binary():
    with pytest.raises(ValueError, match='warm_cache_vmm_binary'):
        SnapshotPageManagementSpec(backend='warm_blocks', prefetch_budget_mib=128)


def test_fragmented_owner_sweep_matches_pagewise_reference(tmp_path):
    import random
    randomizer = random.Random(21)
    snapshot = tmp_path / 'snapshot'
    expected = {}
    layers = []
    for index in range(8):
        path = tmp_path / f'layer-{index}'
        path.write_bytes(bytes(128 * PAGE))
        ranges = []
        # Disjoint ranges within a layer, overlapping across generations.
        for page in range(128):
            if index == 0 or randomizer.random() < .3:
                ranges.append(dict(gpa=(256+page)*PAGE, offset=page*PAGE, length=PAGE))
                expected[(256+page)*PAGE] = (path, page*PAGE)
        layers.append(dict(name=path.name,external_path=str(path),ranges=ranges))
    Path(str(snapshot)+'.lineage.json').write_text(json.dumps(dict(
        schema_version=2,logical_bytes=128*PAGE,layers=layers)))
    ranges, metrics = resolve_lineage_ranges(snapshot,chunk_bytes=32*PAGE)
    actual = {item.gpa+offset:(item.path,item.offset+offset)
              for item in ranges for offset in range(0,item.length,PAGE)}
    assert actual == expected
    assert metrics['authoritative_bytes'] == len(expected)*PAGE
    wanted = {gpa for gpa in expected if gpa//PAGE % 5 == 0}
    filtered, evidence = resolve_lineage_ranges(snapshot, chunk_bytes=PAGE, candidate_gpas=wanted)
    assert {item.gpa:(item.path,item.offset) for item in filtered} == {
        gpa:owner for gpa,owner in expected.items() if gpa in wanted}
    assert evidence['physical_candidate_count'] == len(wanted)
    assert evidence['authoritative_bytes'] == len(expected)*PAGE
    empty, _ = resolve_lineage_ranges(snapshot, chunk_bytes=PAGE, candidate_gpas=[])
    assert empty == ()
    cancelled = Event(); cancelled.set()
    assert resolve_lineage_ranges(snapshot,chunk_bytes=PAGE,cancel=cancelled)[0] == ()


@pytest.mark.skipif(os.name != 'posix', reason='Linux pagemap')
def test_vectorized_footprint_counts_gpa_and_cache_presence(tmp_path):
    from array import array
    from clawbox.experiments.snapshot_working_set import resident_blocks
    from clawbox.experiments.page_access import _VirtualRange
    (tmp_path/'123').mkdir()
    present = 1 << 63
    (tmp_path/'123'/'pagemap').write_bytes(array('Q',[
        0, present | (1<<61), present, 0, present, 0, 0, present | (1<<61)]).tobytes())
    ranges=[_VirtualRange(123,0,1024**3,8*PAGE,'cache',0,-1,'block','warm')]
    counts, scanned, cache = resident_blocks(ranges,chunk_bytes=4*PAGE,proc_root=tmp_path)
    assert counts == {1024**3:2,1024**3+4*PAGE:2}
    assert scanned == 64
    assert cache == dict(cache_range_present_pages=4,cache_file_present_pages=2)
