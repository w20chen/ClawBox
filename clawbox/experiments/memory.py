from __future__ import annotations

from .control_timing import span

import shutil
import time
import mmap
import os
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Condition, Event, Lock, Thread
from collections.abc import Callable


def cgroup_memory_evidence(root: Path) -> dict:
    """Raw kernel counters; absent optional interfaces are unknown, never zero.

    file includes shmem. RSS and memory.current are not interchangeable, and
    PSI totals are cumulative microseconds, not bytes or utilization samples.
    """
    def scalar(name):
        path = root / name
        if not path.exists():
            return None
        raw = path.read_text().strip()
        return raw if raw == "max" else int(raw)

    def counters(name):
        path = root / name
        if not path.exists():
            return None
        return {key: int(value) for key, value in
                (line.split() for line in path.read_text().splitlines())}

    pressure = root / "memory.pressure"
    psi = None
    if pressure.exists():
        psi = {}
        for line in pressure.read_text().splitlines():
            kind, *values = line.split()
            psi[kind] = {k: int(v) if k == "total" else float(v)
                         for k, v in (item.split("=") for item in values)}
    return {"scope": str(root), "current_bytes": scalar("memory.current"),
            "peak_bytes": scalar("memory.peak"),
            "peak_scope": "cgroup lifetime; not reset by the experiment",
            "max_bytes": scalar("memory.max"), "high_bytes": scalar("memory.high"),
            "swap_current_bytes": scalar("memory.swap.current"),
            "swap_max_bytes": scalar("memory.swap.max"),
            "stat": counters("memory.stat"), "events": counters("memory.events"),
            "pressure": psi}


def read_meminfo(path: Path) -> tuple[int, int]:
    if not path.exists():
        import psutil
        memory = psutil.virtual_memory()
        return int(memory.total), int(memory.available)
    values = _meminfo_values(path)
    return values["MemTotal"], values["MemAvailable"]


def read_vmstat_counter(path: Path, key: str) -> int:
    if not path.exists():
        return 0
    for line in path.read_text(encoding="ascii").splitlines():
        name, _, raw = line.partition(" ")
        if name == key:
            return int(raw.strip())
    return 0


def _meminfo_values(path: Path) -> dict[str, int]:
    """Read host or per-node memory counters in bytes from one sample."""
    values: dict[str, int] = {}
    for line in path.read_text(encoding="ascii").splitlines():
        key, _, rest = line.partition(":")
        if key.startswith("Node "):
            key = key.split()[-1]
        if key in {
            "MemTotal", "MemAvailable", "MemFree", "Inactive(file)", "Dirty", "Writeback",
        }:
            values[key] = int(rest.split()[0]) * 1024
    return values


def _admission_available(values: dict[str, int]) -> int:
    """Credit cold file pages only with complete, nonnegative writeback evidence."""
    inactive = values.get("Inactive(file)", -1)
    dirty = values.get("Dirty", -1)
    writeback = values.get("Writeback", -1)
    if min(inactive, dirty, writeback) < 0:
        return values["MemFree"]
    return values["MemFree"] + max(0, inactive - dirty - writeback)


def read_numa_meminfo(path: Path) -> tuple[int, int]:
    values = _meminfo_values(path)
    if not {"MemTotal", "MemFree"} <= values.keys():
        raise ValueError(f"incomplete NUMA meminfo: {path}")
    return values["MemTotal"], values["MemFree"]


def read_numa_allocation_counters(
    root: Path = Path("/host/sys/devices/system/node"),
) -> dict[str, dict[str, int]] | None:
    """Read kernel NUMA allocation counters without calling them traffic.

    ``node*/numastat`` counts allocation decisions in pages.  In particular,
    ``numa_miss``/``numa_foreign``/``other_node`` are useful diagnostics, but
    they do not measure cache-line or memory-controller interconnect bytes.
    Missing or partially unreadable sysfs data is reported as unavailable.
    """
    if not root.exists():
        fallback = Path("/sys/devices/system/node")
        root = fallback if fallback.exists() else root
    result: dict[str, dict[str, int]] = {}
    try:
        paths = sorted(root.glob("node[0-9]*/numastat"))
    except OSError:
        return None
    for path in paths:
        try:
            values = {}
            for line in path.read_text(encoding="ascii").splitlines():
                name, raw = line.split(None, 1)
                values[name] = int(raw)
        except (OSError, ValueError):
            return None
        result[path.parent.name] = values
    return result or None


def numa_allocation_counter_deltas(
    before: dict[str, dict[str, int]] | None,
    after: dict[str, dict[str, int]] | None,
) -> dict[str, dict[str, int]] | None:
    """Return monotonic per-node page-event deltas, or unavailable."""
    if before is None or after is None or before.keys() != after.keys():
        return None
    result: dict[str, dict[str, int]] = {}
    for node in before:
        if before[node].keys() != after[node].keys():
            return None
        if any(after[node][name] < value for name, value in before[node].items()):
            return None
        result[node] = {
            name: after[node][name] - before[node][name]
            for name in before[node]
        }
    return result


