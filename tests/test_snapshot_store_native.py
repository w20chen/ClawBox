"""Linux native correctness tests; explicit paths prevent touching shared data."""
from pathlib import Path
import ctypes as C
import mmap
import os
import struct
import tempfile

import pytest

pytestmark = pytest.mark.skipif(
    os.name != 'posix' or not os.environ.get('CLAWBOX_STORE_LIB'),
    reason='requires the compiled Linux snapshot library and explicit test roots')


@pytest.fixture
def library():
    return load_library(os.environ['CLAWBOX_STORE_LIB'])


def load_library(path):
    lib = C.CDLL(str(path), use_errno=True)
    lib.cb_store_error.restype = C.c_char_p
    lib.cb_store_pack.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
    lib.cb_store_open.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
    lib.cb_store_open.restype = C.c_void_p
    lib.cb_store_fd.argtypes = [C.c_void_p]
    lib.cb_store_fill.argtypes = [C.c_void_p, C.c_uint64, C.c_uint64]
    lib.cb_store_discard.argtypes = [C.c_void_p, C.c_uint64, C.c_uint64]
    lib.cb_store_close.argtypes = [C.c_void_p]
    lib.cb_store_repack.argtypes = [C.c_char_p, C.c_char_p, C.c_int]
    lib.cb_store_mapping_fd.argtypes = [C.c_void_p]
    lib.cb_store_mapping_offset.argtypes = [C.c_void_p]
    lib.cb_store_mapping_offset.restype = C.c_uint64
    lib.cb_store_direct_mapping.argtypes = [C.c_void_p]
    lib.cb_pager_create.restype = C.c_void_p
    lib.cb_pager_map.argtypes = [C.c_void_p, C.c_void_p, C.c_void_p, C.c_uint64, C.c_uint64]
    lib.cb_pager_start.argtypes = [C.c_void_p]
    lib.cb_pager_close.argtypes = [C.c_void_p]
    return lib


@pytest.mark.parametrize('misplaced', [False, True])
def test_numa_placement_queries_before_migrating_and_repairs_wrong_node(tmp_path, paths, misplaced):
    import re
    import subprocess
    from clawbox.cube.managed_snapshot import bind_memory
    allowed = re.search(r'^Mems_allowed_list:\s*(.+)$', Path('/proc/self/status').read_text(), re.M)[1]
    nodes = []
    for part in allowed.split(','):
        ends = list(map(int, part.split('-')))
        nodes.extend(range(ends[0], ends[-1]+1))
    if misplaced and len(nodes) < 2:
        pytest.skip('repair check needs two allowed NUMA nodes')
    target_node = nodes[0]
    source_node = nodes[1] if misplaced else target_node
    wrapper = tmp_path/'moves.c'
    wrapper.write_text('''
#include <stddef.h>
long __real_numa_move_pages(int, unsigned long, void **, const int *, int *, int);
static int queries, moves;
long __wrap_numa_move_pages(int pid, unsigned long n, void **p, const int *nodes, int *s, int flags) {
    if(nodes) moves++; else queries++;
    return __real_numa_move_pages(pid,n,p,nodes,s,flags);
}
int test_queries(void) { return queries; }
int test_moves(void) { return moves; }
''')
    compiled = tmp_path/'placement.so'
    subprocess.run(['gcc', '-O2', '-fPIC', '-shared',
        str(Path(__file__).resolve().parents[1]/'native/snapshot_store.c'), str(wrapper),
        '-pthread', '-Wl,--wrap=numa_move_pages', '-Wl,-l:libzstd.so.1', '-Wl,-l:libnuma.so.1',
        '-o', str(compiled)], check=True, capture_output=True)
    lib = load_library(compiled)
    ssd, ram = paths
    target = pack(lib, ssd, b'A'*65536)
    obj = lib.cb_store_open(os.fsencode(target), os.fsencode(ram/'cache'), target_node)
    assert obj, lib.cb_store_error()
    try:
        with bind_memory(source_node):
            assert lib.cb_store_fill(obj, 0, 65536) == 0, lib.cb_store_error()
        assert lib.test_queries() >= 1
        assert (lib.test_moves() > 0) is misplaced
        # Independently inspect all resident pages, not just mocked return codes.
        with mmap.mmap(lib.cb_store_fd(obj), 65536, flags=mmap.MAP_SHARED) as view:
            assert view[::4096] == b'A'*16
            ref = C.c_char.from_buffer(view)
            addresses = (C.c_void_p*16)(*(C.addressof(ref)+i*4096 for i in range(16)))
            status = (C.c_int*16)()
            numa = C.CDLL('libnuma.so.1', use_errno=True)
            numa.numa_move_pages.argtypes = [C.c_int,C.c_ulong,C.POINTER(C.c_void_p),
                C.POINTER(C.c_int),C.POINTER(C.c_int),C.c_int]
            try:
                assert numa.numa_move_pages(0,16,addresses,None,status,0) == 0
                assert set(status) == {target_node}
            finally:
                del ref
    finally:
        lib.cb_store_close(obj)


