"""Opt-in snapshot speculation policy. The store lock serializes updates."""
from collections import deque
import mmap
import os
import stat
import struct
import time


BOARD = struct.Struct('=8sQ256Q')
LEASE_MS = 2000
COOLDOWN = 30.


class SnapshotQoS:
    def __init__(self):
        self.path = os.environ.get('CB_STORE_QOS_SHM_PATH', '')
        self.enabled = bool(self.path) or os.environ.get('CB_STORE_QOS') == '1'
        self.board = None
        self.high = set()
        self.shed = 0
        self.yields = 0
        self.ages = {}
        self.pending = {}
        self.outcomes = deque(maxlen=8)
        self.until = 0.
        self.trips = 0
        self.probe = None

    def pressure(self):
        if not os.path.isabs(self.path):
            return 0
        if self.board is None:
            try:
                fd = os.open(self.path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or info.st_size != BOARD.size or os.read(fd, 8) != b'CBQOS001'):
                        return 0
                    self.board = mmap.mmap(fd, BOARD.size, access=mmap.ACCESS_READ)
                finally:
                    os.close(fd)
            except OSError:
                return 0
        _, self.yields, *slots = BOARD.unpack(self.board)
        now = time.monotonic_ns() // 1_000_000
        return sum(1 for token in slots if token and 0 <= now - (token >> 22) < LEASE_MS)

    def metrics(self):
        return dict(shared_demand_pressure=self.pressure(), shared_background_yields=self.yields,
                    qos_shed_count=self.shed, circuit_breaker_tripped=bool(self.until),
                    circuit_breaker_trips=self.trips, qos_high_nodes=len(self.high))

    def blocked(self, promotion=False):
        if not self.enabled:
            return False
        if (self.high or self.pressure() or
                (promotion and (self.probe is not None or time.monotonic() < self.until))):
            self.shed += 1
            return True
        return False

    def promoted(self, key, cost, size, deadline):
        self.pending[key] = (cost, size, deadline + COOLDOWN)
        if self.until:
            self.probe = key

    def feedback(self, key, reads, rate):
        sample = self.pending.pop(key, None)
        if sample is None or (self.until and self.probe != key):
            return
        cost, size, _ = sample
        gain = min(reads, size) / rate - cost
        self.outcomes.append((reads > 0, gain))
        if self.probe is not None:
            self.probe = None
            if gain > 0:
                self.until = 0.
                self.outcomes.clear()
                return
        elif not ((len(self.outcomes) >= 4 and all(value <= 0 for _, value in list(self.outcomes)[-4:]))
                  or (len(self.outcomes) == 8 and sum(hit for hit, _ in self.outcomes) <= 1)):
            return
        self.trips += 1
        self.until = time.monotonic() + COOLDOWN
        self.outcomes.clear()
        self.pending.clear()

    def expire(self, rate):
        now = time.monotonic()
        for key, (_, _, expiry) in list(self.pending.items()):
            if now >= expiry:
                self.feedback(key, 0, rate)

    def fair_order(self, ranked, owners):
        by_key = {key: owner for owner, keys in owners.items() for key in keys}
        queues = {}
        for item in ranked:
            key = item[1].object_id
            queues.setdefault(by_key.get(key, key), []).append(item)
        self.ages = {owner: self.ages.get(owner, 0) + 1 for owner in queues}
        return [(owner, queues[owner]) for owner in sorted(queues, key=self.ages.get, reverse=True)]
