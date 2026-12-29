"""Tool-window access history, separate from dirty and resident-page histories.

Linux page-idle is a physical-page signal. Shared aliases conservatively inherit
activity from any accessor; this is not per-VM instruction attribution. One
controller owns arming, so overlapping tools cannot erase each other's evidence.
"""
from __future__ import annotations

from collections import Counter, deque
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
from threading import RLock, local
import time
from weakref import WeakKeyDictionary

import numpy as np

from clawbox.cube.snapshot_lineage import PreparedPages

from .page_access import (
    PAGEMAP_PRESENT, PAGEMAP_PFN_MASK, _LineageRange, _PageIdleSegment,
    _coalesce_scan_ranges, discover_virtual_ranges, validate_page_idle_host,
)


_TEMPLATE_TOOL_HISTORY_WINDOWS = 32


def tool_profile_key(operation, command):
    """Stable, deliberately coarse Tool identity for access-history reuse."""
    operation = str(operation or 'exec').strip().lower()
    if operation != 'exec':
        return operation
    from clawbox.tuning.clawtune import shell_command_heads
    heads = shell_command_heads(command if isinstance(command, str) else None)
    # Agent commands commonly start with ``cd <repo> &&``.  ClawTune already
    # normalizes paths and shell syntax; skip only that generic directory hop.
    head = next((value for value in heads if value != 'cd'), None)
    return f'exec:{head}' if head else 'exec'


def template_layout(storage: Path, template: str):
    """Read native GPA/file offsets, never infer GPA from file length or ISA."""
    if Path(template).name != template or template in {'.', '..'}:
        raise ValueError('invalid native template identity')
    metadata = storage / 'snapshots' / template / 'metadata'
    catalog = json.loads((metadata / 'catalog.json').read_text())
    if catalog['snapshot_id'] != template or catalog['memory_kind'] != 'volume':
        raise RuntimeError('tool access requires a native volume template catalog')
    volume = catalog['memory_vol']
    if Path(volume).name != volume:
        raise RuntimeError('invalid native memory volume')
    path = storage / 'objects' / 'volumes' / volume / volume
    state = json.loads((metadata / 'snapshot/state.json').read_text())
    memory = json.loads(state['snapshots']['memory-manager']['snapshot_data']
                        ['memory-manager-section']['snapshot'])
    ranges, offset = [], 0
    for item in memory['memory_ranges']['data']:
        length = int(item['length'])
        ranges.append(_LineageRange(offset, offset + length, int(item['gpa'])))
        offset += length
    stat = path.stat()
    if offset != stat.st_size or not ranges:
        raise RuntimeError('native template memory ranges do not match RAM file')
    from .page_access import managed_mapping
    stat, ranges = managed_mapping(path, ranges, stat)
    return {(stat.st_dev, stat.st_ino): (0, path.name, 'template', ranges)}


