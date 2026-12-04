from types import SimpleNamespace
import os

import pytest

from clawbox.experiments.pinned_cache import PinnedPageCache
from clawbox.experiments.page_prefetch import FileRange
from clawbox.experiments.snapshot_pool import WarmSnapshotPool


@pytest.mark.skipif(os.name != 'posix' or not os.environ.get('CLAWBOX_PIN_TEST_ROOT'),
                    reason='explicit privileged Linux SSD/NUMA capability test')
def test_real_pinned_file_cache_retains_same_pages_and_cow_is_private():
    import ctypes as C
    import mmap
    from pathlib import Path
    import struct
    import tempfile
    from clawbox.experiments.pinned_cache import FileMapping
    from clawbox.experiments.peer_cache import _resident_pages
    root = Path(os.environ['CLAWBOX_PIN_TEST_ROOT'])
    node = int(os.environ.get('CLAWBOX_PIN_TEST_NODE', '2'))
    with tempfile.TemporaryDirectory(prefix='pin-test-', dir=root) as directory:
        path = Path(directory) / 'owned-ssd-pages'
        data = b'A' * (128 * 4096)
        path.write_bytes(data)
        with path.open('rb', buffering=0) as source:
            os.fsync(source.fileno())
            os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            assert _resident_pages(source.fileno(), len(data)) == 0
            # Ordinary buffered prefetch is reclaimable by the same advice.
            assert os.pread(source.fileno(), len(data), 0) == data
            assert _resident_pages(source.fileno(), len(data)) == 128
            os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            assert _resident_pages(source.fileno(), len(data)) == 0
            pinned = FileMapping(path, 0, len(data), node)
            try:
                os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                assert _resident_pages(source.fileno(), len(data)) == 128
                with mmap.mmap(source.fileno(), len(data), flags=mmap.MAP_PRIVATE,
                               prot=mmap.PROT_READ | mmap.PROT_WRITE) as guest:
                    assert guest[0] == ord('A')
                    ref = C.c_char.from_buffer(guest)
                    address = C.addressof(ref)
                    def pfn(address):
                        with open('/proc/self/pagemap', 'rb', buffering=0) as pagemap:
                            entry, = struct.unpack('<Q', os.pread(pagemap.fileno(), 8, address // 4096 * 8))
                        return entry & ((1 << 55) - 1)
                    assert pfn(address) == pfn(pinned.address) != 0
                    guest[0] = ord('B')
                    assert pfn(address) != pfn(pinned.address)
                    assert C.string_at(pinned.address, 1) == b'A'
                    del ref
            finally:
                pinned.close()
            os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            assert _resident_pages(source.fileno(), len(data)) == 0
        assert path.read_bytes() == data
        # Matched control retains ordinary cache pages only until Linux reclaims.
        with path.open('rb', buffering=0) as source:
            unpinned = FileMapping(path, 0, len(data), node)
            unpinned.close(discard=False)
            assert _resident_pages(source.fileno(), len(data)) == 128
            os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            assert _resident_pages(source.fileno(), len(data)) == 0


@pytest.mark.parametrize('eventually_placed', [True, False])
def test_busy_migration_is_bounded_and_requires_verified_location(monkeypatch, eventually_placed):
    from clawbox.experiments.pinned_cache import FileMapping
    from clawbox.experiments import pinned_cache
    monkeypatch.setattr(pinned_cache.time, 'sleep', lambda _: None)
    mapping = FileMapping.__new__(FileMapping)
    mapping.pages = [123]
    attempts = []
    def move(pid, count, pages, nodes, status, flags):
        if nodes is not None:
            attempts.append(1)
            status[0] = -16
        else:
            status[0] = 2 if eventually_placed and len(attempts) == 2 else 0
        return 0
    mapping.numa = SimpleNamespace(numa_move_pages=move)
    if eventually_placed:
        mapping._place_pages([2], [0], 2)
        assert len(attempts) == 2
    else:
        with pytest.raises(RuntimeError, match='locations='):
            mapping._place_pages([2], [0], 2)
        assert len(attempts) == 3


class Mapping:
    def __init__(self, path, offset, length, node):
        self.offset, self.length, self.node = offset, length, node
        self.resident_before = 0
        self.closed = False
    def close(self):
        self.closed = True


def test_overlapping_aliases_use_one_physical_charge_and_no_copy(tmp_path):
    path = tmp_path / 'ram'
    path.write_bytes(b'x' * 16384)
    alias = tmp_path / 'alias'
    os.link(path, alias)
    pool = WarmSnapshotPool(65536)
    cache = PinnedPageCache(16384, 2, pool, mapping_factory=Mapping)
    try:
        cache.hold(FileRange(path, 0, 8192, 0))
        cache.hold(FileRange(alias, 4096, 8192, 0))
        assert cache.used == 12288
        assert cache.hold(FileRange(path, 4096, 4096, 0))['hit']
        assert cache.metrics()['cache_copied_bytes'] == 0
        assert sorted(p.name for p in tmp_path.iterdir()) == ['alias', 'ram']
    finally:
        cache.close()
    assert pool.accounted_bytes == 0


def test_eviction_releases_locks_and_preserves_source(tmp_path):
    path = tmp_path / 'ram'
    original = b'a' * 8192
    path.write_bytes(original)
    pool = WarmSnapshotPool(16384)
    cache = PinnedPageCache(4096, 2, pool, mapping_factory=Mapping)
    cache.hold(FileRange(path, 0, 4096, 0))
    first = next(iter(cache._entries.values()))[1]
    cache.hold(FileRange(path, 4096, 4096, 0))
    assert first.closed and cache.used == 4096
    assert cache.metrics()['cache_evicted_bytes'] == 4096
    cache.close()
    assert path.read_bytes() == original


def test_physical_accounting_counts_page_cache_once_and_keeps_unlocked_residue(monkeypatch):
    from clawbox.experiments import memory
    used = [1000]
    monkeypatch.setattr(memory, 'read_numa_meminfo', lambda _: (10000, 10000-used[0]))
    pool = WarmSnapshotPool(9000, external_shared_live_bytes=300, external_warm_bytes=200)
    owner = SimpleNamespace(used=0)
    pool.reserve_cache('pinned', 4000)
    pool.enable_physical_shared_cache(owner, 2, 6000)
    assert pool.accounted_bytes == 4000 and pool.physical_cache_fits()
    owner.used = 2000
    used[0] = 3000
    assert pool.accounted_bytes == 4000 and pool.physical_cache_fits()
    owner.used = 0  # munlock alone does NOT release DRAM
    assert pool.accounted_bytes == 4000 and not pool.physical_cache_fits()
    used[0] = 1000  # only observed reclaim releases the physical charge
    assert pool.accounted_bytes == 4000 and pool.physical_cache_fits()
