"""Bounded online LLC perturbation with a stable, guest-PMU-observed cohort.

Normalized instruction rates are a control signal, never reported as throughput.
Only repeated A-B-A improvements permit a temporary hold. Formal tool throughput
still requires an independent experiment. No command or repository allowlist.
"""
from collections import Counter, defaultdict
from pathlib import Path
from threading import RLock
from time import monotonic, thread_time
import ctypes
import errno
import math
import os
import platform
import random
import struct

from .mpam import CachePartition, cache_domain


class GuestCounters:
    """One non-inheriting perf group per vCPU, counting guest user+kernel only."""
    events = ((0, 1), (0, 0), (3, 2 | (1 << 16)), (3, 2))  # instructions, cycles, L3 read misses/accesses

    def __init__(self, tids):
        import fcntl
        self.fds = []
        self.leaders = []
        self.tids = tuple(tids)
        syscall = {'aarch64': 241, 'x86_64': 298}.get(platform.machine())
        if syscall is None:
            raise RuntimeError('MPAM feedback supports Linux aarch64/x86_64 perf_event_open only')
        libc = ctypes.CDLL(None, use_errno=True)
        try:
            for tid in tids:
                leader = -1
                for kind, config in self.events:
                    attr = ctypes.create_string_buffer(64)
                    # disabled, exclude_hv, exclude_host. Do not exclude guest kernel.
                    struct.pack_into('IIQQQQQ', attr, 0, kind, 64, config, 0, 0,
                                     1 | 2 | 8, 1 | (1 << 6) | (1 << 19))
                    fd = libc.syscall(syscall, ctypes.byref(attr), tid, -1, leader, 8)
                    if fd < 0:
                        err = ctypes.get_errno()
                        raise OSError(err, f'guest perf counters for vCPU {tid}: {os.strerror(err)}')
                    self.fds.append(fd)
                    if leader < 0:
                        leader = fd
                        self.leaders.append(fd)
                fcntl.ioctl(leader, 0x2400, 1)  # PERF_EVENT_IOC_ENABLE, GROUP
        except BaseException:
            self.close()
            raise

    def read(self):
        values = []
        for fd, tid in zip(self.leaders, self.tids):
            raw = os.read(fd, 56)
            if len(raw) != 56:
                raise RuntimeError('MPAM guest PMU group did not return all four counters')
            nr, enabled, running, instructions, cycles, misses, accesses = struct.unpack('7Q', raw)
            if nr != 4:
                raise RuntimeError('MPAM guest PMU group size changed')
            sched = tuple(map(int, Path(f'/proc/{tid}/schedstat').read_text().split()[:2]))
            values.append((enabled, running, instructions, cycles, misses, accesses, *sched))
        return values

    def close(self):
        while self.fds:
            os.close(self.fds.pop())


def interval_metrics(before, after, elapsed, min_running):
    """Reject multiplexed, reset, idle and zero-instruction measurements."""
    if elapsed <= 0 or len(before) != len(after):
        return None
    total = [0.] * 6
    active_threads = 0
    for a, b in zip(before, after):
        delta = [y-x for x, y in zip(a, b)]
        enabled, running, instructions, cycles, misses, accesses, run, wait = delta
        if min(delta) < 0:
            return None
        if not running:
            if instructions or cycles or run > 10_000_000:
                return None
            continue
        if not enabled or running / enabled < min_running:
            return None
        active_threads += 1
        # Scaling is permitted only within the small validated running deficit.
        scale = enabled / running
        for i, v in enumerate((instructions*scale, cycles*scale, misses*scale, accesses*scale, run/1e9, wait/1e9)):
            total[i] += v
    instructions, cycles, misses, accesses, run, wait = total
    if not active_threads or instructions <= 0 or cycles <= 0 or run < .05*elapsed:
        return None
    return dict(rate=instructions/elapsed, cpi=cycles/instructions,
                mpki=1000*misses/instructions, misses_per_second=misses/elapsed,
                accesses_per_instruction=accesses/instructions,
                cpu=run/elapsed, wait=wait/elapsed)