@pytest.fixture
def paths():
    with tempfile.TemporaryDirectory(prefix='store-', dir=os.environ['CLAWBOX_STORE_TEST_SSD']) as ssd:
        with tempfile.TemporaryDirectory(prefix='store-', dir='/dev/shm') as ram:
            yield Path(ssd), Path(ram)


def pack(lib, root, data, compressed=True, name='snapshot'):
    source, target = root / (name+'.raw'), root / (name+'.pack')
    source.write_bytes(data)
    with source.open('rb') as stream:
        os.fsync(stream.fileno())
        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    assert lib.cb_store_pack(os.fsencode(source), os.fsencode(target), compressed) == 0, lib.cb_store_error()
    return target


@pytest.mark.parametrize('compressed', [True, False])
def test_demand_decodes_only_faulted_block_and_private_writes_are_isolated(library, paths, compressed):
    lib, (ssd, ram) = library, paths
    data = b'A'*65536 + bytes(65536) + os.urandom(65536) + b'last'*1024
    target = pack(lib, ssd, data, compressed)
    cache = ram / 'cache'
    obj = lib.cb_store_open(os.fsencode(target), os.fsencode(cache), -1)
    assert obj, lib.cb_store_error()
    pager = lib.cb_pager_create()
    assert pager, lib.cb_store_error()
    try:
        with mmap.mmap(lib.cb_store_fd(obj), len(data), flags=mmap.MAP_PRIVATE,
                       prot=mmap.PROT_READ | mmap.PROT_WRITE) as first:
            ref = C.c_char.from_buffer(first)
            assert lib.cb_pager_map(pager, obj, C.addressof(ref), 0, len(data)) == 0, lib.cb_store_error()
            assert lib.cb_pager_start(pager) == 0
            assert first[131072:131073] == data[131072:131073]
            assert (ram/'cache.ready').read_bytes()[4096:] == b'\0\0\1\0'
            assert cache.stat().st_blocks*512 == 65536
            assert first[65536] == 0
            assert first[-4096:] == data[-4096:]
            assert first[:65536] == data[:65536]
            with mmap.mmap(lib.cb_store_fd(obj), len(data), flags=mmap.MAP_PRIVATE,
                           prot=mmap.PROT_READ | mmap.PROT_WRITE) as second:
                other = C.c_char.from_buffer(second)
                def pfn(address):
                    with open('/proc/self/pagemap', 'rb', buffering=0) as f:
                        value, = struct.unpack('<Q', os.pread(f.fileno(), 8, address//4096*8))
                    return value & ((1<<55)-1)
                assert second[0] == ord('A')
                assert pfn(C.addressof(ref)) == pfn(C.addressof(other)) != 0
                first[0] = ord('B')
                assert second[0] == ord('A') and cache.read_bytes()[0] == ord('A')
                assert pfn(C.addressof(ref)) != pfn(C.addressof(other))
                del other
            del ref
    finally:
        lib.cb_pager_close(pager)
        lib.cb_store_close(obj)
    # A fresh open reuses the same immutable decoded version.
    obj = lib.cb_store_open(os.fsencode(target), os.fsencode(cache), -1)
    assert obj, lib.cb_store_error()
    lib.cb_store_close(obj)


def test_corrupt_payload_fails_before_publishing_decoded_pages(library, paths):
    lib, (ssd, ram) = library, paths
    target = pack(lib, ssd, os.urandom(65536), False)
    with target.open('r+b') as f:
        f.seek(8192);f.write(b'broken payload');f.flush();os.fsync(f.fileno())
    obj = lib.cb_store_open(os.fsencode(target), os.fsencode(ram/'cache'), -1)
    assert obj, lib.cb_store_error()
    try:
        assert lib.cb_store_fill(obj, 0, 4096) == -1
        assert b'checksum' in lib.cb_store_error()
        assert (ram/'cache').stat().st_blocks == 0
    finally:
        lib.cb_store_close(obj)


def test_cache_binding_rejects_another_generation(library, paths):
    lib, (ssd, ram) = library, paths
    first = pack(lib, ssd, b'A'*65536)
    second = pack(lib, ssd, b'B'*65536, name='next')
    obj = lib.cb_store_open(os.fsencode(first), os.fsencode(ram/'cache'), -1)
    assert obj
    assert lib.cb_store_fill(obj, 0, 4096) == 0
    lib.cb_store_close(obj)
    obj = lib.cb_store_open(os.fsencode(second), os.fsencode(ram/'cache'), -1)
    assert not obj and b'another snapshot version' in lib.cb_store_error()


def test_pack_and_demand_read_bypass_ssd_page_cache(library, paths):
    from clawbox.experiments.peer_cache import _resident_pages
    lib, (ssd, ram) = library, paths
    target = pack(lib, ssd, b'A'*65536 + os.urandom(65536))
    obj = lib.cb_store_open(os.fsencode(target), os.fsencode(ram/'cache'), -1)
    assert obj
    try:
        assert lib.cb_store_fill(obj, 0, 131072) == 0
        with target.open('rb') as f:
            assert _resident_pages(f.fileno(), target.stat().st_size) == 0
    finally:
        lib.cb_store_close(obj)


def test_raw_tmpfs_mapping_and_streaming_repack(library, paths):
    lib, (ssd, ram) = library, paths
    data = b'A'*65536 + bytes(65536) + os.urandom(65536)
    raw = pack(lib, ram, data, False)
    obj = lib.cb_store_open(os.fsencode(raw), os.fsencode(ram/'unused'), -1)
    assert obj and lib.cb_store_direct_mapping(obj)
    try:
        with mmap.mmap(lib.cb_store_mapping_fd(obj), len(data), flags=mmap.MAP_PRIVATE,
                       offset=lib.cb_store_mapping_offset(obj)) as view:
            assert view[:] == data
            view[0] = ord('Z')
        assert not (ram/'unused').exists()
    finally:
        lib.cb_store_close(obj)

    cold = ssd/'repacked'
    assert lib.cb_store_repack(os.fsencode(raw), os.fsencode(cold), 1) == 0, lib.cb_store_error()
    obj = lib.cb_store_open(os.fsencode(cold), os.fsencode(ram/'decoded'), -1)
    assert obj
    try:
        assert lib.cb_store_fill(obj, 0, len(data)) == 0, lib.cb_store_error()
        assert (ram/'decoded').read_bytes() == data
    finally:
        lib.cb_store_close(obj)


def test_raw_zero_holes_fault_into_the_same_shared_representation(library, paths):
    lib, (ssd, ram) = library, paths
    target = pack(lib, ram, b'A'*65536+bytes(65536), False)
    obj = lib.cb_store_open(os.fsencode(target), os.fsencode(ram/'unused'), -1)
    pager = lib.cb_pager_create()
    assert obj and pager
    before = target.stat().st_blocks*512
    try:
        with mmap.mmap(lib.cb_store_mapping_fd(obj), 131072, flags=mmap.MAP_PRIVATE,
                       offset=lib.cb_store_mapping_offset(obj)) as view:
            ref = C.c_char.from_buffer(view)
            assert lib.cb_pager_map(pager, obj, C.addressof(ref), 0, len(view)) == 0
            assert lib.cb_pager_start(pager) == 0
            assert view[65536] == 0
            assert target.stat().st_blocks*512 == before+65536
            assert (ram/'unused.ready').read_bytes()[4096:] == b'\1\1'
            assert not (ram/'unused').exists()
            del ref
    finally:
        lib.cb_pager_close(pager)
        lib.cb_store_close(obj)


def test_reclaim_live_shared_blocks_preserves_private_cow_and_refaults(library, paths):
    """Actual shmem mappings: reclamation must never erase a VM's writes."""
    from concurrent.futures import ThreadPoolExecutor
    lib, (ssd, ram) = library, paths
    data = b'A'*65536 + b'B'*65536
    target = pack(lib, ssd, data)
    obj = lib.cb_store_open(os.fsencode(target), os.fsencode(ram/'cache'), -1)
    pager = lib.cb_pager_create()
    assert obj and pager
    try:
        with mmap.mmap(lib.cb_store_fd(obj), len(data), flags=mmap.MAP_PRIVATE) as first, \
             mmap.mmap(lib.cb_store_fd(obj), len(data), flags=mmap.MAP_PRIVATE) as second:
            refs = [C.c_char.from_buffer(first), C.c_char.from_buffer(second)]
            for ref in refs:
                assert lib.cb_pager_map(pager, obj, C.addressof(ref), 0, len(data)) == 0
            assert lib.cb_pager_start(pager) == 0
            assert first[:] == second[:] == data
            first[0:4096] = b'Z'*4096
            assert lib.cb_store_discard(obj, 0, len(data)) == 0, lib.cb_store_error()
            assert (ram/'cache').stat().st_blocks == 0
            assert first[:4096] == b'Z'*4096
            assert second[:] == data and first[4096:] == data[4096:]
            def reclaim():
                for _ in range(100):
                    assert lib.cb_store_discard(obj, 0, len(data)) == 0, lib.cb_store_error()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(reclaim)
                for _ in range(100):
                    assert first[:4096] == b'Z'*4096
                    assert second[:] == data
                future.result(timeout=30)
            del ref, refs
    finally:
        lib.cb_pager_close(pager)
        lib.cb_store_close(obj)