@dataclass(frozen=True, slots=True)
class MemorySummary:
    mem_total_bytes: int
    baseline_used_bytes: int
    mean_used_delta_bytes: float
    peak_used_delta_bytes: int
    memory_time_integral_byte_seconds: float
    minimum_available_bytes: int
    storage_used_delta_bytes: int
    host_oom_kill_events: int
    host_baseline_used_bytes: int | None
    host_mean_used_delta_bytes: float | None
    host_peak_used_delta_bytes: int | None
    host_min_used_delta_bytes: int | None
    host_memory_time_integral_byte_seconds: float | None
    numa_allocation_event_deltas: dict[str, dict[str, int]] | None


class PeriodicCallback:
    """One serial controller loop, independent of resource-evidence collection."""

    def __init__(self, callback, *, interval_s: float, name: str):
        self.callback, self.interval_s, self.name = callback, interval_s, name
        self._stop = Event()
        self._error = None
        self._thread = Thread(target=self._run, name=name, daemon=True)

    def start(self):
        self._thread.start()

    def _run(self):
        try:
            while not self._stop.wait(self.interval_s):
                self.callback()
        except Exception as exc:
            self._error = exc

    def check(self):
        if self._error is not None:
            raise RuntimeError(f'{self.name} failed') from self._error

    def stop(self):
        self._stop.set()
        self._thread.join()
        self.check()


class LatestOnlyReporter:
    """Run auxiliary reporting serially without delaying evidence capture."""

    def __init__(self, callback: Callable[[object], None], *, name: str):
        self.callback = callback
        self.name = name
        self._queue: Queue[object] = Queue(maxsize=1)
        self._stop = Event()
        self._error: BaseException | None = None
        self._metrics_lock = Lock()
        self._submitted = 0
        self._processed = 0
        self._coalesced = 0
        self._total_callback_seconds = 0.0
        self._max_callback_seconds = 0.0
        self._thread = Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def submit(self, value: object) -> None:
        self.check()
        with self._metrics_lock:
            self._submitted += 1
        try:
            self._queue.put_nowait(value)
            return
        except Full:
            pass
        try:
            self._queue.get_nowait()
            self._queue.task_done()
            with self._metrics_lock:
                self._coalesced += 1
        except Empty:
            # The reporter consumed the old value after put_nowait observed a
            # full queue. The new value can now occupy that slot.
            pass
        self._queue.put_nowait(value)

    def _run(self) -> None:
        try:
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    value = self._queue.get(timeout=0.05)
                except Empty:
                    continue
                started = time.monotonic()
                try:
                    self.callback(value)
                finally:
                    elapsed = time.monotonic() - started
                    with self._metrics_lock:
                        self._processed += 1
                        self._total_callback_seconds += elapsed
                        self._max_callback_seconds = max(
                            self._max_callback_seconds, elapsed,
                        )
                    self._queue.task_done()
        except BaseException as exc:
            self._error = exc

    def check(self) -> None:
        if self._error is not None:
            raise RuntimeError(f"{self.name} failed") from self._error

    def metrics(self) -> dict:
        with self._metrics_lock:
            processed = self._processed
            return {
                "submitted": self._submitted,
                "processed": processed,
                "coalesced": self._coalesced,
                "pending": self._queue.qsize(),
                "mean_callback_seconds": (
                    self._total_callback_seconds / processed if processed else 0.0
                ),
                "max_callback_seconds": self._max_callback_seconds,
            }

    def stop(self) -> dict:
        self._stop.set()
        self._thread.join()
        metrics = self.metrics()
        self.check()
        return metrics


