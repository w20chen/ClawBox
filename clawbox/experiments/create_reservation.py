"""Arm-local creation estimates from fresh, per-VM cgroup leaves."""
from collections import defaultdict, deque
import math
from threading import Lock

from .spec import CreateReservationSpec

MIB = 2**20


class CreateReservationEstimator:
    def __init__(self, settings: CreateReservationSpec):
        self.settings = settings
        self._lock = Lock()
        self._samples = defaultdict(lambda: deque(maxlen=max(256, settings.min_samples)))

    def observe(self, key, peak_bytes, steady_bytes):
        if peak_bytes > 0 and steady_bytes > 0:
            with self._lock:
                self._samples[key].append((peak_bytes, steady_bytes))

    def estimate(self, key, fallback_mib):
        with self._lock:
            samples = tuple(self._samples.get(key, ()))
        count = len(samples)
        if count < self.settings.min_samples:
            return fallback_mib
        peaks, steady = zip(*samples)
        rank = math.ceil(self.settings.peak_percentile * count)
        peak = sorted(peaks)[rank - 1]
        scaled = sum(steady) / count * self.settings.steady_mean_scale
        return min(key[2], max(self.settings.floor_mib, math.ceil(max(peak, scaled) / MIB)))


class CreatePlan:
    """Freeze the exact per-role amounts for placement, events and cleanup."""

    def __init__(self, resources, tool, runtime, estimator=None):
        self.estimator = estimator
        self.keys = {role: (role, vm.template, vm.memory_mib)
                     for role, vm in (('tool', tool), ('runtime', runtime))}
        self.amounts = {}
        for role, key in self.keys.items():
            static = resources.lifecycle_reservation_mib(key[2])
            self.amounts[role] = estimator.estimate(key, static) if estimator and static else static
        self.pair_mib = sum(self.amounts.values())
        self._startup = {}
        self._sample_lock = Lock() if estimator else None

    def sample(self, event, leaves, index):
        """Native leaves start at zero. Keep only complete, same-generation samples."""
        if self.estimator is None:
            return
        with self._sample_lock:
            if event != 'agent_runnable' and not self._startup:
                return
            self._sample_roles(event, leaves, index)

    def _sample_roles(self, event, leaves, index):
        for role, key in self.keys.items():
            try:
                leaf = leaves[index, role]
                inode = leaf.stat().st_ino
                if event == 'agent_runnable':
                    peak = int((leaf / 'memory.peak').read_text())
                    ready = int((leaf / 'memory.current').read_text())
                    if min(peak, ready) > 0 and leaf.stat().st_ino == inode:
                        self._startup[role] = inode, peak, ready
                else:
                    original, peak, ready = self._startup.pop(role)
                    steady = int((leaf / 'memory.current').read_text())
                    if steady > 0 and original == inode == leaf.stat().st_ino:
                        self.estimator.observe(key, peak, (ready + steady) / 2)
            except (KeyError, OSError, ValueError):
                continue