def scan_pages(ranges, proc_root: Path = Path('/proc')):
    """Compact sorted (GPA, PFN) pairs; newly faulted/COW pages remain visible."""
    page = os.sysconf('SC_PAGE_SIZE')
    result = []
    with ExitStack() as stack:
        descriptors = {}
        for item in _coalesce_scan_ranges(ranges):
            if item.pid not in descriptors:
                descriptors[item.pid] = stack.enter_context(
                    (proc_root / str(item.pid) / 'pagemap').open('rb', buffering=0))
            for start in range(0, item.length, 16 * 1024 * 1024):
                size = min(16 * 1024 * 1024, item.length - start)
                raw = os.pread(descriptors[item.pid].fileno(), size // page * 8,
                               (item.hva + start) // page * 8)
                if len(raw) != size // page * 8:
                    raise RuntimeError('short pagemap read during tool access tracking')
                values = np.frombuffer(raw, dtype='<u8')
                indices = np.flatnonzero(values & np.uint64(PAGEMAP_PRESENT))
                pfns = values[indices] & np.uint64(PAGEMAP_PFN_MASK)
                if np.any(pfns == 0):
                    raise RuntimeError('PFNs unavailable; tool access requires CAP_SYS_ADMIN')
                result.append(np.column_stack((item.gpa + start + indices * page, pfns)))
    if not result:
        return np.empty((0, 2), dtype=np.uint64)
    rows = np.concatenate(result).astype(np.uint64)
    return rows[np.argsort(rows[:, 0])]


def scan_sampled_pages(ranges, limit, proc_root=Path('/proc')):
    """Read contiguous pagemap spans and gather the same midpoint sample.

    Avoid thousands of tiny preads and Python objects on the Tool start path.
    Only selected pages can enter the idle bitmap or the learned profile.
    """
    page = 4096
    count = sum(r.length // page for r in ranges)
    if not limit or count <= limit or limit < 128:
        selected, _ = sample_virtual_ranges(ranges, limit)
        return scan_pages(selected, proc_root) if proc_root != Path('/proc') else scan_pages(selected)
    indices = ((2*np.arange(limit, dtype=np.int64)+1)*count)//(2*limit)
    ends = np.cumsum([r.length//page for r in ranges])
    owners = np.searchsorted(ends, indices, side='right')
    offsets = indices - np.r_[0, ends[:-1]][owners]
    hva = np.array([r.hva//page for r in ranges])[owners]+offsets
    gpa = np.array([r.gpa//page for r in ranges])[owners]+offsets
    pids = np.array([r.pid for r in ranges])[owners]
    entries = np.empty(limit, dtype=np.uint64)
    for pid in np.unique(pids):
        selected = np.flatnonzero(pids == pid)
        selected = selected[np.argsort(hva[selected])]
        with (proc_root/str(pid)/'pagemap').open('rb', buffering=0) as f:
            # At most 512 KiB of pagemap per read, not guest memory.
            buckets = hva[selected] // 65536
            for group in np.split(selected, np.flatnonzero(np.diff(buckets))+1):
                first, last = int(hva[group[0]]), int(hva[group[-1]])
                size = (last-first+1)*8
                raw = os.pread(f.fileno(), size, first*8)
                if len(raw) != size:
                    raise RuntimeError('short pagemap read during tool access tracking')
                entries[group] = np.frombuffer(raw, dtype='<u8')[hva[group]-first]
    present = (entries & np.uint64(PAGEMAP_PRESENT)) != 0
    pfns = entries[present] & np.uint64(PAGEMAP_PFN_MASK)
    if np.any(pfns == 0):
        raise RuntimeError('PFNs unavailable; tool access requires CAP_SYS_ADMIN')
    rows = np.column_stack(((gpa[present]*page).astype(np.uint64), pfns))
    return rows[rows[:, 0].argsort()]


def sample_virtual_ranges(ranges, max_pages, page_size=4096):
    """Select stable, evenly spaced guest pages before reading pagemap."""
    candidate_pages = sum(item.length // page_size for item in ranges)
    if not max_pages or candidate_pages <= max_pages:
        return ranges, candidate_pages
    # Midpoints of equal-size ordinal buckets cover the entire guest mapping.
    selected_ordinals = [
        ((2 * index + 1) * candidate_pages) // (2 * max_pages)
        for index in range(max_pages)
    ]
    selected = []
    range_start = 0
    ordinal_index = 0
    for item in ranges:
        pages = item.length // page_size
        range_end = range_start + pages
        while (ordinal_index < len(selected_ordinals)
               and selected_ordinals[ordinal_index] < range_end):
            offset = (selected_ordinals[ordinal_index] - range_start) * page_size
            selected.append(replace(
                item, hva=item.hva + offset, gpa=item.gpa + offset,
                file_offset=item.file_offset + offset, length=page_size,
            ))
            ordinal_index += 1
        range_start = range_end
    return _coalesce_scan_ranges(selected), candidate_pages


class LinuxAccessBackend:
    def __init__(self, storage: Path, max_pages=None):
        validate_page_idle_host()
        if os.sysconf('SC_PAGE_SIZE') != 4096:
            raise RuntimeError('tool access history currently requires 4 KiB host pages')
        import fcntl
        self.guard = open('/run/clawbox-tool-access.lock', 'a')
        try:
            fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.guard.close()
            raise RuntimeError('another tool-access tracker owns page-idle; finish that run first')
        self.storage = storage
        self.fd = None
        try:
            self.fd = os.open('/sys/kernel/mm/page_idle/bitmap', os.O_RDWR)
            self.flags_fd = os.open('/proc/kpageflags', os.O_RDONLY)
        except BaseException:
            if self.fd is not None:
                os.close(self.fd)
            self.guard.close()
            raise
        self.max_pages = max_pages
        self.layouts = {}
        self._stats = local()

    @property
    def compound_pages(self):
        return getattr(self._stats, 'compound_pages', 0)

    @property
    def resident_pages(self):
        return getattr(self._stats, 'resident_pages', 0)

    @property
    def candidate_pages(self):
        return getattr(self._stats, 'candidate_pages', 0)

    @property
    def sampled_address_pages(self):
        return getattr(self._stats, 'sampled_address_pages', 0)

    def scan(self, vm, cgroup):
        snapshot = getattr(vm, '_replica_memory_path', None)
        if not snapshot and vm.template not in self.layouts:
            self.layouts[vm.template] = template_layout(self.storage, vm.template)
        layout = None if snapshot else self.layouts[vm.template]
        ranges, _ = discover_virtual_ranges(cgroup=Path(cgroup),
            snapshot=Path(snapshot) if snapshot else Path('.'), layout=layout)
        candidate_pages = sum(item.length // 4096 for item in ranges)
        rows = scan_sampled_pages(ranges, self.max_pages)
        self._stats.candidate_pages = candidate_pages
        self._stats.sampled_address_pages = min(self.max_pages or candidate_pages, candidate_pages)
        self._stats.resident_pages = len(rows)
        # page-idle tracks a compound page at its head, not its tail PFNs.
        # Propagate a folio's access to all mapped base pages conservatively.
        pfns = sorted(set(map(int, rows[:, 1])))
        flags = _PageIdleSegment._read_words(self.flags_fd, pfns)
        heads = {}
        for pfn in pfns:
            if pfn in heads:
                continue
            if not flags[pfn] & (1 << 16):  # KPF_COMPOUND_TAIL
                heads[pfn] = pfn
                continue
            trail = [pfn]
            cursor = pfn - 1
            while cursor >= 0:
                if cursor in heads:
                    for tail in trail:
                        heads[tail] = heads[cursor]
                    break
                if cursor not in flags:
                    start = max(0, cursor - 511)
                    flags.update(_PageIdleSegment._read_words(self.flags_fd, list(range(start, cursor + 1))))
                if flags[cursor] & (1 << 15):  # KPF_COMPOUND_HEAD
                    for tail in trail:
                        heads[tail] = cursor
                    heads[cursor] = cursor
                    break
                if not flags[cursor] & (1 << 16) or pfn - cursor > 262144:
                    raise RuntimeError('compound-page topology changed during access scan; retry qualification on a stable host')
                trail.append(cursor)
                cursor -= 1
            else:
                raise RuntimeError('compound-page head is unavailable')
        self._stats.compound_pages = sum(heads[pfn] != pfn for pfn in map(int, rows[:, 1]))
        rows[:, 1] = [heads[int(pfn)] for pfn in rows[:, 1]]
        return rows

    def arm(self, pfns):
        _PageIdleSegment._arm_words(self.fd, _PageIdleSegment._word_masks(
            (0, int(pfn)) for pfn in pfns))

    def accessed(self, pfns):
        words = _PageIdleSegment._read_words(self.fd, sorted({int(pfn) // 64 for pfn in pfns}))
        return {int(pfn) for pfn in pfns
                if not words[int(pfn) // 64] & (1 << (int(pfn) % 64))}

    def close(self):
        os.close(self.fd)
        os.close(self.flags_fd)
        self.guard.close()


class ToolAccessHistory:
    """Last N completed tool windows per VM; overlapping calls form one window.

Armed PFNs are reference-counted across open windows. A second alias never
re-arms an existing PFN, which would erase the first window's accesses.
"""
    def __init__(self, spec, emit, *, backend, on_sample=None):
        self.spec, self.emit, self.backend = spec, emit, backend
        self._lock = RLock()
        # Kernel page-idle I/O must serialize shared-PFN arming and reads, but
        # must not hold up metadata access or unselected tool executions.
        self._io_lock = RLock()
        self._active_samples = 0
        self._windows = {}
        self._history = WeakKeyDictionary()
        self._profiles = WeakKeyDictionary()
        self._key_history = WeakKeyDictionary()
        self._key_profiles = WeakKeyDictionary()
        self._template_key_history = {}
        self._template_key_profiles = {}
        self._last_window = WeakKeyDictionary()
        self._prefetch_plans = WeakKeyDictionary()
        self._references = Counter()
        self._sample_windows = WeakKeyDictionary()
        self._vm_locks = WeakKeyDictionary()
        self.on_sample = on_sample

    def _vm_lock(self, vm):
        with self._lock:
            return self._vm_locks.setdefault(vm, RLock())

    def enabled(self, vm):
        if vm.role == 'runtime':
            return getattr(self.spec, 'runtime_history', False)
        return vm.role == 'tool' and getattr(vm, 'snapshot_hot_prefetch_bytes', 1) > 0

    def begin(self, vm, execution_id, cgroup, profile_key=None):
        if not self.enabled(vm):
            return
        started, cpu = time.monotonic(), time.thread_time()
        with self._vm_lock(vm):
            with self._lock:
                window = self._windows.get(vm)
                if window is not None:
                    if execution_id in window['executions']:
                        raise RuntimeError('duplicate tool access begin')
                    window['executions'].add(execution_id)
                    if profile_key is not None:
                        window['profile_keys'].add(profile_key)
                    window['calls'] += 1
                    return
                sampling = self._sample_windows.setdefault(vm, {})
                generation, count = sampling.get(profile_key, (-1, 0))
                if generation != vm._generation:
                    count = 0
                if count % getattr(self.spec, 'access_sample_every', 1):
                    sampling[profile_key] = (vm._generation, count+1)
                    self._windows[vm] = dict(executions={execution_id}, calls=1, skipped=True,
                                             profile_keys={profile_key} if profile_key is not None else set())
                    return False
                if self._active_samples >= getattr(self.spec, 'access_max_windows', 8):
                    # Do not queue optional observations behind other VMs.
                    # Keep this VM eligible for its next tool window.
                    self._windows[vm] = dict(executions={execution_id}, calls=1, skipped=True)
                    self.emit(dict(event='snapshot_tool_access_skipped', role=vm.role,
                        sandbox_id=vm.sandbox_id, reason='sampling_capacity',
                        active_windows=self._active_samples))
                    return False
                self._active_samples += 1
            try:
                scan_started = time.monotonic()
                rows = self.backend.scan(vm, cgroup)
                scanned = time.monotonic()
                pfns = set(map(int, rows[:, 1]))
                with self._io_lock:
                    arm_started = time.monotonic()
                    with self._lock:
                        fresh = pfns - self._references.keys()
                    self.backend.arm(fresh)
                    armed = time.monotonic()
                    with self._lock:
                        self._references.update(pfns)
                        sampling[profile_key] = (vm._generation, count+1)
                        self._windows[vm] = dict(executions={execution_id}, calls=1,
                            rows=rows, pfns=pfns, cgroup=cgroup, generation=vm._generation,
                            sandbox_id=vm.sandbox_id,
                            profile_keys={profile_key} if profile_key is not None else set(),
                            started=started, begin_scan_seconds=scanned-scan_started,
                            begin_lock_wait_seconds=arm_started-scanned, arm_seconds=armed-arm_started,
                            begin_cpu=time.thread_time()-cpu,
                            begin_seconds=time.monotonic()-started)
                return True
            except BaseException:
                with self._lock:
                    self._active_samples -= 1
                raise

    def finish(self, vm, execution_id, *, cancelled=False, profile_keys=None):
        started, cpu = time.monotonic(), time.thread_time()
        with self._vm_lock(vm):
            with self._lock:
                window = self._windows.get(vm)
                if window is None or execution_id not in window['executions']:
                    if cancelled:
                        return
                    raise RuntimeError('tool access completion has no matching begin')
                window['executions'].remove(execution_id)
                window['cancelled'] = window.get('cancelled', False) or cancelled
                if window['executions']:
                    return
                if window.get('skipped'):
                    del self._windows[vm]
                    return
            hot = None
            try:
                if window['cancelled']:
                    return
                if vm._generation != window['generation'] or not vm.resident:
                    raise RuntimeError('VM changed during a tool access window')
                scan_started = time.monotonic()
                rows = self.backend.scan(vm, window['cgroup'])
                scanned = time.monotonic()
                previous = window['rows']
                with self._io_lock:
                    access_started = time.monotonic()
                    active = self.backend.accessed(set(map(int, rows[:, 1])) | window['pfns'])
                    accessed = time.monotonic()
                old = dict((int(gpa), int(pfn)) for gpa, pfn in previous)
                hot = {int(gpa) for gpa, pfn in rows
                       if int(pfn) in active or old.get(int(gpa)) != int(pfn)}
                hot.update(int(gpa) for gpa, pfn in previous if int(pfn) in active)
                if (vm._generation != window['generation'] or not vm.resident
                        or vm.sandbox_id != window['sandbox_id']):
                    self.emit(dict(event='snapshot_tool_access_skipped', sandbox_id=window['sandbox_id'],
                                   reason='generation_changed_during_scan'))
                    return
                with self._lock:
                    keys = set(window['profile_keys'] if profile_keys is None else profile_keys)
                    profile_key = next(iter(keys)) if len(keys) == 1 else None
                    previous_window = self._last_window.get(vm)
                    keyed = self._key_history.setdefault(vm, {})
                    same_key_history_available = profile_key is not None and profile_key in keyed
                    previous_same = (keyed[profile_key][-1]
                                     if same_key_history_available else frozenset())
                    previous_any = previous_window[1] if previous_window is not None else frozenset()
                    same_overlap = len(set(hot) & set(previous_same))
                    adjacent_overlap = len(set(hot) & set(previous_any))
                    history = self._history.setdefault(vm, deque(maxlen=self.spec.access_history_steps))
                    history.append(frozenset(hot))
                    self._profiles[vm] = dict(Counter(gpa for step in history for gpa in step))
                    if profile_key is not None:
                        key_history = keyed.setdefault(
                            profile_key, deque(maxlen=self.spec.access_history_steps))
                        key_history.append(frozenset(hot))
                        self._key_profiles.setdefault(vm, {})[profile_key] = dict(
                            Counter(gpa for step in key_history for gpa in step))
                        template = str(getattr(vm, 'template', '') or '').strip()
                        if template:
                            template_key = (template, profile_key)
                            template_history = self._template_key_history.setdefault(
                                template_key, deque(maxlen=_TEMPLATE_TOOL_HISTORY_WINDOWS))
                            template_history.append(frozenset(hot))
                            self._template_key_profiles[template_key] = dict(
                                Counter(gpa for step in template_history for gpa in step))
                    self._last_window[vm] = (profile_key, frozenset(hot))
                    self.emit(dict(event='snapshot_tool_access', role=vm.role,
                        sandbox_id=vm.sandbox_id, generation=vm._generation,
                        tool_profile_key=profile_key, profile_key_count=len(keys),
                        metric='physical_page_referenced_during_tool_window',
                        tracking_granularity='sampled_host_folio',
                        compound_base_pages=getattr(self.backend, 'compound_pages', 0),
                        shared_alias_attribution='conservative', tool_calls=window['calls'],
                        history_windows=len(history), accessed_pages=len(hot),
                        hot_pages=len(set().union(*history)),
                        present_pages=getattr(self.backend, 'resident_pages', len(rows)),
                        candidate_pages=getattr(self.backend, 'candidate_pages', len(rows)),
                        sampled_address_pages=getattr(
                            self.backend, 'sampled_address_pages', len(rows)),
                        sampled_present_pages=len(rows),
                        same_key_history_available=same_key_history_available,
                        previous_same_key_pages=len(previous_same),
                        same_key_reused_pages=same_overlap,
                        same_key_current_coverage=(same_overlap/len(hot) if hot else None),
                        previous_window_pages=len(previous_any),
                        previous_window_available=previous_window is not None,
                        previous_window_profile_key=(previous_window[0] if previous_window else None),
                        previous_window_same_key=(previous_window is not None
                                                  and previous_window[0] == profile_key
                                                  and profile_key is not None),
                        previous_window_reused_pages=adjacent_overlap,
                        previous_window_current_coverage=(adjacent_overlap/len(hot) if hot else None),
                        pagemap_record_bytes=previous.nbytes+rows.nbytes,
                        begin_scan_seconds=window['begin_scan_seconds'],
                        begin_lock_wait_seconds=window['begin_lock_wait_seconds'],
                        arm_seconds=window['arm_seconds'], finish_scan_seconds=scanned-scan_started,
                        finish_lock_wait_seconds=access_started-scanned,
                        access_read_seconds=accessed-access_started,
                        service_seconds=window['begin_seconds']+time.monotonic()-started,
                        thread_cpu_seconds=window['begin_cpu']+time.thread_time()-cpu))
                    plan = self._prefetch_plans.pop(vm, None)
                    if plan is not None and plan['generation'] == vm._generation:
                        sampled = set(map(int, previous[:, 0])) | set(map(int, rows[:, 0]))
                        tracked = plan['pages'] & sampled
                        hits = tracked & set(hot)
                        predicted_tracked = plan['predicted_pages'] & sampled
                        predicted_hits = predicted_tracked & set(hot)
                        spatial_tracked = plan['spatial_pages'] & sampled
                        spatial_hits = spatial_tracked & set(hot)
                        self.emit(dict(event='snapshot_hot_prefetch_observed', role=vm.role,
                            sandbox_id=vm.sandbox_id, generation=vm._generation,
                            planned_profile_key=plan['profile_key'],
                            actual_tool_profile_key=profile_key,
                            profile_source=plan['profile_source'],
                            planned_pages=len(plan['pages']), sampled_planned_pages=len(tracked),
                            unobserved_planned_pages=len(plan['pages']-sampled),
                            used_prefetched_pages=len(hits),
                            unused_sampled_prefetched_pages=len(tracked-hits),
                            sampled_prefetch_hit_rate=(len(hits)/len(tracked) if tracked else None),
                            predicted_planned_pages=len(plan['predicted_pages']),
                            sampled_predicted_pages=len(predicted_tracked),
                            unobserved_predicted_pages=len(plan['predicted_pages']-sampled),
                            used_predicted_pages=len(predicted_hits),
                            sampled_predicted_hit_rate=(len(predicted_hits)/len(predicted_tracked)
                                                        if predicted_tracked else None),
                            spatial_planned_pages=len(plan['spatial_pages']),
                            sampled_spatial_pages=len(spatial_tracked),
                            unobserved_spatial_pages=len(plan['spatial_pages']-sampled),
                            used_spatial_pages=len(spatial_hits),
                            sampled_spatial_hit_rate=(len(spatial_hits)/len(spatial_tracked)
                                                      if spatial_tracked else None)))
            finally:
                with self._lock:
                    del self._windows[vm]
                    for pfn in window['pfns']:
                        self._references[pfn] -= 1
                        if not self._references[pfn]:
                            del self._references[pfn]
                    self._active_samples -= 1
            if self.on_sample is not None and hot is not None:
                self.on_sample(vm, hot)
            return hot is not None

    def latest_profile_key(self, vm):
        with self._lock:
            return self._last_window.get(vm, (None,))[0]

    def profile(self, vm, profile_key=None):
        with self._lock:
            profiles = self._key_profiles.get(vm, {})
            if profile_key is not None and profile_key in profiles:
                return dict(profiles[profile_key])
            template = str(getattr(vm, 'template', '') or '').strip()
            template_key = (template, profile_key)
            if template and profile_key is not None and template_key in self._template_key_profiles:
                return dict(self._template_key_profiles[template_key])
            return dict(self._profiles.get(vm, {}))

    def profile_source(self, vm, profile_key=None):
        with self._lock:
            if profile_key is not None and profile_key in self._key_profiles.get(vm, {}):
                return 'tool_key'
            template = str(getattr(vm, 'template', '') or '').strip()
            if (template and profile_key is not None
                    and (template, profile_key) in self._template_key_profiles):
                return 'template_tool_key'
            return 'vm_history'

    def register_prefetch(self, vm, pages, *, predicted_pages=None,
                          profile_key=None, profile_source='vm_history'):
        if not self.enabled(vm):
            return
        with self._lock:
            if isinstance(pages, PreparedPages):
                pages, predicted, spatial = pages.selected, pages.predicted, pages.spatial
            else:
                pages = frozenset(map(int, pages))
                predicted = (pages if predicted_pages is None
                             else frozenset(map(int, predicted_pages)) & pages)
                spatial = pages-predicted
            self._prefetch_plans[vm] = dict(
                generation=vm._generation, pages=pages,
                predicted_pages=predicted, spatial_pages=spatial,
                profile_key=profile_key, profile_source=profile_source)

    def score(self, vm, item):
        with self._lock:
            profile = self._profiles.get(vm, {})
            return sum(profile.get(gpa, 0) for gpa in range(item.gpa, item.gpa + item.length, 4096))

    def cancel(self, vm):
        with self._vm_lock(vm):
            with self._lock:
                window = self._windows.get(vm)
                executions = tuple(window['executions']) if window else ()
            for execution in executions:
                self.finish(vm, execution, cancelled=True)

    def check(self):
        pass

    def close(self):
        with self._lock:
            vms = tuple(self._windows)
        for vm in vms:
            self.cancel(vm)
        with self._lock:
            self._history.clear()
            self._profiles.clear()
            self._key_history.clear()
            self._key_profiles.clear()
            self._template_key_history.clear()
            self._template_key_profiles.clear()
            self._last_window.clear()
            self._prefetch_plans.clear()
            self.backend.close()


class BackgroundAccessHistory:
    """Bounded observations overlap execution; tool calls never wait for scans.

A window completed before arming finishes is discarded. Such a sample cannot
represent the tool's accesses. Keep the previous valid profile instead.
"""
    def __init__(self, tracker, emit, *, post_restore_only=False):
        from concurrent.futures import ThreadPoolExecutor
        self.tracker, self.emit = tracker, emit
        self._lock = RLock()
        self._windows = {}
        self._busy = 0
        self._limit = tracker.spec.access_max_windows
        self._closed = False
        self._coverage = Counter()
        # Native fault history bootstraps the first restore. In that mode
        # spend page-idle work only on the first valid post-restore window.
        self._pending = WeakKeyDictionary() if post_restore_only else None
        self._executor = ThreadPoolExecutor(max_workers=self._limit, thread_name_prefix='snapshot-observe')

    def begin(self, vm, execution_id, cgroup, profile_key=None):
        from threading import Event
        if not self.tracker.enabled(vm):
            return
        with self._lock:
            if self._closed:
                return
            self._coverage['runtime_restores_seen' if vm.role == 'runtime' else 'tool_calls_seen'] += 1
            window = self._windows.get(vm)
            if window:
                window['executions'].add(execution_id)
                if profile_key is not None:
                    window['profile_keys'].add(profile_key)
                return
            self._coverage['windows_seen'] += 1
            if self._pending is not None and self._pending.get(vm) != vm._generation:
                self._coverage['outside_restore_window'] += 1
                return
            if self._busy >= self._limit:
                self._coverage['capacity_skipped'] += 1
                self.emit(dict(event='snapshot_tool_access_skipped', sandbox_id=vm.sandbox_id,
                               reason='background_capacity'))
                return
            window = dict(executions={execution_id}, done=Event(), generation=vm._generation,
                          sandbox_id=vm.sandbox_id, cancelled=False,
                          profile_keys={profile_key} if profile_key is not None else set())
            self._windows[vm] = window
            self._busy += 1
            self._executor.submit(self._observe, vm, execution_id, cgroup, profile_key, window)

    def _observe(self, vm, execution_id, cgroup, profile_key, window):
        begun = False
        try:
            if window['done'].is_set():
                with self._lock:
                    self._coverage['discarded'] += 1
                self.emit(dict(event='snapshot_tool_access_skipped', sandbox_id=window['sandbox_id'],
                               reason='tool_finished_before_sample_ready'))
                return
            sampled = self.tracker.begin(vm, execution_id, cgroup, profile_key)
            begun = True
            if not sampled:
                self.tracker.finish(vm, execution_id)
                begun = False
                with self._lock:
                    self._coverage['interval_skipped'] += 1
                return
            if window['done'].is_set():
                window['cancelled'] = True
                self.emit(dict(event='snapshot_tool_access_skipped', sandbox_id=window['sandbox_id'],
                               reason='tool_finished_before_sample_ready'))
            completed = window['done'].wait(getattr(self.tracker.spec, 'access_window_seconds', .1))
            stale = (vm._generation != window['generation'] or
                     vm.sandbox_id != window['sandbox_id'] or not vm.resident)
            with self._lock:
                profile_keys = set(window['profile_keys'])
            valid = self.tracker.finish(vm, execution_id,
                cancelled=window['cancelled'] or stale, profile_keys=profile_keys)
            begun = False
            with self._lock:
                self._coverage['sampled' if valid else 'discarded'] += 1
                if (valid and self._pending is not None
                        and self._pending.get(vm) == window['generation']):
                    del self._pending[vm]
                if not completed:
                    self._coverage['time_bounded'] += 1
        except Exception as exc:
            with self._lock:
                self._coverage['failed'] += 1
            self.emit(dict(event='snapshot_tool_access_skipped', sandbox_id=window['sandbox_id'],
                           reason='observation_failed_or_stale', error=str(exc)))
        finally:
            if begun:
                self.tracker.cancel(vm)
            with self._lock:
                if self._windows.get(vm) is window:
                    del self._windows[vm]
                self._busy -= 1
                self.emit(dict(event='snapshot_access_coverage', **self._coverage))

    def finish(self, vm, execution_id, *, cancelled=False):
        with self._lock:
            window = self._windows.get(vm)
            if not window:
                return
            window['executions'].discard(execution_id)
            window['cancelled'] |= cancelled
            if not window['executions']:
                window['done'].set()

    def cancel(self, vm):
        with self._lock:
            window = self._windows.get(vm)
            if window:
                window['cancelled'] = True
                window['done'].set()

    def latest_profile_key(self, vm):
        return self.tracker.latest_profile_key(vm)

    def profile(self, vm, profile_key=None):
        return self.tracker.profile(vm, profile_key)

    def profile_source(self, vm, profile_key=None):
        return self.tracker.profile_source(vm, profile_key)

    def register_prefetch(self, vm, pages, *, predicted_pages=None,
                          profile_key=None, profile_source='vm_history'):
        self.tracker.register_prefetch(vm, pages, predicted_pages=predicted_pages,
                                       profile_key=profile_key,
                                       profile_source=profile_source)
        if self._pending is not None and self.tracker.enabled(vm):
            with self._lock:
                self._pending[vm] = vm._generation

    def check(self):
        self.tracker.check()

    def close(self):
        with self._lock:
            self._closed = True
            for vm in list(self._windows):
                self.cancel(vm)
        self._executor.shutdown(wait=True)
        self.tracker.close()
