"""One bounded post-restore resident-footprint observation, not page heat tracing."""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
import os
from pathlib import Path
from threading import Condition, Thread
import time
from weakref import WeakKeyDictionary
import numpy as np

from .page_access import discover_virtual_ranges, PAGEMAP_PRESENT


def resident_blocks(ranges, *, chunk_bytes: int, proc_root: Path = Path('/proc')):
    """Count present host PTEs by guest chunk, including private dirty pages.

    Presence is a restore footprint proxy. It does not distinguish speculative
    faults or prove a page was read by a particular guest instruction.
    """
    page = os.sysconf('SC_PAGE_SIZE')
    counts = Counter()
    scanned = 0
    cache_present = cache_shared_present = 0
    # Adjacent GPAs/HVAs can be read in one pagemap operation even when RAM
    # backing changes at every dirty page. Retain the cache/non-cache boundary
    # for actual resident-cache evidence, but not irrelevant file fragmentation.
    scans = []
    for item in sorted(ranges, key=lambda r: (r.pid, r.hva)):
        cached = item.layer_index == -1 and item.layer_tier == 'warm'
        if (scans and scans[-1][0] == item.pid and scans[-1][4] == cached
                and scans[-1][1] + scans[-1][3] == item.hva
                and scans[-1][2] + scans[-1][3] == item.gpa):
            scans[-1][3] += item.length
        else:
            scans.append([item.pid, item.hva, item.gpa, item.length, cached])
    with ExitStack() as files:
        sources = {pid: files.enter_context((proc_root / str(pid) / 'pagemap').open('rb', buffering=0))
                   for pid in {item.pid for item in ranges}}
        for pid, hva, gpa, size, cached in scans:
            source = sources[pid]
            for start in range(0, size, 16 * 1024 * 1024):
                length = min(size - start, 16 * 1024 * 1024)
                raw = os.pread(source.fileno(), length // page * 8, (hva + start) // page * 8)
                if len(raw) != length // page * 8:
                    raise RuntimeError('short pagemap read while learning restore footprint')
                entries = np.frombuffer(raw, dtype=np.uint64)
                scanned += len(raw)
                present = np.flatnonzero(entries >> np.uint64(63))
                blocks, pages = np.unique(
                    (gpa + start + present * page) // chunk_bytes * chunk_bytes,
                    return_counts=True)
                counts.update({int(block): int(count) for block, count in zip(blocks, pages)})
                if cached:
                    cache_present += len(present)
                    cache_shared_present += int(np.count_nonzero(entries[present] & np.uint64(1 << 61)))
    return counts, scanned, dict(cache_range_present_pages=cache_present,
                                cache_file_present_pages=cache_shared_present)


class RestoreWorkingSet:
    def __init__(self, spec, emit):
        self.spec, self.emit = spec, emit
        self._condition = Condition()
        self._pending = {}
        # GPA reuse is meaningful across generations of the same lifecycle,
        # not across unrelated VMs instantiated from the same template.
        # Weak ownership also discards profiles when a session is released.
        self._profiles = WeakKeyDictionary()
        self._closed = False
        self._error = None
        self._thread = Thread(target=self._run, name='snapshot-footprint', daemon=True)
        self._thread.start()

    def schedule(self, vm, cgroup, snapshot):
        with self._condition:
            self._pending[id(vm)] = (time.monotonic() + self.spec.observe_after_seconds,
                                      vm, vm._generation, Path(cgroup), Path(snapshot))
            self._condition.notify()

    def cancel(self, vm):
        with self._condition:
            self._pending.pop(id(vm), None)

    def score(self, vm, item):
        chunk = self.spec.candidate_chunk_kib * 1024
        with self._condition:
            profile = self._profiles.get(vm, {}) if vm is not None else {}
            return sum(profile.get(gpa, 0) for gpa in range(
                item.gpa // chunk * chunk, item.gpa + item.length, chunk))

    def profile(self, vm):
        with self._condition:
            return dict(self._profiles.get(vm, {})) if vm is not None else {}

    def _run(self):
        while True:
            with self._condition:
                if self._closed:
                    return
                now = time.monotonic()
                due = next((job for job in self._pending.values() if job[0] <= now), None)
                if due is None:
                    self._condition.wait(timeout=0.05)
                    continue
                self._pending.pop(id(due[1]), None)
            deadline, vm, generation, cgroup, snapshot = due
            # Never block a restore/checkpoint or race native unmap/GC.
            if not vm._lock.acquire(blocking=False):
                with self._condition:
                    if id(vm) not in self._pending:
                        self._pending[id(vm)] = due
                    self._condition.wait(timeout=.05)
                continue
            started, cpu = time.monotonic(), time.thread_time()
            try:
                if not vm.resident or vm._generation != generation:
                    continue
                ranges, _ = discover_virtual_ranges(cgroup=cgroup, snapshot=snapshot)
                counts, scanned, cache_presence = resident_blocks(ranges, chunk_bytes=self.spec.candidate_chunk_kib * 1024)
                selected = dict(counts.most_common(self.spec.max_ranges_per_vm * 4))
                with self._condition:
                    self._profiles[vm] = selected
                self.emit(dict(event='snapshot_working_set_observation', role=vm.role,
                               sandbox_id=vm.sandbox_id, generation=generation,
                               metric='post_restore_present_pte', profile_scope='vm_lifecycle',
                               selected_blocks=len(selected),
                               present_pages=sum(counts.values()), pagemap_read_bytes=scanned,
                               **cache_presence,
                               observation_lateness_seconds=max(0., started - deadline),
                               service_seconds=time.monotonic()-started,
                               thread_cpu_seconds=time.thread_time()-cpu))
            except BaseException as exc:
                # Explicitly unsupported copy mapping is an observable miss, not
                # invented access data. Other errors fail the requested policy.
                if isinstance(exc, RuntimeError) and 'no file-backed lineage VMAs' in str(exc):
                    self.emit(dict(event='snapshot_working_set_observation', status='skipped',
                                   reason='copy_restore', sandbox_id=vm.sandbox_id))
                else:
                    self._error = exc
            finally:
                vm._lock.release()

    def check(self):
        if self._error is not None:
            raise RuntimeError('snapshot working-set observation failed') from self._error

    def close(self):
        with self._condition:
            self._closed = True
            self._pending.clear()
            self._condition.notify_all()
        self._thread.join()
        self._profiles.clear()
        self.check()
