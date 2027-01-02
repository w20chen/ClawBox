"""Native private restore correctness; isolated Linux files only."""
from pathlib import Path
import ctypes as C
import mmap
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import pytest
pytestmark = pytest.mark.skipif(os.name != 'posix' or not os.environ.get('CLAWBOX_STORE_LIB'),
                              reason='requires Linux native snapshot library')

@pytest.fixture
def library():
    lib=C.CDLL(os.environ['CLAWBOX_STORE_LIB'],use_errno=True)
    lib.cb_store_error.restype=C.c_char_p
    for name in ('cb_store_pack','cb_store_repack'):
        getattr(lib,name).argtypes=[C.c_char_p,C.c_char_p,C.c_int]
    lib.cb_store_copy.argtypes=[C.c_char_p,C.c_char_p]
    lib.cb_store_open.argtypes=[C.c_char_p];lib.cb_store_open.restype=C.c_void_p
    lib.cb_store_open_raw.argtypes=[C.c_char_p];lib.cb_store_open_raw.restype=C.c_void_p
    lib.cb_store_read.argtypes=[C.c_void_p,C.c_uint64,C.c_uint64,C.c_void_p]
    lib.cb_store_close.argtypes=[C.c_void_p]
    lib.cb_pager_create.restype=C.c_void_p
    lib.cb_pager_map.argtypes=[C.c_void_p,C.c_void_p,C.c_void_p,C.c_uint64,C.c_uint64]
    lib.cb_pager_prefetch.argtypes=[C.c_void_p,C.c_void_p,C.c_uint64]
    lib.cb_pager_start.argtypes=[C.c_void_p]
    lib.cb_pager_discard.argtypes=[C.c_void_p,C.c_void_p,C.c_uint64]
    lib.cb_pager_close.argtypes=[C.c_void_p]
    return lib

@pytest.fixture
def root():
    with tempfile.TemporaryDirectory(dir=os.environ['CLAWBOX_STORE_TEST_SSD']) as path:
        yield Path(path)

@pytest.fixture
def tmpfs_root():
    root = Path(os.environ.get('CLAWBOX_STORE_TEST_TMPFS', '/dev/shm'))
    if not root.is_dir():
        pytest.skip('requires a tmpfs test directory')
    with tempfile.TemporaryDirectory(dir=root) as path:
        yield Path(path)

def pack(lib,root,data,compressed=True,name='snapshot'):
    source,target=root/(name+'.raw'),root/(name+'.pack');source.write_bytes(data)
    assert lib.cb_store_pack(os.fsencode(source),os.fsencode(target),compressed)==0,lib.cb_store_error()
    return target

def read(lib,obj,offset,length):
    output=C.create_string_buffer(length)
    assert lib.cb_store_read(obj,offset,length,output)==0,lib.cb_store_error()
    return output.raw


def test_packed_sparse_runs_keep_independent_frames_and_atomic_limits(library, root):
    from clawbox.cube.managed_snapshot import file_resident_bytes
    lib = library
    block = 65536
    source = root/'sparse.raw'
    target = root/'sparse.pack'
    with source.open('wb') as f:
        f.write(os.urandom(5*block))
        f.seek(11*block+4096)
        f.write(b'A'*4096)
        f.seek(11*block+7*4096)
        f.write(b'B'*4096)
        f.seek(12*block)
        f.write((b'abc'*16384 + os.urandom(16384))*9)
        f.write(os.urandom(4096))
    args = os.fsencode(source), os.fsencode(target), 1
    lib.cb_store_pack_limit.argtypes = [C.c_char_p, C.c_char_p, C.c_int, C.c_uint64]
    assert lib.cb_store_pack_limit(*args, 5*block) == 1
    assert not target.exists()
    assert lib.cb_store_pack(*args) == 0, lib.cb_store_error()
    assert file_resident_bytes(target) == 0
    data = source.read_bytes()
    obj = lib.cb_store_open(os.fsencode(target))
    assert obj, lib.cb_store_error()
    try:
        for start in range(21*block, -1, -block):
            size = min(block, len(data)-start)
            assert read(lib, obj, start, size) == data[start:start+size]
    finally:
        lib.cb_store_close(obj)
    assert file_resident_bytes(target) == 0