class NodeMemorySampler:
    sample_hook: Callable[[int, int], None] | None = None

    def __init__(self, *, meminfo: Path = Path("/host/proc/meminfo"),
                 vmstat: Path = Path("/host/proc/vmstat"),
                 storage: Path = Path("/data/cubelet"), interval_s: float = 0.2) -> None:
        self.meminfo = meminfo if meminfo.exists() else Path("/proc/meminfo")
        self.vmstat = vmstat if vmstat.exists() else Path("/proc/vmstat")
        self.storage = storage
        self.interval_s = interval_s
        self._stop = Event()
        self._lock = Lock()
        self._samples: list[tuple[float, int, int]] = []
        self._thread: Thread | None = None
        total, available = read_meminfo(self.meminfo)
        self.host_mem_total = total
        self.host_baseline_used = total - available
        self.total = total
        self.baseline_used = total - available
        self.storage_used_before = self._storage_used()
        self.oom_kill_before = read_vmstat_counter(self.vmstat, "oom_kill")
        self.numa_allocation_root = Path("/host/sys/devices/system/node")
        self.numa_allocation_before = read_numa_allocation_counters(
            self.numa_allocation_root
        )

    def current(self) -> tuple[int, int]:
        total, available = read_meminfo(self.meminfo)
        return max(0, total - available - self.baseline_used), available

    def admission_current(self) -> tuple[int, int]:
        values = _meminfo_values(self.meminfo)
        used = values["MemTotal"] - values["MemAvailable"]
        return max(0, used - self.baseline_used), _admission_available(values)

    def observe(self, *, details: bool = True) -> dict[str, int | str]:
        """Return an explicit host-memory observation for lifecycle evidence.

        ``host_used_bytes`` is whole-host physical memory in use, whereas
        ``experiment_used_delta_bytes`` is relative to the arm baseline used
        by admission control.  Neither value is guest Tool cgroup memory.
        """
        total, available = read_meminfo(self.meminfo)
        used = max(0, total - available)
        return {
            "metric": "host_meminfo_memavailable",
            "host_mem_total_bytes": total,
            "host_used_bytes": used,
            "host_available_bytes": available,
            "experiment_used_delta_bytes": max(0, used - self.baseline_used),
        }

    def start(self) -> None:
        self._sampling_error = None
        self._capture_sample()
        self._thread = Thread(target=self._run, name="node-memory-sampler", daemon=True)
        self._thread.start()

    def check(self) -> None:
        if getattr(self, "_sampling_error", None) is not None:
            raise RuntimeError("memory evidence sampling failed") from self._sampling_error

    def periodic_observation(self) -> dict:
        used, available = self.current()
        return {'local_used_bytes': used, 'host_available_bytes': available}

    def _capture_sample(self) -> dict:
        started = time.monotonic()
        observation = self.periodic_observation()
        completed = time.monotonic()
        observation.update(observation_start_monotonic_s=started,
                           observation_end_monotonic_s=completed)
        self.last_observation = observation
        with self._lock:
            self._samples.append((completed, observation['local_used_bytes'],
                                  observation['host_available_bytes']))
        return observation

    def stop(self) -> MemorySummary:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        self.check()
        delta, available = self.current()
        with self._lock:
            self._samples.append((time.monotonic(), delta, available))
            samples = list(self._samples)
        if not samples:
            delta, available = self.current()
            samples = [(time.monotonic(), delta, available)]
        integral = sum((samples[index][0] - samples[index - 1][0]) *
                       (samples[index][1] + samples[index - 1][1]) / 2
                       for index in range(1, len(samples)))
        host_deltas = None
        host_integral = None
        if self.host_mem_total is not None and self.host_baseline_used is not None:
            host_deltas = [
                self.host_mem_total - item[2] - self.host_baseline_used
                for item in samples
            ]
            host_integral = sum(
                (samples[index][0] - samples[index - 1][0])
                * (host_deltas[index] + host_deltas[index - 1]) / 2
                for index in range(1, len(samples))
            )
        duration = samples[-1][0] - samples[0][0]
        return MemorySummary(
            self.total, self.baseline_used,
            integral / (samples[-1][0] - samples[0][0])
            if samples[-1][0] > samples[0][0] else float(samples[-1][1]),
            max(item[1] for item in samples), integral,
            min(item[2] for item in samples), self._storage_used() - self.storage_used_before,
            max(
                0,
                read_vmstat_counter(self.vmstat, "oom_kill") - self.oom_kill_before,
            ),
            self.host_baseline_used,
            (host_integral / duration if host_deltas is not None and duration > 0
             else float(host_deltas[-1]) if host_deltas is not None else None),
            max(host_deltas) if host_deltas is not None else None,
            min(host_deltas) if host_deltas is not None else None,
            host_integral,
            numa_allocation_counter_deltas(
                self.numa_allocation_before,
                read_numa_allocation_counters(self.numa_allocation_root),
            ),
        )

    def samples(self) -> list[dict[str, int | float]]:
        with self._lock:
            return [{"monotonic_s": stamp, "used_bytes": used,
                     "available_bytes": available}
                    for stamp, used, available in self._samples]

    def _run(self) -> None:
        try:
            next_sample = time.monotonic() + self.interval_s
            while not self._stop.wait(max(0.0, next_sample - time.monotonic())):
                observation = self._capture_sample()
                if self.sample_hook is not None:
                    self.sample_hook(observation['local_used_bytes'],
                                     observation['host_available_bytes'])
                next_sample += self.interval_s
                now = time.monotonic()
                if next_sample <= now:
                    # Skip missed ticks instead of issuing a catch-up burst.
                    next_sample += (
                        int((now - next_sample) / self.interval_s) + 1
                    ) * self.interval_s
        except Exception as exc:
            self._sampling_error = exc

    def _storage_used(self) -> int:
        try:
            usage = shutil.disk_usage(self.storage)
        except OSError:
            return 0
        return usage.total - usage.free


