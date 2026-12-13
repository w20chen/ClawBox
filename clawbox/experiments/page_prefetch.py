"""GPU phase and checkpoint driven preparation of shared snapshot pages.

Candidates come only from the current immutable RAM lineage. A short batch
collects COLD snapshots that are about to be restored, resolves each GPA to its
newest owning layer, and reads physical ranges in descending shared-benefit per
new byte. Linux still owns page-cache residency and replacement.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
from threading import Condition, Event, Lock
import time
from typing import Any, Callable, Mapping

MIB = 1024 * 1024
PAGE = 4096


@dataclass(frozen=True, slots=True)
class FileRange:
    path: Path
    offset: int
    length: int
    layer_index: int
    gpa: int = 0
    physical_id: tuple[int, int] | None = None


@dataclass(slots=True)
class _BatchMember:
    token: int
    ranges: tuple[FileRange, ...]
    metrics: dict[str, int]
    cancel: Event
    result: dict[str, Any] | None = None


@dataclass(slots=True)
class _Batch:
    batch_id: int
    deadline: float
    members: list[_BatchMember] = field(default_factory=list)
    sealed: bool = False
    leader: int | None = None
    done: bool = False
    error: BaseException | None = None


def _layer_path(snapshot: Path, layer: Mapping[str, Any]) -> Path:
    external = layer.get("external_path")
    if isinstance(external, str) and external:
        return Path(external)
    return Path(str(snapshot) + ".layers") / str(layer["name"])


def _uncovered(start: int, stop: int, covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    result = []
    cursor = start
    for left, right in covered:
        if right <= cursor:
            continue
        if left >= stop:
            break
        if left > cursor:
            result.append((cursor, min(left, stop)))
        cursor = max(cursor, right)
        if cursor >= stop:
            break
    if cursor < stop:
        result.append((cursor, stop))
    return result


def _cover(covered: list[tuple[int, int]], start: int, stop: int) -> None:
    merged: list[list[int]] = []
    for left, right in sorted((*covered, (start, stop))):
        if not merged or left > merged[-1][1]:
            merged.append([left, right])
        else:
            merged[-1][1] = max(merged[-1][1], right)
    covered[:] = [(left, right) for left, right in merged]


def authoritative_ranges(snapshot: Path, document: dict, cancel: Event | None = None):
    """Resolve overlapping layers once before looking up candidate GPAs."""
    sidecar = Path(str(snapshot) + ".lineage.json")
    logical = document.get("logical_bytes")
    layers = document.get("layers")
    if (document.get("schema_version") not in {1, 2}
            or type(logical) is not int or logical <= 0
            or not isinstance(layers, list) or not layers):
        raise RuntimeError(f"invalid native RAM lineage for page preparation: {sidecar}")

    intervals = []
    boundaries = set()
    identities = {}
    listed_bytes = 0
    for layer_index in range(len(layers) - 1, -1, -1):
        layer = layers[layer_index]
        if not isinstance(layer, Mapping):
            raise RuntimeError(f"invalid lineage layer in {sidecar}")
        path = _layer_path(snapshot, layer)
        if path not in identities:
            stat = path.stat()
            if path.is_symlink() or stat.st_size != logical:
                raise RuntimeError(f"missing or truncated lineage layer for page preparation: {path}")
            identities[path] = (stat.st_dev, stat.st_ino)
        for item in layer.get("ranges") or []:
            if cancel is not None and cancel.is_set():
                return (), None
            if not isinstance(item, Mapping):
                raise RuntimeError(f"invalid lineage range in {sidecar}")
            gpa, offset, length = item.get("gpa"), item.get("offset"), item.get("length")
            if (type(gpa) is not int or type(offset) is not int or type(length) is not int
                    or gpa < 0 or offset < 0 or length <= 0
                    or gpa % PAGE or offset % PAGE or length % PAGE
                    # GPA is a guest-physical address, not an offset into the
                    # sparse backing file.  Real Cube snapshots commonly map
                    # a 3 GiB file into guest addresses from 1 GiB through
                    # beyond 4 GiB.  Only the file range is bounded by the
                    # backing file's logical length.
                    or offset + length > logical):
                raise RuntimeError(f"invalid or unaligned lineage range in {sidecar}")
            listed_bytes += length
            intervals.append((gpa, gpa + length, layer_index, path, offset))
            boundaries.update((gpa, gpa + length))

    # Sweep ownership once, O(ranges log ranges). Repeatedly rebuilding an
    # interval union is quadratic for the fragmented dirty layers seen at scale.
    intervals.sort(key=lambda r: r[0])
    points = sorted(boundaries)
    active = []
    cursor = 0
    authoritative: list[FileRange] = []
    for left, right in zip(points, points[1:]):
        if cancel is not None and cancel.is_set():
            return (), None
        while cursor < len(intervals) and intervals[cursor][0] <= left:
            start, end, layer_index, path, offset = intervals[cursor]
            heapq.heappush(active, (-layer_index, start, cursor, end))
            cursor += 1
        while active and active[0][3] <= left:
            heapq.heappop(active)
        if not active:
            continue
        start, end, layer_index, path, offset = intervals[active[0][2]]
        physical_offset = offset + left - start
        if (authoritative and authoritative[-1].path == path
                and authoritative[-1].gpa + authoritative[-1].length == left
                and authoritative[-1].offset + authoritative[-1].length == physical_offset
                and authoritative[-1].layer_index == layer_index):
            previous = authoritative[-1]
            authoritative[-1] = FileRange(path, previous.offset,
                previous.length + right - left, layer_index, previous.gpa, identities[path])
        else:
            authoritative.append(FileRange(path, physical_offset, right-left,
                layer_index, left, identities[path]))

    return authoritative, listed_bytes


def resolve_lineage_ranges(
    snapshot: Path, *, chunk_bytes: int, cancel: Event | None = None,
    candidate_gpas=None,
) -> tuple[tuple[FileRange, ...], dict[str, int]]:
    """Return only authoritative physical chunks from the current lineage."""
    if chunk_bytes < PAGE or chunk_bytes % PAGE:
        raise ValueError("snapshot page candidate chunk must be 4 KiB aligned")
    document = json.loads(Path(str(snapshot) + ".lineage.json").read_text(encoding="utf-8"))
    authoritative, listed_bytes = authoritative_ranges(snapshot, document, cancel)
    if listed_bytes is None:
        return (), {"candidate_resolution_cancelled": True}
    # Resolve current ownership first, then intersect the small observed set.
    # Never enumerate every page of a multi-GiB VM to prepare a few MiB.
    eligible = authoritative
    if candidate_gpas is not None:
        addresses = sorted(set(candidate_gpas))
        if any(type(gpa) is not int or gpa < 0 or gpa % chunk_bytes for gpa in addresses):
            raise ValueError('candidate GPAs must be nonnegative chunk-aligned integers')
        eligible = []
        for item in authoritative:
            first = bisect_right(addresses, item.gpa - chunk_bytes)
            last = bisect_left(addresses, item.gpa + item.length)
            for index in range(first, last):
                if cancel is not None and cancel.is_set():
                    return (), {"candidate_resolution_cancelled": True}
                start = max(item.gpa, addresses[index])
                end = min(item.gpa + item.length, addresses[index] + chunk_bytes)
                eligible.append(FileRange(item.path, item.offset + start - item.gpa,
                    end-start, item.layer_index, start, item.physical_id))
    chunks: dict[tuple[int, int, int, int, int], FileRange] = {}
    for item in eligible:
        position = item.offset
        stop = item.offset + item.length
        while position < stop:
            if cancel is not None and cancel.is_set():
                return (), {"candidate_resolution_cancelled": True}
            boundary = ((position // chunk_bytes) + 1) * chunk_bytes
            length = min(stop, boundary) - position
            candidate = FileRange(item.path, position, length, item.layer_index,
                                  item.gpa + position - item.offset, item.physical_id)
            chunks.setdefault((*item.physical_id, position, length, candidate.gpa), candidate)
            position += length
    return tuple(chunks.values()), {
        "lineage_listed_bytes": listed_bytes,
        "authoritative_bytes": sum(item.length for item in authoritative),
        "stale_version_bytes_excluded": listed_bytes - sum(item.length for item in authoritative),
        "authoritative_fragment_count": len(authoritative),
        "physical_candidate_count": len(chunks),
        "physical_candidate_bytes": sum(item.length for item in chunks.values()),
        "profile_filtered_candidates": candidate_gpas is not None,
    }


def _physical_key(item: FileRange) -> tuple[int, int, int, int]:
    if item.physical_id is not None:
        return *item.physical_id, item.offset, item.length
    stat = item.path.stat()
    return stat.st_dev, stat.st_ino, item.offset, item.length


def _stable_order(key: tuple[int, int, int, int]) -> bytes:
    return hashlib.blake2b(":".join(map(str, key)).encode(), digest_size=16).digest()


def _pread(fd: int, amount: int, offset: int) -> bytes:
    if hasattr(os, "pread"):
        return os.pread(fd, amount, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, amount)


def merge_prefetch_ranges(ranges: list[FileRange], *, max_bytes: int):
    """Merge already-selected neighbors without reading any extra bytes.

    Keep the earliest member's priority. Never cross a hole, a generation's
    ownership boundary, or a discontinuity in either GPA or file offset.
    """
    groups = []
    for rank, item in sorted(enumerate(ranges), key=lambda pair: (
            str(pair[1].path), pair[1].layer_index, pair[1].offset, pair[1].gpa)):
        if groups:
            previous, members, priority = groups[-1]
            if (previous.path == item.path and previous.physical_id == item.physical_id
                    and previous.layer_index == item.layer_index
                    and previous.offset + previous.length == item.offset
                    and previous.gpa + previous.length == item.gpa
                    and previous.length + item.length <= max_bytes):
                groups[-1] = (FileRange(previous.path, previous.offset,
                    previous.length + item.length, previous.layer_index,
                    previous.gpa, previous.physical_id), members + (item,), min(priority, rank))
                continue
        groups.append((item, (item,), rank))
    return [(item, members) for item, members, _ in sorted(groups, key=lambda group: group[2])]


def select_shared_ranges(
    members: Mapping[int, tuple[FileRange, ...]], *, byte_budget: int,
    max_ranges: int,
) -> tuple[list[tuple[FileRange, tuple[int, ...]]], dict[int, dict[str, int]]]:
    """Select a task-neutral physical working set for a waiter batch."""
    candidates: dict[tuple[int, int, int, int], FileRange] = {}
    waiters: dict[tuple[int, int, int, int], set[int]] = {}
    for token, ranges in members.items():
        for item in ranges:
            key = _physical_key(item)
            candidates.setdefault(key, item)
            waiters.setdefault(key, set()).add(token)
    usage = {token: 0 for token in members}
    counts = {token: 0 for token in members}
    selected: list[tuple[FileRange, tuple[int, ...]]] = []
    ordered = sorted(
        candidates,
        key=lambda key: (-len(waiters[key]) / key[3], _stable_order(key)),
    )
    for key in ordered:
        item = candidates[key]
        beneficiaries = tuple(sorted(
            token for token in waiters[key]
            if usage[token] + item.length <= byte_budget and counts[token] < max_ranges
        ))
        if not beneficiaries:
            continue
        selected.append((item, beneficiaries))
        for token in beneficiaries:
            usage[token] += item.length
            counts[token] += 1
        if all(usage[token] >= byte_budget or counts[token] >= max_ranges for token in members):
            break
    maximum = max((len(tokens) for _item, tokens in selected), default=0)
    return selected, {
        token: {
            "selected_bytes": usage[token],
            "selected_range_count": counts[token],
            "max_selected_shared_waiters": maximum,
        }
        for token in members
    }


class SnapshotPreparationSession:
    """Latch accepted phase boundaries until checkpoint commit or demand.

    No lifecycle operation runs here. Submissions are nonblocking, and the
    lifecycle rechecks generation/state under its snapshot lock in the worker.
    """

    def __init__(self, controller, *, session_id, case_id, runtime, tool):
        self.controller = controller
        self.session_id, self.case_id = session_id, case_id
        self.lifecycles = {"runtime": runtime, "tool": tool}
        self._lock = Lock()
        self._waits: dict[str, dict[str, Any]] = {}
        self._closed = False
        for role, lifecycle in self.lifecycles.items():
            setter = getattr(lifecycle, "set_snapshot_cold_ready", None)
            if setter is not None:
                setter(lambda generation, role=role: self.cold_ready(role, generation))

    def begin(self, request_id: str) -> None:
        with self._lock:
            if not self._closed:
                self._waits.setdefault(request_id, {"signals": {}, "blocked": set(), "submitted": set()})

    def observe(self, request_id: str, signal: Mapping[str, Any]) -> None:
        spec = self.controller.spec
        age = signal.get("signal_age_seconds", 0.0)
        if type(age) not in (int, float) or not 0 <= age <= spec.signal_max_age_seconds:
            return
        with self._lock:
            wait = self._waits.get(request_id)
            if wait is None:
                return
            for role in self.lifecycles:
                trigger = (spec.trigger_event if spec.mode == "gpu_event"
                           else getattr(spec, f"{role}_trigger_event"))
                if signal.get("event") == trigger and role not in wait["blocked"]:
                    wait["signals"][role] = dict(signal)
                    self._submit_locked(request_id, wait, role, "gpu_event")

    def checkpoint_ready(self) -> None:
        if self.controller.spec.mode != "state_driven":
            return
        with self._lock:
            for request_id, wait in self._waits.items():
                for role in wait["signals"]:
                    self._submit_locked(request_id, wait, role, "checkpoint_committed")

    def cold_ready(self, role: str, generation: int) -> None:
        """Retry a latched state boundary when spill publishes the COLD path."""
        if self.controller.spec.mode != "state_driven":
            return
        with self._lock:
            if self._closed:
                return
            for request_id, wait in self._waits.items():
                if role in wait["signals"] and role not in wait["blocked"]:
                    self._submit_locked(
                        request_id, wait, role, "cold_snapshot_ready",
                        generation=generation,
                    )

    def _submit_locked(self, request_id, wait, role, reason, generation=None):
        vm = self.lifecycles[role]
        current = (
            getattr(vm, "preparation_cold_generation", None)
            if self.controller.spec.mode == "state_driven"
            else vm.preparation_generation
        )
        if generation is not None and current != generation:
            return
        generation = current
        if generation is None or role in wait["blocked"] or (role, generation) in wait["submitted"]:
            return
        signal = dict(wait["signals"][role])
        # A latched boundary is not an ETA. It remains valid until this actual
        # model wait ends, even if committing the checkpoint took several seconds.
        signal.update(signal_age_seconds=0.0, preparation_reason=reason,
                      expected_generation=generation)
        if self.controller.submit(vm, session_id=self.session_id, case_id=self.case_id,
                                  role=role, request_id=request_id, signal=signal):
            wait["submitted"].add((role, generation))

    def cancel(self, request_id: str, role: str | None = None) -> None:
        with self._lock:
            wait = self._waits.get(request_id)
            for name, vm in self.lifecycles.items():
                if role is None or role == name:
                    if wait is not None:
                        wait["blocked"].add(name)
                    self.controller.cancel(vm, request_id)

    def finish(self, request_id: str) -> None:
        self.cancel(request_id)
        with self._lock:
            self._waits.pop(request_id, None)

    def tool_demand(self) -> None:
        with self._lock:
            for request_id, wait in self._waits.items():
                wait["blocked"].add("tool")
                self.controller.cancel(self.lifecycles["tool"], request_id)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for request_id in self._waits:
                for vm in self.lifecycles.values():
                    self.controller.cancel(vm, request_id)
            self._waits.clear()
        for vm in self.lifecycles.values():
            setter = getattr(vm, "set_snapshot_cold_ready", None)
            if setter is not None:
                setter(None)


class SnapshotPagePrefetchController:
    """Arm-wide bounded executor for shared-lineage page preparation."""

    def __init__(self, spec: Any, *, emit: Callable[[Mapping[str, Any]], None],
                 cache: Any = None, storage_root=None, pool=None, warm_node=None,
                 access_backend=None) -> None:
        self.spec = spec
        self.emit = emit
        self.cache = cache
        self.keeper = None
        self._shared_node = warm_node
        self._shared_pool = pool
        self.working_set = None
        if spec.candidate_source == "restore_resident":
            from .snapshot_working_set import RestoreWorkingSet
            self.working_set = RestoreWorkingSet(spec, emit)
        if spec.candidate_source == 'tool_access':
            from .tool_access import ToolAccessHistory, LinuxAccessBackend
            if access_backend is None:
                if storage_root is None:
                    raise ValueError('tool_access needs the native Cube storage root')
                access_backend = LinuxAccessBackend(Path(storage_root) / 'xfs')
            self.working_set = ToolAccessHistory(spec, emit, backend=access_backend)
            if spec.backend == 'page_cache' and pool is not None:
                from types import SimpleNamespace
                try:
                    pool.enable_physical_shared_cache(SimpleNamespace(used=0), warm_node,
                        spec.shared_node_limit_mib * MIB)
                except BaseException:
                    self.working_set.close()
                    raise
        if spec.backend == 'pinned_page_cache':
            from .pinned_cache import PinnedPageCache
            try:
                self.keeper = PinnedPageCache(spec.warm_cache_mib * MIB, warm_node, pool,
                    max_mappings=spec.warm_cache_max_mappings)
                pool.enable_physical_shared_cache(self.keeper, warm_node,
                    spec.shared_node_limit_mib * MIB)
            except BaseException:
                if self.keeper is not None:
                    self.keeper.close()
                if self.working_set is not None:
                    self.working_set.close()
                raise
        self._executor = ThreadPoolExecutor(
            max_workers=spec.io_workers, thread_name_prefix="snapshot-page-prefetch",
        )
        self._lock = Lock()
        self._budget = Condition(self._lock)
        self._pending: dict[tuple[int, str], tuple[Event, Future[Any] | None]] = {}
        self._reserved_bytes = 0
        self._inflight_bytes = 0
        self._expansions: dict[tuple[int, str], int] = {}
        self._closed = False
        self._closed_event = Event()
        self._error: BaseException | None = None
        self._rate_lock = Lock()
        self._next_io_time = time.monotonic()
        self._batch_lock = Lock()
        self._batch_ready = Condition(self._batch_lock)
        self._open_batch: _Batch | None = None
        self._next_batch_id = 1
        self._next_member_token = 1

    def submit(
        self, lifecycle: Any, *, session_id: str, case_id: str, role: str,
        request_id: str, signal: Mapping[str, Any],
    ) -> bool:
        age = signal.get("signal_age_seconds", 0.0)
        if type(age) not in (int, float) or not math.isfinite(age) or not 0 <= age <= self.spec.signal_max_age_seconds:
            return False
        key = (id(lifecycle), request_id)
        cancel = Event()
        with self._lock:
            if self._closed or key in self._pending:
                return False
            self._pending[key] = (cancel, None)
            future = self._executor.submit(
                self._run, key, lifecycle, cancel,
                {
                    "session_id": session_id, "case_id": case_id, "role": role,
                    "request_id": request_id, "signal": signal.get("event"),
                    "signal_sequence": signal.get("signal_sequence"),
                    "signal_age_seconds": float(age), "queued_unix_s": time.time(),
                    "queued_monotonic_s": time.monotonic(),
                    "preparation_reason": signal.get("preparation_reason", "gpu_event"),
                    "expected_generation": signal.get("expected_generation"),
                },
            )
            self._pending[key] = (cancel, future)
        return True

    def cancel(self, lifecycle: Any, request_id: str) -> bool:
        with self._lock:
            pending = self._pending.get((id(lifecycle), request_id))
            if pending is None:
                self._expansions.pop((id(lifecycle), request_id), None)
                return False
            pending[0].set()
        with self._batch_ready:
            self._batch_ready.notify_all()
        return True

    def reserve_expansion(self, lifecycle: Any, request_id: str, amount: int) -> bool:
        """Conservative expanded-file allowance held until demand or wait end.

        This does not pin or cap Linux page cache. Admission never waits while
        holding a snapshot lock: insufficient allowance skips speculative work.
        """
        key = (id(lifecycle), request_id)
        with self._lock:
            if sum(self._expansions.values()) + amount > self.spec.expansion_budget_mib * MIB:
                return False
            self._expansions[key] = amount
            return True

    def _reserve_working_set(self, amount: int, cancel: Event) -> bool:
        with self._budget:
            while (not self._closed and not cancel.is_set()
                   and self._reserved_bytes + amount > self.spec.prefetch_budget_mib * MIB):
                self._budget.wait(timeout=0.05)
            if self._closed or cancel.is_set():
                return False
            self._reserved_bytes += amount
            return True

    def _release_working_set(self, amount: int) -> None:
        with self._budget:
            self._reserved_bytes -= amount
            self._budget.notify_all()

    def _reserve_io(self, amount: int) -> bool:
        with self._budget:
            while (not self._closed
                   and self._inflight_bytes + amount > self.spec.max_inflight_mib * MIB):
                self._budget.wait(timeout=0.05)
            if self._closed:
                return False
            self._inflight_bytes += amount
            return True

    def _release_io(self, amount: int) -> None:
        with self._budget:
            self._inflight_bytes -= amount
            self._budget.notify_all()

    def _run(
        self, key: tuple[int, str], lifecycle: Any, cancel: Event,
        context: dict[str, Any],
    ) -> None:
        reservation = self.spec.per_vm_prefetch_mib * MIB
        started_mono = time.monotonic()
        started_cpu = time.thread_time()
        event: dict[str, Any] = {
            "event": "snapshot_page_prepare", **context,
            "candidate_source": self.spec.candidate_source,
            "started_unix_s": time.time(), "started_monotonic_s": started_mono,
        }
        reserved = False
        try:
            reserved = self._reserve_working_set(reservation, cancel)
            if not reserved:
                event.update(status="cancelled", reason="cancelled_before_budget")
                return
            event.update(lifecycle.prepare_snapshot_pages(
                controller=self, cancel=cancel, context=context,
            ))
            event.setdefault("status", "ok")
        except BaseException as exc:
            event.update(status="error", error_type=type(exc).__name__, error=str(exc))
            with self._lock:
                if self._error is None:
                    self._error = exc
        finally:
            if reserved:
                self._release_working_set(reservation)
            event.update(
                completed_unix_s=time.time(), completed_monotonic_s=time.monotonic(),
                service_seconds=time.monotonic() - started_mono,
                thread_cpu_seconds=time.thread_time() - started_cpu,
            )
            try:
                self.emit(event)
            finally:
                with self._lock:
                    self._pending.pop(key, None)
                    if cancel.is_set() or event.get("status") in {"error", "skipped"}:
                        self._expansions.pop(key, None)

    def _join_batch(
        self, ranges: tuple[FileRange, ...], metrics: dict[str, int], cancel: Event,
    ) -> tuple[_Batch, _BatchMember, bool]:
        with self._batch_ready:
            now = time.monotonic()
            if self._open_batch is None or self._open_batch.sealed:
                self._open_batch = _Batch(
                    self._next_batch_id,
                    now + self.spec.batch_window_milliseconds / 1000,
                )
                self._next_batch_id += 1
            batch = self._open_batch
            member = _BatchMember(self._next_member_token, ranges, metrics, cancel)
            self._next_member_token += 1
            batch.members.append(member)
            if len(batch.members) >= self.spec.io_workers:
                batch.sealed = True
                batch.leader = member.token
                self._open_batch = None
                self._batch_ready.notify_all()
            while not batch.sealed:
                remaining = batch.deadline - time.monotonic()
                if remaining <= 0:
                    batch.sealed = True
                    batch.leader = member.token
                    self._open_batch = None
                    self._batch_ready.notify_all()
                    break
                self._batch_ready.wait(timeout=remaining)
            return batch, member, batch.leader == member.token

    def prefetch_snapshot(self, snapshot: Path, role: str, cancel: Event, *, vm=None) -> dict[str, Any]:
        del role  # Deliberately independent of task and VM role.
        filter_profile = (self.spec.prefetch_merge_kib is not None
                          or self.spec.candidate_source == 'tool_access')
        profile = (self.working_set.profile(vm) if self.working_set is not None
                   and filter_profile else {})
        if self.working_set is not None and filter_profile and not profile:
            return dict(status='skipped', reason='working_set_unobserved',
                        selected_bytes=0, read_bytes=0, selected_range_count=0,
                        prepared_io_range_count=0, working_set_bootstrap=True,
                        cancelled_for_demand=cancel.is_set(),
                        working_set_scope='vm_lifecycle',
                        prefetch_merge_kib=self.spec.prefetch_merge_kib)
        ranges, metrics = resolve_lineage_ranges(
            snapshot, chunk_bytes=self.spec.candidate_chunk_kib * 1024, cancel=cancel,
            candidate_gpas=[gpa for gpa, score in profile.items() if score > 0] if profile else None,
        )
        if cancel.is_set():
            return {**metrics, "selected_bytes": 0, "read_bytes": 0, "cancelled_for_demand": True}
        if self.cache is not None or self.working_set is not None:
            return self._prepare_blocks(snapshot, ranges, metrics, cancel, vm)
        batch, member, leader = self._join_batch(ranges, metrics, cancel)
        if leader:
            try:
                self._execute_batch(batch)
            except BaseException as exc:
                with self._batch_ready:
                    batch.error = exc
                    batch.done = True
                    self._batch_ready.notify_all()
                raise
        else:
            with self._batch_ready:
                while not batch.done and not cancel.is_set() and not self._closed:
                    self._batch_ready.wait(timeout=0.01)
                if not batch.done and cancel.is_set():
                    return {
                        **metrics, "batch_id": batch.batch_id,
                        "batch_waiter_count": len(batch.members),
                        "selected_bytes": 0, "selected_range_count": 0,
                        "read_bytes": 0, "physical_read_bytes": 0,
                        "cancelled_for_demand": True,
                    }
        if batch.error is not None:
            raise batch.error
        assert member.result is not None
        return member.result

    def _prepare_blocks(self, snapshot, ranges, metrics, cancel, vm):
        scores = {item: self.working_set.score(vm, item) for item in ranges} if self.working_set else {}
        ordered = sorted(ranges, key=lambda item: (
            -scores.get(item, 0), _stable_order(_physical_key(item)), item.gpa))
        selected_bytes = read_bytes = hit_bytes = learned_bytes = 0
        entries = []
        count = read_ranges = 0

        def read(item):
            nonlocal read_bytes
            if not self._throttle(item.length, cancelled=cancel.is_set) or not self._reserve_io(item.length):
                return None
            try:
                fd = os.open(item.path, os.O_RDONLY)
                try:
                    data = _pread(fd, item.length, item.offset)
                finally:
                    os.close(fd)
                if len(data) != item.length:
                    raise RuntimeError(f"short snapshot preparation read: {item.path}")
                read_bytes += len(data)
                return data
            finally:
                self._release_io(item.length)

        merge_kib = self.spec.prefetch_merge_kib
        if merge_kib is not None:
            chosen, chosen_bytes = [], 0
            for item in ordered:
                if cancel.is_set() or self._closed or len(chosen) >= self.spec.max_ranges_per_vm:
                    break
                if chosen_bytes + item.length <= self.spec.per_vm_prefetch_mib * MIB:
                    chosen.append(item)
                    chosen_bytes += item.length
            batches = merge_prefetch_ranges(chosen, max_bytes=merge_kib * 1024)
        else:
            batches = ((item, (item,)) for item in ordered)

        for item, members in batches:
            if cancel.is_set() or self._closed or count >= self.spec.max_ranges_per_vm:
                break
            if selected_bytes + item.length > self.spec.per_vm_prefetch_mib * MIB:
                continue
            if self.keeper is not None:
                if not self._throttle(item.length, cancelled=cancel.is_set):
                    break
                if not self._reserve_io(item.length):
                    break
                try:
                    held = self.keeper.hold(item)
                finally:
                    self._release_io(item.length)
                if held is None:
                    continue
                hit_bytes += item.length if held['hit'] else 0
                # This is newly resident cache data, not a physical SSD I/O count.
                read_bytes += item.length - held['resident_before_bytes']
            elif self.cache is not None:
                entry, hit = self.cache.add(snapshot, item, read)
                if entry is None:
                    continue
                entries.append(entry)
                hit_bytes += item.length if hit else 0
            elif self.spec.candidate_source == 'tool_access':
                # Matched unpinned control: same selected bytes, placement and
                # preparation, but Linux can reclaim them immediately afterward.
                from .pinned_cache import FileMapping
                if (self._shared_pool is not None and not self._shared_pool.physical_cache_fits()
                        or not self._throttle(item.length, cancelled=cancel.is_set)
                        or not self._reserve_io(item.length)):
                    break
                try:
                    mapping = FileMapping(item.path, item.offset, item.length, self._shared_node)
                    try:
                        read_bytes += item.length - mapping.resident_before
                    finally:
                        mapping.close(discard=False)
                finally:
                    self._release_io(item.length)
            elif read(item) is None:
                break
            selected_bytes += item.length
            learned_bytes += sum(member.length for member in members if scores.get(member, 0))
            count += len(members)
            read_ranges += 1
        if self.cache is not None:
            self.cache.publish(snapshot, entries)
        return {**metrics, "selected_bytes": selected_bytes, "selected_range_count": count,
                "read_bytes": read_bytes, "cache_reused_bytes": hit_bytes,
                "prepared_io_range_count": read_ranges,
                "prefetch_merge_kib": merge_kib,
                "cache_published_bytes": sum(entry['length'] for entry in entries),
                "learned_selected_bytes": learned_bytes,
                "working_set_scope": "vm_lifecycle" if self.working_set else None,
                "working_set_bootstrap": not metrics.get('profile_filtered_candidates', False) and not any(scores.values()),
                "preparation_io_metric": ('newly_resident_file_cache_bytes'
                    if self.spec.candidate_source == 'tool_access' else 'buffered_read_bytes'),
                "cancelled_for_demand": cancel.is_set(),
                **(self.cache.metrics() if self.cache else {}),
                **(self.keeper.metrics() if self.keeper else {})}

    def tool_begin(self, vm, execution_id, cgroup):
        if self.spec.candidate_source == 'tool_access':
            self.working_set.begin(vm, execution_id, cgroup)

    def tool_end(self, vm, execution_id, *, cancelled=False):
        if self.spec.candidate_source == 'tool_access':
            self.working_set.finish(vm, execution_id, cancelled=cancelled)

    def restored(self, vm, cgroup, snapshot):
        if self.working_set is not None and self.spec.candidate_source != 'tool_access':
            if cgroup is None or snapshot is None:
                raise RuntimeError("restore footprint requires verified cgroup and snapshot path")
            self.working_set.schedule(vm, cgroup, snapshot)

    def release_vm(self, vm):
        if self.working_set is not None:
            self.working_set.cancel(vm)
        if self.cache is not None and vm._cache_snapshot is not None:
            self.cache.release(vm._cache_snapshot)
            vm._cache_snapshot = None

    def _execute_batch(self, batch: _Batch) -> None:
        members_by_token = {member.token: member for member in batch.members}
        active = {
            member.token: member.ranges for member in batch.members
            if not member.cancel.is_set()
        }
        selected, per_member = select_shared_ranges(
            active, byte_budget=self.spec.per_vm_prefetch_mib * MIB,
            max_ranges=self.spec.max_ranges_per_vm,
        )
        read_by_member = {member.token: 0 for member in batch.members}
        ranges_by_member = {member.token: 0 for member in batch.members}
        physical_read_bytes = 0
        physical_read_ranges = 0
        for item, beneficiaries in selected:
            current = tuple(
                token for token in beneficiaries
                if not members_by_token[token].cancel.is_set()
            )
            if not current or self._closed:
                continue
            fd = os.open(item.path, os.O_RDONLY)
            try:
                if hasattr(os, "posix_fadvise"):
                    os.posix_fadvise(
                        fd, item.offset, item.length,
                        getattr(os, "POSIX_FADV_WILLNEED", 3),
                    )
                position = item.offset
                stop = item.offset + item.length
                completed = 0
                while position < stop and not self._closed:
                    if not any(not members_by_token[token].cancel.is_set() for token in current):
                        break
                    amount = min(MIB, stop - position)
                    cancelled = lambda: all(members_by_token[token].cancel.is_set() for token in current)
                    if not self._throttle(amount, cancelled=cancelled) or not self._reserve_io(amount):
                        break
                    try:
                        data = _pread(fd, amount, position)
                    finally:
                        self._release_io(amount)
                    if len(data) != amount:
                        raise RuntimeError(
                            f"short snapshot page preparation read from {item.path}: "
                            f"expected {amount}, got {len(data)}"
                        )
                    physical_read_bytes += len(data)
                    completed += len(data)
                    position += len(data)
                if completed:
                    physical_read_ranges += 1
                    for token in current:
                        read_by_member[token] += completed
                        ranges_by_member[token] += 1
            finally:
                os.close(fd)
        for member in batch.members:
            chosen = per_member.get(member.token, {
                "selected_bytes": 0, "selected_range_count": 0,
                "max_selected_shared_waiters": 0,
            })
            member.result = {
                **member.metrics, **chosen, "batch_id": batch.batch_id,
                "batch_waiter_count": len(batch.members),
                "read_bytes": read_by_member[member.token],
                "read_range_count": ranges_by_member[member.token],
                "physical_read_bytes": (
                    physical_read_bytes if member.token == batch.leader else 0
                ),
                "physical_read_range_count": (
                    physical_read_ranges if member.token == batch.leader else 0
                ),
                "batch_leader": member.token == batch.leader,
                "cancelled_for_demand": member.cancel.is_set(),
            }
        with self._batch_ready:
            batch.done = True
            self._batch_ready.notify_all()

    def _throttle(self, amount: int, *, cancelled: Callable[[], bool] = lambda: False) -> bool:
        rate = self.spec.prefetch_bandwidth_mib_s * MIB
        with self._rate_lock:
            now = time.monotonic()
            start = max(now, self._next_io_time)
            self._next_io_time = start + amount / rate
        while not self._closed_event.is_set() and not cancelled():
            delay = start - time.monotonic()
            if delay <= 0:
                return True
            self._closed_event.wait(min(delay, 0.05))
        return False

    def check(self) -> None:
        if self.working_set is not None:
            self.working_set.check()
        with self._lock:
            error = self._error
        if error is not None:
            raise RuntimeError("snapshot page preparation failed") from error

    def metrics(self) -> dict[str, Any]:
        # Cache admission holds its lock while acquiring the I/O budget. Never
        # invert that order from the periodic metrics thread.
        cache_metrics = self.cache.metrics() if self.cache else (self.keeper.metrics() if self.keeper else {})
        with self._lock:
            return {
                "candidate_source": self.spec.candidate_source,
                "pending": len(self._pending), "reserved_bytes": self._reserved_bytes,
                "inflight_bytes": self._inflight_bytes,
                "prepared_expansion_bytes": sum(self._expansions.values()),
                "failed": self._error is not None,
                **cache_metrics,
            }

    def close(self, *, wait: bool, cancel: bool = False) -> None:
        with self._budget:
            self._closed = True
            self._closed_event.set()
            self._expansions.clear()
            if cancel:
                for event, _future in self._pending.values():
                    event.set()
            self._budget.notify_all()
        with self._batch_ready:
            if self._open_batch is not None and not self._open_batch.sealed:
                self._open_batch.sealed = True
                if self._open_batch.members:
                    self._open_batch.leader = self._open_batch.members[-1].token
                self._open_batch = None
            self._batch_ready.notify_all()
        self._executor.shutdown(wait=wait, cancel_futures=cancel)
        if self.working_set is not None:
            self.working_set.close()
        if wait and self.cache is not None:
            self.cache.close()
        if wait and self.keeper is not None:
            self.keeper.close()