def compare_aba(a, b, c, donor, config):
    """Same VM/call cohort; reject changing baselines before judging a probe."""
    donors = {donor} if donor in a else set(donor) if isinstance(donor, tuple) else set()
    if not a or a.keys() != b.keys() or a.keys() != c.keys() or not donors or not donors <= a.keys():
        return dict(accept=False, reason='invalid_cohort')
    rates, cpis, weights, miss_gains = {}, {}, {}, {}
    for key in a:
        if any(abs(c[key][metric]/max(a[key][metric], 1e-12)-1) > config.max_baseline_drift
               for metric in ('rate', 'cpi', 'cpu', 'mpki', 'accesses_per_instruction')):
            return dict(accept=False, reason='baseline_drift')
        ref_access = math.sqrt(a[key]['accesses_per_instruction']*c[key]['accesses_per_instruction'])
        if ref_access <= 0 or abs(b[key]['accesses_per_instruction']/ref_access-1) > config.max_baseline_drift:
            return dict(accept=False, reason='probe_phase_change')
        rates[key] = b[key]['rate']/math.sqrt(a[key]['rate']*c[key]['rate'])-1
        cpis[key] = 1-b[key]['cpi']/math.sqrt(a[key]['cpi']*c[key]['cpi'])
        weights[key] = math.sqrt(a[key]['cpu']*c[key]['cpu'])
        ref_misses = math.sqrt(a[key]['mpki']*c[key]['mpki'])
        miss_gains[key] = 1-b[key]['mpki']/ref_misses if ref_misses else 0.
    peers = [k for k in a if k not in donors]
    if not peers:
        return dict(accept=False, reason='no_peers')
    score = sum(weights[k]*rates[k] for k in a)/sum(weights.values())
    peer_gain = sum(weights[k]*rates[k] for k in peers)/sum(weights[k] for k in peers)
    peer_cpi = sum(weights[k]*cpis[k] for k in peers)/sum(weights[k] for k in peers)
    peer_misses = sum(weights[k]*miss_gains[k] for k in peers)/sum(weights[k] for k in peers)
    donor_gain = min(rates[k] for k in donors)
    accept = (donor_gain >= -config.max_donor_loss and score >= config.min_gain
              and peer_gain >= config.min_gain and peer_cpi > 0
              and peer_misses >= config.min_peer_miss_reduction
              and min(rates[k] for k in peers) >= -config.max_donor_loss)
    return dict(accept=accept, reason='provisional_gain' if accept else 'no_net_gain',
                score=score, donor_gain=donor_gain, peer_gain=peer_gain,
                peer_cpi_reduction=peer_cpi,
                peer_miss_reduction=peer_misses,
                per_vm_rate_gain={str(k): v for k, v in rates.items()},
                metric='cpu-weighted per-VM normalized guest instruction rate; not tool throughput')