class NumaNodeMemorySampler(NodeMemorySampler):
    """Admission sampler scoped to the configured LOCAL NUMA node."""

    def __init__(self, node: int, *, sys_root: Path = Path("/host/sys"),
                 vmstat: Path = Path("/host/proc/vmstat"),
                 storage: Path = Path("/data/cubelet"), interval_s: float = 0.2) -> None:
        if node < 0:
            raise ValueError("NUMA node must be non-negative")
        host_path = sys_root / "devices/system/node" / f"node{node}" / "meminfo"
        fallback = Path("/sys/devices/system/node") / f"node{node}" / "meminfo"
        self.numa_meminfo = host_path if host_path.exists() else fallback
        if not self.numa_meminfo.exists():
            raise FileNotFoundError(f"NUMA meminfo is unavailable for node {node}")
        self.numa_node = node
        self.meminfo = self.numa_meminfo
        self.vmstat = vmstat if vmstat.exists() else Path("/proc/vmstat")
        self.storage = storage
        self.interval_s = interval_s
        self._stop = Event()
        self._lock = Lock()
        self._samples: list[tuple[float, int, int]] = []
        self._thread = None
        total, free = read_numa_meminfo(self.numa_meminfo)
        self.host_mem_total = None
        self.host_baseline_used = None
        self.total = total
        self.baseline_used = total - free
        self.storage_used_before = self._storage_used()
        self.oom_kill_before = read_vmstat_counter(self.vmstat, "oom_kill")
        self.numa_allocation_root = sys_root / "devices/system/node"
        self.numa_allocation_before = read_numa_allocation_counters(
            self.numa_allocation_root
        )

    def current(self) -> tuple[int, int]:
        total, free = read_numa_meminfo(self.numa_meminfo)
        return max(0, total - free - self.baseline_used), free

    def admission_current(self) -> tuple[int, int]:
        values = _meminfo_values(self.numa_meminfo)
        used = values["MemTotal"] - values["MemFree"]
        return max(0, used - self.baseline_used), _admission_available(values)

    def observe(self, *, details: bool = True) -> dict[str, int | str]:
        total, free = read_numa_meminfo(self.numa_meminfo)
        used = max(0, total - free)
        return {
            "metric": "numa_node_memfree",
            "numa_node": self.numa_node,
            "host_mem_total_bytes": total,
            "host_used_bytes": used,
            "host_available_bytes": free,
            "experiment_used_delta_bytes": max(0, used - self.baseline_used),
        }