@pytest.mark.parametrize('compressed', [False, True])
def test_disk_pack_copy_and_restore_bypass_page_cache(library, root, compressed):
    from clawbox.cube.managed_snapshot import file_resident_bytes
    lib = library
    data = b'A'*65536 + bytes(65536) + os.urandom(65536) + b'tail'*1024
    path = pack(lib, root, data, compressed)
    assert file_resident_bytes(path) == 0
    obj = lib.cb_store_open(os.fsencode(path)); assert obj, lib.cb_store_error()
    try:
        assert read(lib, obj, 0, len(data)) == data
    finally:
        lib.cb_store_close(obj)
    assert file_resident_bytes(path) == 0

    copied = root/'copied.pack'
    assert lib.cb_store_copy(os.fsencode(path), os.fsencode(copied)) == 0, lib.cb_store_error()
    assert file_resident_bytes(path) == file_resident_bytes(copied) == 0
    other = lib.cb_store_open(os.fsencode(copied)); assert other, lib.cb_store_error()
    try:
        assert read(lib, other, 4096, len(data)-4096) == data[4096:]
    finally:
        lib.cb_store_close(other)
    assert file_resident_bytes(copied) == 0


def test_tmpfs_pack_and_restore_remains_memory_backed(library, tmpfs_root):
    from clawbox.cube.managed_snapshot import file_resident_bytes
    lib = library
    data = os.urandom(65536)
    path = pack(lib, tmpfs_root, data, compressed=False)
    assert file_resident_bytes(path) > 0
    obj = lib.cb_store_open(os.fsencode(path)); assert obj, lib.cb_store_error()
    try:
        assert read(lib, obj, 0, len(data)) == data
    finally:
        lib.cb_store_close(obj)


def test_raw_sparse_disk_restore_uses_direct_io_pager_without_page_cache(library, root):
    from clawbox.cube.managed_snapshot import file_resident_bytes, release_file_cache
    lib = library
    size = 3*65536
    path = root/'raw-private.mem'
    with path.open('w+b', buffering=0) as stream:
        stream.truncate(size)
        os.pwrite(stream.fileno(), b'A'*4096, 0)
        os.pwrite(stream.fileno(), b'Z'*4096, 2*65536+4096)
        os.fsync(stream.fileno())
    release_file_cache(path)
    assert file_resident_bytes(path) == 0
    obj = lib.cb_store_open_raw(os.fsencode(path)); assert obj, lib.cb_store_error()
    view = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    ref = C.c_char.from_buffer(view)
    pager = lib.cb_pager_create(); assert pager, lib.cb_store_error()
    try:
        assert lib.cb_pager_map(pager, obj, C.addressof(ref), 0, size) == 0
        assert lib.cb_pager_prefetch(pager, C.addressof(ref), 4096) == 0
        assert lib.cb_pager_start(pager) == 0
        assert view[:4096] == b'A'*4096
        assert view[65536:65536+4096] == bytes(4096)
        assert view[2*65536+4096:2*65536+8192] == b'Z'*4096
        assert file_resident_bytes(path) == 0
    finally:
        lib.cb_pager_close(pager); del ref; view.close(); lib.cb_store_close(obj)


def test_hot_prefetch_materializes_only_requested_pages(library, root):
    lib = library
    path = pack(lib, root, b'A'*65536)
    obj = lib.cb_store_open(os.fsencode(path)); assert obj
    view = mmap.mmap(-1, 65536, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    ref = C.c_char.from_buffer(view)
    pager = lib.cb_pager_create(); assert pager, lib.cb_store_error()
    try:
        assert lib.cb_pager_map(pager, obj, C.addressof(ref), 0, 65536) == 0
        assert lib.cb_pager_prefetch(pager, C.addressof(ref)+4096, 4096) == 0, lib.cb_store_error()
        libc = C.CDLL(None, use_errno=True)
        libc.mincore.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p]
        present = (C.c_ubyte*16)()
        assert libc.mincore(C.addressof(ref), 65536, present) == 0
        assert [i for i, value in enumerate(present) if value & 1] == [1]
        assert view[4096] == ord('A')
        assert lib.cb_pager_start(pager) == 0
        assert view[8192] == ord('A')
    finally:
        lib.cb_pager_close(pager); del ref; view.close(); lib.cb_store_close(obj)


