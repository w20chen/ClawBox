"""Shared L3 discovery and resctrl operations for predictive MPAM."""
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from threading import RLock
from time import monotonic

from .topology import parse_cpu_list


@lru_cache(maxsize=None)
def cache_domain(cpus):
    ids = set()
    for cpu in parse_cpu_list(cpus):
        cache = Path(f'/sys/devices/system/cpu/cpu{cpu}/cache')
        ids.add(next(int((p / 'id').read_text()) for p in cache.glob('index*')
                     if (p / 'level').read_text().strip() == '3'))
    if len(ids) != 1:
        raise ValueError(f'MPAM needs one shared L3 per compute pool: {cpus} maps to {ids}')
    return ids.pop()


def l3_masks(group, resource='L3'):
    for line in (group / 'schemata').read_text().splitlines():
        if line.strip().startswith(resource + ':'):
            return {int(k): int(v, 16) for k, v in
                    (pair.split('=') for pair in line.split(':')[1].split(';'))}
    raise RuntimeError(f'resctrl does not expose {resource} allocation')


class CachePartition:
    """One full-width group and one restricted group per experiment."""

    def __init__(self, prefix, ways, emit, root=Path('/sys/fs/resctrl'), *, occupancy_interval=0.):
        self.root, self.emit = root, emit
        self.background = root / (prefix + '-background')
        self.mask = (1 << ways) - 1
        self.by_mask = {self.mask: root / f'{prefix}-mask-{self.mask:x}'}
        self.occupancy_interval = occupancy_interval
        self.next_sample = 0.
        self.groups = []
        self.lock = RLock()
        self.key_locks = defaultdict(RLock)
        self.current = {}
        self.domain_pools = {}
        self.transitions = Counter()
        self.vms = {}
        self.calls = {}
        self.requests = {}
        self.busy = Counter()
        self.events = Counter()
        self.stopped = False
        self.full = {}
        self.checked = set()

    def _groups(self):
        return {'shared': self.background, f'mask_{self.mask:x}': self.by_mask[self.mask]}

    def start(self):
        info = self.root / 'info/L3'
        if not (info / 'cbm_mask').is_file():
            raise RuntimeError('MPAM requires L3 allocation: enable arm64.mpam and mount resctrl')
        mask = int((info / 'cbm_mask').read_text(), 16)
        minimum = int((info / 'min_cbm_bits').read_text())
        self.full = l3_masks(self.root)
        if not self.full or set(self.full.values()) != {mask}:
            raise RuntimeError('MPAM requires an unrestricted L3 mask in the parent')
        if self.mask & ~mask or not minimum <= self.mask.bit_count() < mask.bit_count():
            raise ValueError('MPAM predictive ways must meet min_cbm_bits and be narrower than full L3')
        try:
            for group in self._groups().values():
                group.mkdir()
                self.groups.append(group)
                if l3_masks(group) != self.full:
                    raise RuntimeError(f'Unexpected inherited L3 mask: {group}')
            group = self.by_mask[self.mask]
            for domain in self.full:
                (group / 'schemata').write_text(f'L3:{domain}={self.mask:x}\n')
                if l3_masks(group)[domain] != self.mask:
                    raise RuntimeError(f'MPAM L3 mask readback failed on domain {domain}')
                self._event('mask', domain=domain, group=group.name, mask=hex(self.mask),
                            ways=self.mask.bit_count())
        except BaseException:
            self.close()
            raise

    def _event(self, action, **fields):
        self.events[action] += 1
        row = dict(event='mpam_placement', action=action, **fields)
        self.emit(row)
        return row

    def attach(self, index, role, cpus, threads, leaf):
        key = index, role
        domain = cache_domain(cpus)
        with self.key_locks[key]:
            with self.lock:
                if self.stopped:
                    return
                if domain not in self.full or not threads:
                    raise RuntimeError(f'No MPAM L3 or vCPUs for {key} in domain {domain}')
                previous_pool = self.domain_pools.get(domain)
                if previous_pool is not None and previous_pool != cpus:
                    raise RuntimeError('predictive_shared requires one consistent CPU pool per LLC domain')
                self.domain_pools[domain] = cpus
                self.vms[key] = domain, tuple(tid for tid, _ in threads), leaf
                self.current.pop(key, None)
                target = self._target(key, monotonic()) if role == 'tool' else 0
            self._apply(key, target, reason='attach')
            self._event('attach', domain=domain, session_index=index, role=role)

    def _apply(self, key, target, *, reason):
        # Caller holds only this VM's lock. Slow procfs/resctrl access never
        # holds the shared metadata lock, so unrelated admissions can progress.
        if self.current.get(key) == target:
            return False
        before = monotonic()
        group = self.by_mask[target] if target else self.background
        domain, tids, leaf = self.vms[key]
        if not set(tids) <= set(map(int, (leaf/'cgroup.threads').read_text().split())):
            raise RuntimeError(f'MPAM vCPUs no longer belong to {leaf}')
        for tid in tids:
            (group/'tasks').write_text(f'{tid}\n')
        # Verify one initial assignment per group/domain. Other writes are
        # synchronous and their failures propagate to the experiment worker.
        if (group, domain) not in self.checked:
            if not set(tids) <= set(map(int, (group/'tasks').read_text().split())):
                raise RuntimeError(f'MPAM task membership check failed for {group}')
            self.checked.add((group, domain))
            self._event('verified', domain=domain, group=group.name, tids=tids)
        with self.lock:
            self.current[key] = target
            self.transitions[reason] += 1
        self._event('switch', session_index=key[0], role=key[1], domain=domain,
                    mask=hex(target or self.full[domain]), ways=(target or self.full[domain]).bit_count(),
                    reason=reason, switch_seconds=monotonic()-before)
        return True

    def _sample_occupancy(self):
        # A hardware counter read may take milliseconds. Snapshot the active
        # domains first and allow VM assignment while reading the counters.
        with self.lock:
            if self.stopped:
                return []
            now = monotonic()
            rows = []
            active = [(d, n) for d, n in self.busy.items() if n]
            if not active or now < self.next_sample:
                return rows
            self.next_sample = now + self.occupancy_interval
        for domain, count in active:
            occupancy = {}
            for name, group in self._groups().items():
                path = group / 'mon_data' / f'mon_L3_{domain:02d}' / 'llc_occupancy'
                if path.exists():
                    value = path.read_text().strip()
                    occupancy[name] = int(value) if value.isdigit() else None
            with self.lock:
                if self.stopped:
                    break
                rows.append(self._event('sample', domain=domain, active_vms=count,
                                        occupancy_bytes=occupancy))
        return rows

    def active_ids(self):
        with self.lock:
            return tuple(sorted(self.calls))

    def close(self):
        with self.lock:
            self.stopped = True
            while self.groups:
                self.groups[-1].rmdir()
                self.groups.pop()