class CgroupMemorySampler(NodeMemorySampler):
    """Absolute LOCAL charges, including VM overhead and retained page cache.

    Host available memory remains the independent emergency guard. No arm
    baseline is subtracted from the enforced cgroup's admission usage.
    """

    def __init__(self, cgroup: Path, *, capacity_bytes: int,
                 numa_node: int | None = None, physical_limit_bytes: int | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.cgroup = cgroup
        limit = (cgroup / "memory.max").read_text().strip()
        expected_limit = physical_limit_bytes if physical_limit_bytes is not None else capacity_bytes
        if capacity_bytes > expected_limit:
            raise ValueError('logical memory budget exceeds physical cgroup limit')
        if limit != str(expected_limit):
            raise ValueError(f"LOCAL memory.max {limit} does not match {expected_limit}")
        if numa_node is not None:
            nodes = (cgroup / "cpuset.mems.effective").read_text().strip()
            if nodes != str(numa_node):
                raise ValueError(f"LOCAL cpuset {nodes} does not match node {numa_node}")
        self.total = capacity_bytes
        self.baseline_used = 0

    def _local_charge(self) -> int:
        return int((self.cgroup / "memory.current").read_text())

    def current(self) -> tuple[int, int]:
        return self._local_charge(), read_meminfo(self.meminfo)[1]

    def admission_current(self) -> tuple[int, int]:
        return self._local_charge(), _admission_available(_meminfo_values(self.meminfo))

    def reclaim_file_cache(self, maximum_bytes: int = 8 * 1024**3) -> dict[str, int | str]:
        """Ask the kernel to reclaim charged cache; never discount it on paper.

        Bound the request by clean inactive, unmapped file bytes. Reclaiming
        the whole file charge also targets live template mappings and dirty
        checkpoint writes, causing refaults and writeback during VM progress.
        The kernel still chooses pages; EAGAIN means partial reclamation.
        """
        import errno
        stats = dict(line.split() for line in (self.cgroup / "memory.stat").read_text().splitlines())
        dirty = int(stats.get("file_dirty", 0)) + int(stats.get("file_writeback", 0))
        unmapped = max(0, int(stats.get("file", 0)) - int(stats.get("shmem", 0))
                       - int(stats.get("file_mapped", 0)))
        inactive = max(0, int(stats.get("inactive_file", 0)))
        requested = min(maximum_bytes, max(0, min(unmapped, inactive) - dirty))
        before, _ = self.current()
        status = "no_file_cache"
        if requested:
            try:
                (self.cgroup / "memory.reclaim").write_text(str(requested))
                status = "requested"
            except OSError as exc:
                if exc.errno != errno.EAGAIN:
                    raise
                status = "partial_EAGAIN"
        after, _ = self.current()
        return {"requested_bytes": requested, "before_bytes": before,
                "after_bytes": after, "observed_net_reclaimed_bytes": max(0, before - after),
                "status": status}

    def observe(self, *, details: bool = True) -> dict[str, int | str]:
        observation = super().observe(details=details)
        used, _ = self.current()
        observation.update({
            "metric": "cgroup_v2_memory_current",
            "local_memory_cgroup": str(self.cgroup),
            "local_capacity_bytes": self.total,
            "local_used_bytes": used,
            "experiment_used_delta_bytes": used,
        })
        if details:
            observation['local_memory_events'] = (
                (self.cgroup / 'memory.events').read_text().strip()
                if (self.cgroup / 'memory.events').exists() else 'unavailable')
            observation['cgroup_memory'] = cgroup_memory_evidence(self.cgroup)
        return observation


class NumaCgroupMemorySampler(CgroupMemorySampler):
    """Measure LOCAL and live-borrowed pages separately in one VM cgroup."""

    def __init__(self, cgroup: Path, *, local_capacity_bytes: int,
                 total_capacity_bytes: int, local_numa_node: int,
                 local_numa_nodes: tuple[int, ...] = (),
                 shared_numa_node: int | None, **kwargs) -> None:
        NodeMemorySampler.__init__(self, **kwargs)
        self.cgroup = cgroup
        limit = (cgroup / "memory.max").read_text().strip()
        if limit != str(total_capacity_bytes):
            raise ValueError(
                f"combined live memory.max {limit} does not match {total_capacity_bytes}"
            )
        nodes = (cgroup / "cpuset.mems.effective").read_text().strip()
        granted: set[int] = set()
        for part in nodes.split(","):
            start, separator, end = part.partition("-")
            granted.update(range(int(start), int(end) + 1) if separator else (int(start),))
        self.local_numa_nodes = local_numa_nodes or (local_numa_node,)
        required = set(self.local_numa_nodes)
        if shared_numa_node is not None:
            required.add(shared_numa_node)
        if not required.issubset(granted):
            raise ValueError(
                f"VM cgroup cpuset {nodes} does not include LOCAL/shared nodes "
                f"{local_numa_node},{shared_numa_node}"
            )
        self.total = local_capacity_bytes
        self.baseline_used = 0
        self.local_numa_node = local_numa_node
        self.shared_numa_node = shared_numa_node

    def tier_usage(self) -> tuple[int, int, int]:
        from .numa_borrow import read_numa_lru_bytes
        resident, unattributed = read_numa_lru_bytes(self.cgroup)
        local = sum(resident.get(n, 0) for n in self.local_numa_nodes) + unattributed
        shared = resident.get(self.shared_numa_node, 0)
        total = int((self.cgroup / "memory.current").read_text())
        return local, shared, total

    def periodic_observation(self) -> dict:
        from .numa_borrow import read_numa_lru_observation
        _, available = read_meminfo(self.meminfo)
        resident, unattributed, charged = read_numa_lru_observation(self.cgroup)
        return {
            'local_used_bytes': sum(resident.get(n, 0) for n in self.local_numa_nodes) + unattributed,
            'host_available_bytes': available,
            'numa_residency': {'resident_bytes_by_numa': resident,
                               'unattributed_bytes': unattributed},
            'combined_live_used_bytes': charged,
            'shared_live_used_bytes': resident.get(self.shared_numa_node, 0),
        }

    def _local_charge(self) -> int:
        from .numa_borrow import read_numa_lru_bytes
        resident, unattributed = read_numa_lru_bytes(self.cgroup)
        return sum(resident.get(n, 0) for n in self.local_numa_nodes) + unattributed

    def pressure_usage(self, local_bytes: int) -> tuple[int, int]:
        """Apply configured headroom to LOCAL free and clean inactive pages.

        VM charges omit host kernel memory, tmpfs and unrelated processes.
        A bound VM cannot use free pages on another NUMA node. Keep this
        admission quantity separate from measured VM memory attribution.
        """
        root = self.numa_allocation_root
        if not root.exists():
            root = Path('/sys/devices/system/node')
        available = sum(_admission_available(_meminfo_values(root / f'node{node}' / 'meminfo'))
                        for node in self.local_numa_nodes)
        return max(local_bytes, self.total - available), available

    def admission_current(self) -> tuple[int, int]:
        local, host_available = super().admission_current()
        pressure, local_available = self.pressure_usage(local)
        return pressure, min(host_available, local_available)

    def observe(self, *, details: bool = True) -> dict[str, int | str]:
        observation = NodeMemorySampler.observe(self, details=details)
        local, shared, total = self.tier_usage()
        observation.update({
            "metric": "cgroup_v2_numa_tier_memory",
            "local_memory_cgroup": str(self.cgroup),
            "local_numa_node": self.local_numa_node,
            "local_numa_nodes": list(self.local_numa_nodes),
            "shared_numa_node": self.shared_numa_node,
            "local_capacity_bytes": self.total,
            "local_used_bytes": local,
            "shared_live_used_bytes": shared,
            "combined_live_used_bytes": total,
            "experiment_used_delta_bytes": local,
        })
        if details:
            observation['cgroup_memory'] = cgroup_memory_evidence(self.cgroup)
            observation['local_memory_events'] = (self.cgroup / 'memory.events').read_text().strip()
        return observation

    def node_usage(self) -> dict:
        from .numa_borrow import read_numa_lru_bytes
        resident, unattributed = read_numa_lru_bytes(self.cgroup)
        return {"resident_bytes_by_numa": resident, "unattributed_bytes": unattributed}


def sandbox_process_rss_bytes(sandbox_id: str, *,
                              proc_root: Path = Path("/proc"),
                              process_paths: tuple[Path, ...] | None = None) -> int | None:
    """Sum host RSS for Cube processes whose argv contains ``sandbox_id``."""
    total = 0
    matched = False
    try:
        entries = process_paths if process_paths is not None else tuple(proc_root.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes()
            if sandbox_id.encode() not in command:
                continue
            for line in (entry / "status").read_text(encoding="ascii").splitlines():
                if line.startswith("VmRSS:"):
                    total += int(line.split()[1]) * 1024
                    matched = True
                    break
        except (FileNotFoundError, PermissionError, ProcessLookupError, ValueError):
            continue
    return total if matched else None


def sandbox_process_fault_counters(
    sandbox_id: str, process_paths: tuple[Path, ...],
) -> dict[tuple[str, int], dict[str, int | None]] | None:
    """Read VMM host faults and I/O, retaining PID start time against reuse.

    These are host process counters, not Guest page faults or a direct count
    of deferred snapshot loads. Ordinary VM activity also contributes.
    """
    if not process_paths:
        return None
    result = {}
    for entry in process_paths:
        try:
            if sandbox_id.encode() not in (entry / "cmdline").read_bytes():
                return None
            fields = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()
            counters = {
                "minor_faults": int(fields[7]),
                "major_faults": int(fields[9]),
                "disk_read_bytes": None,
            }
            try:
                for line in (entry / "io").read_bytes().splitlines():
                    if line.startswith(b"read_bytes:"):
                        counters["disk_read_bytes"] = int(line[11:])
                        break
            except (OSError, ValueError):
                pass
            result[(entry.name, int(fields[19]))] = counters
        except (OSError, ValueError, IndexError):
            return None
    return result


def sandbox_process_counter_deltas(before, after) -> dict[str, int | None]:
    """Missing/restarted processes make a delta unavailable, never zero."""
    result = {}
    for name in ("minor_faults", "major_faults", "disk_read_bytes"):
        delta = None
        if before and after and before.keys() == after.keys():
            pairs = [(before[key][name], after[key][name]) for key in before]
            if all(a is not None and b is not None and b >= a for a, b in pairs):
                delta = sum(b - a for a, b in pairs)
        result[f"host_vm_{name}_delta"] = delta
    return result


def _read_counter(stream, size=128):
    if hasattr(os, 'pread'):
        return os.pread(stream.fileno(), size, 0)
    stream.seek(0)
    return stream.read(size)


class ProcessRSSReader:
    """Read the same kernel RSS counter through retained, identity-checked statm FDs.

    A proc FD refers to the original proc inode, not a future reuse of its PID.
    Check start time after opening it to close the discovery/open race. statm's
    resident field is VmRSS in pages (Linux Documentation/filesystems/proc.rst).
    """
    def __init__(self, paths, counters):
        self.files = []
        self.valid = bool(paths and counters)
        try:
            for path in paths:
                stream = (path / 'statm').open('rb', buffering=0)
                self.files.append(stream)
                fields = (path / 'stat').read_bytes().rsplit(b')', 1)[1].split()
                if counters is None or (path.name, int(fields[19])) not in counters:
                    self.valid = False
        except (OSError, ValueError, IndexError):
            self.valid = False
        if not self.valid:
            self.close()

    def read(self):
        if not self.valid:
            return None
        try:
            total = 0
            for stream in self.files:
                total += int(_read_counter(stream).split()[1]) * mmap.PAGESIZE
            return total
        except (OSError, ValueError, IndexError):
            self.valid = False
            return None

    def close(self):
        for stream in self.files:
            stream.close()
        self.files.clear()
        self.valid = False


class _SandboxSamplingLoop:
    """One timer thread for all execution-window counter readers in a worker.

    Reads run outside the registry lock. Removal waits only for its own in-flight
    read, so stop() can safely take its final sample and close FDs without waiting
    for every other VM's counters.
    Each reader keeps its own interval; overdue samples are never fabricated.
    """

    def __init__(self):
        self._condition = Condition()
        self._samplers = {}
        self._thread = None
        self._reading = None

    def add(self, sampler):
        with self._condition:
            self._samplers[sampler] = time.monotonic() + sampler.interval_s
            if self._thread is None:
                self._thread = Thread(target=self._run, name='sandbox-counter-sampler', daemon=True)
                self._thread.start()
            self._condition.notify()

    def remove(self, sampler):
        with self._condition:
            self._samplers.pop(sampler, None)
            self._condition.notify()
            while self._reading is sampler:
                self._condition.wait()

    def _run(self):
        while True:
            with self._condition:
                now = time.monotonic()
                ready = [sampler for sampler, due in self._samplers.items() if due <= now]
            for sampler in ready:
                with self._condition:
                    if sampler not in self._samplers:
                        continue
                    self._reading = sampler
                try:
                    sampler._sample()
                finally:
                    with self._condition:
                        self._reading = None
                        if sampler in self._samplers:
                            self._samplers[sampler] = time.monotonic() + sampler.interval_s
                        self._condition.notify_all()
            with self._condition:
                deadline = min(self._samplers.values(), default=None)
                self._condition.wait(
                    None if deadline is None else max(0, deadline - time.monotonic())
                )


_sandbox_sampling_loop = _SandboxSamplingLoop()


@dataclass(frozen=True, slots=True)
class _SamplerTargets:
    key: tuple
    cgroup: Path | None
    charge: Path | None
    paths: tuple[Path, ...]
    identities: frozenset[tuple[str, int]]


class SandboxRSSCache:
    """One lifecycle's discovery slot. No live counters or open files are shared."""

    def __init__(self):
        self._lock = Lock()
        self._targets: _SamplerTargets | None = None

    def invalidate(self):
        with self._lock:
            self._targets = None

    def prepare(self, sandbox_id, generation, proc_root, cgroup, parent, locate):
        if parent is not None and (cgroup is not None or locate is None):
            raise ValueError('cgroup parent requires a locator and no explicit leaf')
        key = (sandbox_id, generation, proc_root, cgroup, parent)
        with self._lock:
            cached = self._targets
            self._targets = None
            if cached is not None and cached.key == key:
                try:
                    charge = int(cached.charge.read_bytes()) if cached.charge else None
                except OSError:
                    pass
                else:
                    discovered = time.monotonic()
                    counters = sandbox_process_fault_counters(sandbox_id, cached.paths)
                    if counters and counters.keys() == cached.identities:
                        self._targets = cached
                        return cached, charge, counters, discovered

            if parent is not None:
                cgroup = locate(sandbox_id, parent)
            charge_path = cgroup / 'memory.current' if cgroup is not None else None
            charge = int(charge_path.read_bytes()) if charge_path else None
            entries = ((proc_root / pid for pid in (cgroup / 'cgroup.procs').read_text().split())
                       if cgroup is not None else proc_root.iterdir())
            paths = []
            for entry in entries:
                if entry.name.isdigit():
                    try:
                        if sandbox_id.encode() in (entry / 'cmdline').read_bytes():
                            paths.append(entry)
                    except (FileNotFoundError, PermissionError, ProcessLookupError):
                        continue
            discovered = time.monotonic()
            process_paths = tuple(paths)
            counters = sandbox_process_fault_counters(sandbox_id, process_paths)
            targets = _SamplerTargets(key, cgroup, charge_path, process_paths, frozenset(counters or ()))
            if counters:
                self._targets = targets
            return targets, charge, counters, discovered


class SandboxRSSSampler:
    """Execution-window host RSS sampler for one CubeSandbox microVM."""

    def __init__(self, sandbox_id: str, *, proc_root: Path = Path("/proc"),
                 interval_s: float = 0.05, cgroup: Path | None = None,
                 scheduler_vcpus: int | None = None, cache: SandboxRSSCache | None = None,
                 generation: int = 0, cgroup_parent: Path | None = None,
                 locate_cgroup: Callable[[str, Path], Path] | None = None) -> None:
        started = time.monotonic()
        self.startup_timing = {}
        self.sandbox_id = sandbox_id
        targets, charge, counters, discovered = (cache or SandboxRSSCache()).prepare(
            sandbox_id, generation, proc_root, cgroup, cgroup_parent, locate_cgroup)
        counters_read = time.monotonic()
        self.cgroup = targets.cgroup
        self._charge_path = targets.charge
        self.charge_baseline = charge
        self.charge_peak = self.charge_baseline
        self.charge_last = self.charge_baseline
        self.charge_samples = 0
        self.charge_error = None
        self._charge_reader = None
        self.proc_root = proc_root
        self.interval_s = interval_s
        self._lock = Lock()
        self._samples: list[int] = []
        self._process_paths = targets.paths
        self._counter_baseline = counters
        self.startup_timing['charge_and_process_discovery_s'] = discovered-started
        self.startup_timing['fault_counter_baseline_s'] = counters_read-discovered
        self._rss_reader = ProcessRSSReader(self._process_paths, self._counter_baseline)
        self.baseline_bytes = self._rss_reader.read()
        self.startup_timing['rss_reader_open_s'] = time.monotonic()-counters_read
        self._scheduler_observation = None
        if scheduler_vcpus is not None:
            from .host_scheduler import HostVcpuSchedulerObservation
            try:
                self._scheduler_observation = HostVcpuSchedulerObservation(
                    sandbox_id, self._process_paths, scheduler_vcpus,
                    process_identities=(tuple(sorted(counters)) if counters is not None else None))
            except BaseException:
                self._rss_reader.close()
                raise

    def start(self) -> None:
        started = time.monotonic()
        if self.cgroup is not None:
            try:
                self._charge_reader = self._charge_path.open('rb', buffering=0)
            except OSError as exc:
                self.charge_error = str(exc)
        try:
            self._sample()
            sampled = time.monotonic()
            self.startup_timing['first_sample_s'] = sampled-started
            _sandbox_sampling_loop.add(self)
        except BaseException:
            self.close()
            raise
        self.startup_timing['thread_start_s'] = time.monotonic()-sampled

    def close(self, *, final_sample: bool = False) -> None:
        with span('sampler.join'):
            _sandbox_sampling_loop.remove(self)
        try:
            if final_sample:
                with span('sampler.final_sample'):
                    self._sample()
        finally:
            self._rss_reader.close()
            if self._charge_reader is not None:
                self._charge_reader.close()
                self._charge_reader = None

    def checkpoint_fault_counters(self):
        current = sandbox_process_fault_counters(self.sandbox_id, self._process_paths)
        delta = sandbox_process_counter_deltas(self._counter_baseline, current)
        self._counter_baseline = current
        return delta

    def stop(self) -> dict[str, int | str | None]:
        try:
            scheduler = (self._scheduler_observation.stop()
                         if self._scheduler_observation is not None else None)
        finally:
            self.close(final_sample=True)
        with self._lock:
            samples = tuple(self._samples)
        peak = max(samples) if samples else self.baseline_bytes
        increment = (
            max(0, peak - self.baseline_bytes)
            if peak is not None and self.baseline_bytes is not None else None
        )
        with span('sampler.fault_counters'):
            faults = sandbox_process_counter_deltas(
                self._counter_baseline,
                sandbox_process_fault_counters(self.sandbox_id, self._process_paths))
        return {
            "metric": "host_proc_vm_rss",
            "host_cgroup_metric": "host_cgroup_memory_current_increment",
            "host_cgroup_baseline_bytes": self.charge_baseline,
            "host_cgroup_peak_bytes": self.charge_peak,
            "host_cgroup_final_bytes": self.charge_last,
            "host_cgroup_sample_count": self.charge_samples,
            "host_cgroup_error": self.charge_error,
            "host_cgroup_execution_increment_bytes": (
                max(0, self.charge_peak - self.charge_baseline)
                if self.charge_peak is not None and not self.charge_error else None),
            "host_vm_rss_baseline_bytes": self.baseline_bytes,
            "host_vm_rss_peak_bytes": peak,
            "host_vm_rss_execution_increment_bytes": increment,
            "sample_count": len(samples),
            "validity": "valid" if increment is not None else "unavailable",
            **faults,
            "fault_counter_scope": "host_vm_processes_execution_window",
            **({'host_vcpu_scheduler': scheduler} if scheduler is not None else {}),
        }

    def _sample(self) -> None:
        if self.cgroup is not None:
            try:
                with span('sampler.cgroup_read'):
                    charge = int(_read_counter(self._charge_reader) if self._charge_reader is not None
                                 else self._charge_path.read_bytes())
                self.charge_last = charge
                self.charge_peak = max(self.charge_peak, charge)
                self.charge_samples += 1
            except (OSError, ValueError) as exc:
                self.charge_error = str(exc)
        with span('sampler.rss_read'):
            value = self._rss_reader.read()
        if value is not None:
            with self._lock:
                self._samples.append(value)