@pytest.mark.parametrize('packed', [False, True])
def test_guest_free_pages_do_not_resurrect_parent_or_overwrite_reuse(library, root, packed):
    lib = library
    page, block = 4096, 65536
    original = b'A'*block + b'B'*block + b'C'*block
    if packed:
        path = pack(lib, root, original)
    else:
        path = root/'private.mem'
        path.write_bytes(original)
    obj = (lib.cb_store_open if packed else lib.cb_store_open_raw)(os.fsencode(path))
    assert obj, lib.cb_store_error()
    views, pagers = [], []
    addresses = []
    try:
        for _ in range(2):
            view = mmap.mmap(-1, len(original), flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
            address = C.addressof(C.c_char.from_buffer(view))
            pager = lib.cb_pager_create()
            assert pager, lib.cb_store_error()
            views.append(view); pagers.append(pager); addresses.append(address)
            # Split one source at a sub-block boundary, exercising both maps.
            assert lib.cb_pager_map(pager, obj, address, 0, 5*page) == 0
            assert lib.cb_pager_map(pager, obj, address+5*page, 5*page, len(original)-5*page) == 0
            assert lib.cb_pager_start(pager) == 0
            assert view[:] == original
        view, pager, address = views[0], pagers[0], addresses[0]
        assert lib.cb_pager_discard(pager, address+1, page) == -1
        assert lib.cb_pager_discard(pager, address, len(original)+page) == -1
        assert view[:] == original  # Whole-range validation preceded mutation.
        first, length = page, 2*block+page
        assert lib.cb_pager_discard(pager, address+first, length) == 0, lib.cb_store_error()
        expected = bytearray(original)
        expected[first:first+length] = bytes(length)
        assert view[:] == expected
        assert views[1][:] == original
        # Guest reuses a reported page. A later neighbouring fault must not
        # replace it with a zero or a byte from the immutable ancestor.
        view[4*page:5*page] = b'X'*page
        expected[4*page:5*page] = b'X'*page
        for _ in range(20):
            assert lib.cb_pager_discard(pager, address+5*page, page) == 0
            with ThreadPoolExecutor(4) as pool:
                values = list(pool.map(lambda _: view[3*page:7*page], range(4)))
            assert all(x == expected[3*page:7*page] for x in values)
        assert view[:] == expected
        assert read(lib, obj, 0, len(original)) == original
        # A subsequent snapshot must serialize the current zeroes and writes.
        next_path = pack(lib, root, view[:], name='next-generation')
        next_obj = lib.cb_store_open(os.fsencode(next_path))
        assert next_obj, lib.cb_store_error()
        try:
            assert read(lib, next_obj, 0, len(original)) == expected
        finally:
            lib.cb_store_close(next_obj)
    finally:
        for pager in pagers: lib.cb_pager_close(pager)
        for view in views: view.close()
        lib.cb_store_close(obj)


def test_guest_free_pages_drop_physical_residency(library, root):
    lib = library
    size = 32*1024**2
    path = pack(lib, root, b'P'*size)
    obj = lib.cb_store_open(os.fsencode(path))
    assert obj, lib.cb_store_error()
    view = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    address = C.addressof(C.c_char.from_buffer(view))
    pager = lib.cb_pager_create()
    assert pager, lib.cb_store_error()
    libc = C.CDLL(None, use_errno=True)
    libc.mincore.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p]
    present = (C.c_ubyte*(size//4096))()

    def resident():
        assert libc.mincore(address, size, present) == 0
        return sum(bool(x & 1) for x in present)*4096

    try:
        assert lib.cb_pager_map(pager, obj, address, 0, size) == 0
        assert lib.cb_pager_start(pager) == 0
        assert view[:] == b'P'*size
        before = resident()
        assert before == size
        assert lib.cb_pager_discard(pager, address+4096, size-8192) == 0, lib.cb_store_error()
        after = resident()
        assert after == 8192
        print(f'guest-free private resident bytes: before={before}, after={after}, released={before-after}')
        assert view[0] == view[-1] == ord('P')
        assert view[4096:8192] == bytes(4096)
        assert read(lib, obj, 4096, 4096) == b'P'*4096
    finally:
        lib.cb_pager_close(pager); view.close(); lib.cb_store_close(obj)

@pytest.mark.parametrize('compressed',[False,True])
def test_roundtrip_sparse_tail_repack_and_parallel_reads(library,root,compressed):
    lib=library;data=b'A'*65536+bytes(65536)+os.urandom(65536)+b'tail'*1024
    path=pack(lib,root,data,compressed)
    obj=lib.cb_store_open(os.fsencode(path));assert obj,lib.cb_store_error()
    try:
        with ThreadPoolExecutor(16) as pool:
            values=list(pool.map(lambda _:read(lib,obj,4096,len(data)-4096),range(64)))
        assert all(value==data[4096:] for value in values)
        target=root/'repacked'
        assert lib.cb_store_repack(os.fsencode(path),os.fsencode(target),not compressed)==0
        other=lib.cb_store_open(os.fsencode(target));assert other
        try:assert read(lib,other,0,len(data))==data
        finally:lib.cb_store_close(other)
    finally:lib.cb_store_close(obj)


def test_parallel_pack_has_independent_errors_and_contents(library, root):
    lib = library
    values = [os.urandom(2*65536) for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        paths = list(pool.map(lambda item: pack(
            lib, root, item[1], True, name=f'parallel-{item[0]}'), enumerate(values)))
    for path, expected in zip(paths, values):
        obj = lib.cb_store_open(os.fsencode(path)); assert obj, lib.cb_store_error()
        try:
            assert read(lib, obj, 0, len(expected)) == expected
        finally:
            lib.cb_store_close(obj)


def test_foreground_checkpoint_holds_background_pack(library, root):
    lib = library
    lib.cb_store_foreground_begin.argtypes = []
    lib.cb_store_foreground_end.argtypes = []
    source, target = root/'priority.raw', root/'priority.pack'
    source.write_bytes(os.urandom(8*65536))
    finished = threading.Event()
    result = []

    assert lib.cb_store_foreground_begin() == 0
    thread = threading.Thread(target=lambda: (
        result.append(lib.cb_store_pack(os.fsencode(source), os.fsencode(target), True)),
        finished.set(),
    ))
    thread.start()
    try:
        time.sleep(.05)
        assert not finished.is_set()
    finally:
        assert lib.cb_store_foreground_end() == 0
    thread.join(5)
    assert not thread.is_alive() and result == [0] and target.exists()

def test_background_progress_during_overlapping_checkpoints(library, root):
    lib = library
    source, packed, copied = root/'input', root/'packed', root/'copy'
    # A large hole must not consume the foreground I/O allowance.
    with source.open('wb') as stream:
        stream.write(os.urandom(2*1024**2))
        stream.seek(512*1024**2)
        stream.write(b'Z'*65536)
    with ThreadPoolExecutor(1) as pool:
        assert lib.cb_store_foreground_begin() == 0
        assert lib.cb_store_foreground_begin() == 0
        try:
            job = pool.submit(lib.cb_store_pack, os.fsencode(source), os.fsencode(packed), 1)
            assert job.result(timeout=3) == 0
            job = pool.submit(lib.cb_store_copy, os.fsencode(packed), os.fsencode(copied))
            assert job.result(timeout=3) == 0
        finally:
            assert lib.cb_store_foreground_end() == 0
            assert lib.cb_store_foreground_end() == 0
    assert copied.read_bytes() == packed.read_bytes()
    obj = lib.cb_store_open(os.fsencode(copied))
    assert obj, lib.cb_store_error()
    try:
        assert read(lib, obj, 512*1024**2-4096, 8192) == bytes(4096)+b'Z'*4096
    finally:
        lib.cb_store_close(obj)


@pytest.mark.parametrize('compressed',[False,True])
def test_private_faults_hot_prefetch_and_vm_isolation(library,root,compressed):
    lib=library;data=b'A'*65536+b'B'*65536+os.urandom(65536)
    path=pack(lib,root,data,compressed);obj=lib.cb_store_open(os.fsencode(path));assert obj
    pagers=[];views=[];refs=[]
    try:
        for _ in range(2):
            view=mmap.mmap(-1,len(data),flags=mmap.MAP_PRIVATE|mmap.MAP_ANONYMOUS)
            ref=C.c_char.from_buffer(view);pager=lib.cb_pager_create();assert pager,lib.cb_store_error()
            views.append(view);refs.append(ref);pagers.append(pager)
            assert lib.cb_pager_map(pager,obj,C.addressof(ref),0,len(data))==0
            assert lib.cb_pager_prefetch(pager,C.addressof(ref),65536)==0,lib.cb_store_error()
            assert lib.cb_pager_start(pager)==0
        # Overlapping reads exercise duplicate fault events; only missing pages
        # are copied. Restored writes must survive later faults in the same block.
        views[0][0]=ord('X')
        with ThreadPoolExecutor(16) as pool:
            actual=list(pool.map(lambda i:views[i%2][65536:],range(64)))
        assert all(value==data[65536:] for value in actual)
        assert views[0][0]==ord('X') and views[1][0]==ord('A')
        assert read(lib,obj,0,len(data))==data
    finally:
        for pager in pagers:lib.cb_pager_close(pager)
        refs.clear();del ref
        for view in views:view.close()
        lib.cb_store_close(obj)

@pytest.mark.parametrize('packed', [False, True])
def test_fault_window_skips_gaps_and_prefetched_pages(library, root, packed):
    lib = library
    data = b'A'*65536 + b'B'*65536
    if packed:
        path = pack(lib, root, data)
    else:
        path = root/'delta'
        path.write_bytes(data)
    trace = Path(str(path)+'.fault-window')
    trace.write_bytes(bytes(lib.cb_packed_fault_window_bytes() if packed else lib.cb_fault_window_bytes()))
    obj = (lib.cb_store_open if packed else lib.cb_store_open_raw)(os.fsencode(path))
    assert obj, lib.cb_store_error()
    pager = lib.cb_pager_create()
    assert pager, lib.cb_store_error()
    view = mmap.mmap(-1, 16384, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    address = C.addressof(C.c_char.from_buffer(view))
    try:
        # Register in reverse address order, leaving a gap before each mapping.
        assert lib.cb_pager_map(pager, obj, address+12288, 0, 4096) == 0
        assert lib.cb_pager_map(pager, obj, address+4096, 65536, 4096) == 0
        assert lib.cb_pager_prefetch(pager, address+8192, 8192) == 0
        assert lib.cb_pager_start(pager) == 0
        assert view[12288] == ord('A')
        assert view[4096] == ord('B')
        # Even when both ends belong to the pager, a template/gap in the
        # middle must reject the entire discard before dropping either end.
        view[8192] = ord('G')
        assert lib.cb_pager_discard(pager, address+4096, 12288) == -1
        assert view[4096] == ord('B') and view[8192] == ord('G') and view[12288] == ord('A')
    finally:
        lib.cb_pager_close(pager)
        view.close()
        lib.cb_store_close(obj)
    assert list(memoryview(trace.read_bytes()).cast('Q')[:3]) == [1, 65537, 0]
    demand, ns, read, prefetch, pre_ns, pre_read, *decode = memoryview(trace.read_bytes()).cast('Q')[1024:]
    size = 4096 if packed else 65536
    assert (demand, read, prefetch, pre_read) == (1, size, 1, size)
    if packed:
        assert len(decode) == 2 and 0 < decode[0] <= ns and 0 < decode[1] <= pre_ns
    assert ns > 0 and pre_ns > 0


@pytest.mark.parametrize('packed', [False, True])
@pytest.mark.parametrize('present', [0, 7, 15])
def test_demand_range_preserves_modified_prefetch_and_fills_holes(library, root, packed, present):
    page = 4096
    data = b''.join(bytes([i+1])*page for i in range(16))
    lib = library
    if packed:
        obj = lib.cb_store_open(os.fsencode(pack(lib, root, data)))
    else:
        source = root/'increment'
        source.write_bytes(data)
        obj = lib.cb_store_open_raw(os.fsencode(source))
    assert obj, lib.cb_store_error()
    view = mmap.mmap(-1, len(data), flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    addr = C.addressof(C.c_char.from_buffer(view))
    pager = lib.cb_pager_create()
    assert pager, lib.cb_store_error()
    try:
        assert lib.cb_pager_map(pager, obj, addr, 0, len(data)) == 0
        offset = present*page
        assert lib.cb_pager_prefetch(pager, addr+offset, page) == 0
        view[offset:offset+page] = b'x'*page
        assert lib.cb_pager_start(pager) == 0
        # First fault after the pre-existing page exercises a short copy.
        fault = (present+1) % 16 * page
        assert view[fault] == data[fault]
        assert view[:] == data[:offset] + b'x'*page + data[offset+page:]
    finally:
        lib.cb_pager_close(pager)
        view.close()
        lib.cb_store_close(obj)


def test_split_prefetch_reads_each_layer_block_once(library, root):
    lib = library
    traces, objects = [], []
    view = mmap.mmap(-1, 65536, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    addr = C.addressof(C.c_char.from_buffer(view))
    pager = lib.cb_pager_create()
    assert pager, lib.cb_store_error()
    try:
        for name in ('A', 'B'):
            source = root / name
            source.write_bytes(name.encode() * 65536)
            trace = root / (name + '.fault-window')
            trace.write_bytes(bytes(lib.cb_fault_window_bytes()))
            traces.append(trace)
            obj = lib.cb_store_open_raw(os.fsencode(source))
            assert obj, lib.cb_store_error()
            objects.append(obj)
        # Same split and hint order as the planning regression test.
        for index, gpa, length in [(0, 8192, 4096), (0, 16384, 8192), (1, 12288, 4096)]:
            assert lib.cb_pager_map(pager, objects[index], addr+gpa, gpa, length) == 0
        for gpa, length in [(8192, 4096), (16384, 8192), (12288, 4096)]:
            assert lib.cb_pager_prefetch(pager, addr+gpa, length) == 0
        assert lib.cb_pager_start(pager) == 0
        assert view[8192:24576] == b'A'*4096 + b'B'*4096 + b'A'*8192
        for trace in traces:
            counts = memoryview(trace.read_bytes()).cast('Q')[1024:]
            assert counts[0] == 0 and counts[5] == 65536
    finally:
        lib.cb_pager_close(pager)
        view.close()
        for obj in objects:
            lib.cb_store_close(obj)


def test_adjacent_generations_prefetch_fault_and_recheckpoint(library, root):
    lib = library
    page = 4096
    objects = []
    try:
        def publish(name, data):
            path = pack(lib, root, data, name=name)
            obj = lib.cb_store_open(os.fsencode(path))
            assert obj, lib.cb_store_error()
            objects.append(obj)

        for g in range(3):
            publish(f'g{g+1}', b''.join(bytes([16*g+i])*page for i in range(16)))
        sources = [(0, 7), (2, 1), (1, 3), (0, 0)]
        expected = [bytes([i])*page for i in (7, 33, 19, 0)]
        for generation in (3, 4):
            pager = lib.cb_pager_create()
            assert pager, lib.cb_store_error()
            view = mmap.mmap(-1, 4*page, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
            try:
                addr = C.addressof(C.c_char.from_buffer(view))
                for i in (2, 0, 3, 1):
                    obj, offset = sources[i]
                    assert lib.cb_pager_map(pager, objects[obj], addr+i*page, offset*page, page) == 0
                assert lib.cb_pager_prefetch(pager, addr+page, 2*page) == 0
                assert lib.cb_pager_start(pager) == 0
                # The two outer pages require real missing-page faults.
                for i in (1, 2, 3, 0):
                    assert view[i*page:(i+1)*page] == expected[i]
                if generation == 3:
                    expected[2] = b'Z'*page
                    view[2*page:3*page] = expected[2]
                    publish('g4', view[2*page:3*page])
                    sources[2] = (3, 0)
            finally:
                lib.cb_pager_close(pager)
                view.close()
    finally:
        for obj in objects:
            lib.cb_store_close(obj)


def test_disjoint_incremental_ranges_preserve_newer_dirty_pages(library,root):
    lib=library
    old=lib.cb_store_open(os.fsencode(pack(lib,root,b'A'*65536,name='old')))
    new=lib.cb_store_open(os.fsencode(pack(lib,root,b'B'*65536,name='new')))
    pager=lib.cb_pager_create();assert pager
    view=mmap.mmap(-1,65536,flags=mmap.MAP_PRIVATE|mmap.MAP_ANONYMOUS)
    ref=C.c_char.from_buffer(view);address=C.addressof(ref)
    try:
        for obj,start,length in [(old,0,4096),(new,4096,4096),(old,8192,57344)]:
            assert lib.cb_pager_map(pager,obj,address+start,start,length)==0,lib.cb_store_error()
        assert lib.cb_pager_start(pager)==0
        view[4096]=ord('Z')
        assert view[8192:]==b'A'*57344
        assert view[0:4096]==b'A'*4096
        assert view[4096:8192]==b'Z'+b'B'*4095
    finally:
        lib.cb_pager_close(pager);del ref;view.close();lib.cb_store_close(old);lib.cb_store_close(new)

def test_open_fd_survives_source_rename_and_unlink(library,root):
    lib=library;path=pack(lib,root,b'C'*65536);obj=lib.cb_store_open(os.fsencode(path));assert obj
    path.unlink()
    try:assert read(lib,obj,0,65536)==b'C'*65536
    finally:lib.cb_store_close(obj)

def test_corruption_and_invalid_range_fail(library,root):
    lib=library;path=pack(lib,root,os.urandom(65536),False)
    with path.open('r+b') as stream:stream.seek(8192);stream.write(b'broken')
    obj=lib.cb_store_open(os.fsencode(path));assert obj
    try:
        output=C.create_string_buffer(65536)
        assert lib.cb_store_read(obj,0,65536,output)==-1
        assert b'checksum' in lib.cb_store_error()
        assert lib.cb_store_read(obj,65536,1,output)==-1
    finally:lib.cb_store_close(obj)


def test_real_page_idle_background_sampling_learns_native_restored_pages(library, root, monkeypatch):
    import threading
    import time
    from types import SimpleNamespace
    from clawbox.experiments import tool_access
    from clawbox.experiments.page_access import _VirtualRange
    lib=library;size=4*1024**2
    obj=lib.cb_store_open(os.fsencode(pack(lib,root,b'A'*size)))
    pager=lib.cb_pager_create();assert pager
    view=mmap.mmap(-1,size,flags=mmap.MAP_PRIVATE|mmap.MAP_ANONYMOUS)
    ref=C.c_char.from_buffer(view);address=C.addressof(ref)
    tracker=None
    try:
        assert lib.cb_pager_map(pager,obj,address,0,size)==0
        assert lib.cb_pager_prefetch(pager,address,size)==0
        assert lib.cb_pager_start(pager)==0
        backend=tool_access.LinuxAccessBackend(root,max_pages=1024)
        backend.layouts['test']={}
        monkeypatch.setattr(tool_access,'discover_virtual_ranges',lambda **kwargs:
            ([_VirtualRange(os.getpid(),address,0x40000000,size,'anonymous',0,0,'delta','local')],[os.getpid()]))
        class VM:
            role='tool';sandbox_id='native-sampling';_generation=1;resident=True;template='test'
        vm=VM();armed=threading.Event();learned=threading.Event();events=[]
        original_arm=backend.arm
        def arm(pfns):
            original_arm(pfns);armed.set()
        backend.arm=arm
        def emit(event):
            events.append(event)
            if event.get('event')=='snapshot_tool_access':learned.set()
        core=tool_access.ToolAccessHistory(SimpleNamespace(access_history_steps=3,
            access_sample_every=1,access_max_windows=1),emit,backend=backend)
        tracker=tool_access.BackgroundAccessHistory(core,emit)
        tracker.begin(vm,'read',root)
        assert armed.wait(10),events
        # Read a hot subset after arming; leave other resident pages untouched.
        for i in range(0,size//2,4096):assert view[i]==65
        tracker.finish(vm,'read')
        assert learned.wait(10),events
        profile=tracker.profile(vm)
        assert profile and any(0x40000000 <= gpa < 0x40200000 for gpa in profile)
        assert len(profile)<size//4096
    finally:
        if tracker:tracker.close()
        lib.cb_pager_close(pager);del ref;view.close();lib.cb_store_close(obj)