class FeedbackPartition(CachePartition):
    def __init__(self, prefix, policy, emit, root=Path('/sys/fs/resctrl'), *, occupancy_interval=0):
        from .spec import MpamClassPolicy
        self.policy = MpamClassPolicy.model_validate(policy)
        self.config = self.policy.feedback
        super().__init__(prefix, 1, (), emit, root, tool_masks={'*': 0}, occupancy_interval=occupancy_interval)
        self.by_mask = {}  # Full-width background plus one mutable slot per LLC.
        self.prefix = prefix
        self.slots = {}
        self.probes = {}
        self.records = {}
        self.key_locks = defaultdict(RLock)
        self.sample_lock = RLock()
        self.next_poll = 0.
        self.cooldown = {}
        self.last_tested = Counter()
        self.controller_seconds = 0.
        self.controller_cpu_seconds = 0.
        self.random = random.Random(self.config.random_seed)
        self.windows = defaultdict(lambda: self.config.window_seconds)

    def start(self):
        super().start()
        try:
            width = next(iter(self.full.values())).bit_count()
            if any(w >= width for w in self.config.candidate_ways):
                raise ValueError('MPAM feedback candidate ways must be narrower than hardware full width')
            for domain in self.full:
                group = self.root/f'{self.prefix}-probe-{domain}'
                group.mkdir()
                self.groups.append(group)
                self.slots[domain] = group
                self._mask(domain, self.full[domain], group)
        except BaseException:
            self.close()
            raise

    def attach(self, index, role, cpus, threads, leaf):
        key = index, role
        with self.sample_lock, self.key_locks[key]:
            if self.stopped:
                return
            for domain, p in list(self.probes.items()):
                if key in p['ids']:
                    self._finish(domain, 'vm_replaced')
            domain = cache_domain(cpus)
            if domain not in self.full or not threads:
                raise RuntimeError(f'No MPAM L3 or vCPUs for {key} in domain {domain}')
            # Ordinary VMs already inherit unrestricted root allocation. Do not
            # move thousands of untouched vCPUs merely to observe a few donors.
            with self.lock:
                self.vms[key] = domain, tuple(tid for tid, _ in threads), leaf
            self._event('attach', domain=domain, session_index=index, role=role,
                        membership_changed=False, allocation='inherited_root_full_width')

    def acquire(self, index, execution_id, command):
        key = index, 'tool'
        with self.key_locks[key], self.lock:
            if self.stopped or execution_id in self.calls:
                raise RuntimeError(f'Invalid MPAM feedback acquisition: {execution_id}')
            if key not in self.vms:
                raise RuntimeError(f'MPAM feedback VM not attached: {key}')
            # Restore a restricted VM before admitting any additional call.
            domain = self.vms[key][0]
            p = self.probes.get(domain)
            if p and key in p.get('donors', ()) and p.get('mask'):
                self._mask(domain, self.full[domain], self.slots[domain])
                p['mask'] = 0
                p['invalid'] = True
            pending = self.requests.setdefault(key, {})
            if not pending:
                self.busy[domain] += 1
            pending[execution_id] = 0
            self.calls[execution_id] = key
            self.records[execution_id] = monotonic()
            return self._event('assign', execution_id=execution_id, session_index=index,
                               domain=domain, reason='full_width_observe', mask=hex(self.full[domain]),
                               ways=self.full[domain].bit_count(), release_required=True)

    def release(self, execution_id, *, if_assigned=False):
        with self.lock:
            key = self.calls.get(execution_id)
        if key is None:
            if if_assigned or self.stopped:
                return
            raise KeyError(execution_id)
        with self.key_locks[key], self.lock:
            domain = self.vms[key][0]
            p = self.probes.get(domain)
            if p and key in p['ids']:
                p['invalid'] = True
                if key in p.get('donors', ()) and p.get('mask'):
                    self._mask(domain, self.full[domain], self.slots[domain])
                    p['mask'] = 0
            self.calls.pop(execution_id)
            self.records.pop(execution_id)
            del self.requests[key][execution_id]
            if not self.requests[key]:
                del self.requests[key]
                self.busy[domain] -= 1
            return self._event('release', execution_id=execution_id, domain=domain)

    def _eligible(self, domain, now):
        return {k: next(iter(ids)) for k, ids in self.requests.items()
                if len(ids) == 1 and self.vms[k][0] == domain
                and now-self.records[next(iter(ids))] >= self.config.min_age_seconds}

    def _enroll(self, domain, eligible, now):
        # Randomize equal-priority VMs to avoid selecting only the first replay family.
        keys = sorted(eligible)
        self.random.shuffle(keys)
        keys = sorted(keys, key=lambda k: self.last_tested[k])[:self.config.cohort_vms]
        readers = {}
        try:
            for key in keys:
                readers[key] = GuestCounters(self.vms[key][1])
            p = dict(ids={k: eligible[k] for k in keys}, readers=readers, phase='A',
                     at=now+self.config.settle_seconds, before=None, measures={}, donor=None, donors=(),
                     mask=0, invalid=False, width_index=0, wins=0,
                     window=self.windows[domain],
                     active=self.busy[domain])
            self.probes[domain] = p
            self._event('feedback_enroll', domain=domain, sessions=[k[0] for k in keys],
                        window_seconds=p['window'])
        except BaseException:
            for reader in readers.values():
                reader.close()
            raise

    def _set(self, domain, p, ways, reason):
        from contextlib import ExitStack
        with ExitStack() as stack:
            for key in sorted(p['donors']):
                stack.enter_context(self.key_locks[key])
            with self.lock:
                if p['invalid'] or any(self.requests.get(k) != {p['ids'][k]: 0} for k in p['donors']):
                    p['invalid'] = True
                    return
            started = monotonic()
            mask = (1 << ways)-1
            self._mask(domain, mask, self.slots[domain])
            if not p.get('moved'):
                # Mark before writes so failure cleanup restores any moved member.
                p['moved'] = True
                for key in p['donors']:
                    self._move(key, self.slots[domain])
            p['mask'] = mask if mask != self.full[domain] else 0
            self._event('feedback_switch', domain=domain, session_index=p['donor'][0],
                        donor_sessions=[k[0] for k in p['donors']], ways=ways,
                        reason=reason, switch_seconds=monotonic()-started)

    def _finish(self, domain, reason):
        p = self.probes[domain]
        if reason in ('baseline_drift', 'probe_phase_change', 'cohort_changed'):
            # Real traces can change phase within a four-second sample. Increase
            # temporal resolution; do not relax sensitivity/benefit thresholds.
            self.windows[domain] = max(self.config.min_window_seconds, p['window']/2)
        if p.get('moved'):
            self._mask(domain, self.full[domain], self.slots[domain])
            for key in p['donors']:
                with self.key_locks[key]:
                    try:
                        self._move(key, self.root)
                    except (FileNotFoundError, ProcessLookupError):
                        # A normal VM exit can remove its vCPU during observation.
                        pass
        for k, reader in p['readers'].items():
            reader.close()
            self.last_tested[k] = monotonic()
        self.probes.pop(domain)
        self.cooldown[domain] = monotonic()+self.config.cooldown_seconds
        self._event('feedback_end', domain=domain, reason=reason)

    def _step(self, domain, p, now):
        with self.lock:
            valid = (not p['invalid'] and self.busy[domain] >= self.config.min_active_vms
                     and abs(self.busy[domain]-p['active']) <= max(1, .2*p['active'])
                     and all(self.requests.get(k) == {eid: 0} for k, eid in p['ids'].items()))
        if not valid:
            self._finish(domain, 'cohort_changed')
            return
        if now < p['at']:
            return
        if p['phase'] == 'hold':
            self._set(domain, p, self.full[domain].bit_count(), 'hold_expired_recheck')
            p.update(phase='A', at=now+self.config.settle_seconds, before=None, measures={}, wins=0)
            return
        values = {k: reader.read() for k, reader in p['readers'].items()}
        if p['before'] is None:
            p.update(before=values, start=now, at=now+p['window'])
            return
        metrics = {k: interval_metrics(p['before'][k], values[k], now-p['start'],
                                     self.config.min_counter_running) for k in values}
        if any(v is None for v in metrics.values()):
            self._event('feedback_invalid_counters', domain=domain,
                        sessions=[k[0] for k, v in metrics.items() if v is None],
                        before={str(k): v for k, v in p['before'].items()},
                        after={str(k): v for k, v in values.items()})
            self._finish(domain, 'invalid_or_idle_counters')
            return
        phase = p['phase']
        p['measures'][phase] = metrics
        monitor = {}
        if p.get('moved'):
            for path in (self.slots[domain]/'mon_data').glob('*/*'):
                if path.is_file():
                    text = path.read_text().strip()
                    monitor[str(path.relative_to(self.slots[domain]))] = int(text) if text.isdigit() else text
        self._event('feedback_measure', domain=domain, phase=phase,
                    window_seconds=now-p['start'], donor_monitor=monitor,
                    sessions={str(k): v for k, v in metrics.items()})
        if phase == 'A':
            if p['donor'] is None:
                p['donors'] = tuple(sorted(metrics, key=lambda k: metrics[k]['misses_per_second'],
                                           reverse=True)[:self.config.donor_vms])
                p['donor'] = p['donors'][0]
            self._set(domain, p, self.config.candidate_ways[p['width_index']], 'probe')
            p['phase'] = 'B'
        elif phase == 'B':
            self._set(domain, p, self.full[domain].bit_count(), 'probe_restore')
            p['phase'] = 'C'
        else:
            result = compare_aba(p['measures']['A'], p['measures']['B'], metrics, p['donors'], self.config)
            self._event('feedback_decision', domain=domain, session_index=p['donor'][0],
                        ways=self.config.candidate_ways[p['width_index']], **result)
            if result['reason'] in ('baseline_drift', 'probe_phase_change'):
                self._finish(domain, result['reason'])
                return
            if result['accept']:
                p['wins'] += 1
                if p['wins'] >= self.config.confirmations:
                    self._set(domain, p, self.config.candidate_ways[p['width_index']], 'provisional_hold')
                    p.update(phase='hold', at=now+self.config.hold_seconds, before=None)
                    return
            else:
                p['wins'] = 0
                if result.get('donor_gain', 0) < -self.config.max_donor_loss:
                    self._finish(domain, 'donor_harmed')
                    return
                p['width_index'] += 1
                if p['width_index'] >= len(self.config.candidate_ways):
                    self._finish(domain, 'no_beneficial_width')
                    return
            # C is the fresh full-width baseline for the next bounded probe.
            p['measures'] = {'A': metrics}
            self._set(domain, p, self.config.candidate_ways[p['width_index']], 'probe')
            p['phase'] = 'B'
        p.update(before=None, at=now+self.config.settle_seconds)

    def sample(self):
        now = monotonic()
        if now < self.next_poll or self.stopped or not self.config.enabled:
            return []
        started, cpu_started = monotonic(), thread_time()
        with self.sample_lock:
            self.next_poll = now+self.config.sample_seconds
            try:
                for domain in self.full:
                    if domain in self.probes:
                        try:
                            self._step(domain, self.probes[domain], now)
                        except OSError as exc:
                            if exc.errno not in (errno.ENOENT, errno.ESRCH):
                                raise
                            self._finish(domain, 'vm_exited')
                    elif now >= self.cooldown.get(domain, 0):
                        with self.lock:
                            eligible = self._eligible(domain, now)
                        if len(eligible) >= self.config.min_active_vms:
                            self._enroll(domain, eligible, now)
            finally:
                self.controller_seconds += monotonic()-started
                self.controller_cpu_seconds += thread_time()-cpu_started
        return []

    def stop(self, cancel):
        with self.sample_lock:
            self.stopped = True
            for domain in list(self.probes):
                self._finish(domain, 'teardown')
            if cancel:
                self.calls.clear()
                self.records.clear()
                self.requests.clear()

    def close(self):
        self.stop(True)
        super().close()

    def summary(self):
        return dict(mode='mpam', strategy='feedback_shared_v1', class_policy=self.policy.model_dump(),
                    full_masks=self.full, events=dict(self.events),
                    controller_seconds=self.controller_seconds,
                    controller_cpu_seconds=self.controller_cpu_seconds,
                    metric='normalized guest instruction rate is a proxy, not measured throughput')
