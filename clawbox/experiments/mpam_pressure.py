"""Duration-directed cache containment, enabled only under local contention.

CPU utilization is a load gate, not a measurement of cache sensitivity. Class
rules are explicit priors. Only the short band's width is used; all other
requests retain full width. Hardware writes serialize per VM, never globally.
"""
from collections import Counter, defaultdict
from pathlib import Path
from threading import RLock
from time import monotonic
import math

from .mpam import ClassDurationPartition, classify_command, cache_domain


class PressureDurationPartition(ClassDurationPartition):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.key_locks = defaultdict(RLock)
        self.current = {}
        self.idle_since = {}
        self.domain_pools = {}
        self.pressure_state = {}
        self.long_ids = defaultdict(set)
        self.high_streak = Counter()
        self.poll_count = 0
        self.transitions = Counter()

    def start(self):
        super().start()
        width = next(iter(self.full.values())).bit_count()
        if any(c.ways[1:] != (width, width) for c in self.policy.classes):
            self.close()
            raise ValueError('pressure_shared medium/long ways must equal full hardware width')
        # Freeze schemas before accepting calls. Only thread membership changes
        # during execution, including the first call in a class.
        try:
            for mask, group in self.by_mask.items():
                for domain in self.full:
                    self._mask(domain, mask, group)
                    self.initialized.add((group, domain))
        except BaseException:
            self.close()
            raise

    def cpu_pools(self):
        with self.lock:
            return tuple(set(self.domain_pools.values()))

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
                    raise RuntimeError('pressure_shared requires one consistent CPU pool per LLC domain')
                self.domain_pools[domain] = cpus
                self.vms[key] = domain, tuple(tid for tid, _ in threads), leaf
                self.current.pop(key, None)
                target = self._target(key, monotonic()) if role == 'tool' else 0
            self._apply(key, target, reason='attach')
            self._event('attach', domain=domain, session_index=index, role=role)

    def _enabled(self, domain, now):
        state = self.pressure_state.get(domain)
        return bool(state and state['enabled']
                    and now - state['at'] <= self.policy.pressure.sample_max_age_seconds
                    and len(self.long_ids[domain]) >= self.policy.pressure.min_protected_vms)

    def _target(self, key, now):
        domain = self.vms[key][0]
        if not self._enabled(domain, now):
            return 0
        pending = self.requests.get(key, {})
        if not pending:
            idle = self.idle_since.get(key)
            return (self.current.get(key, 0) if idle is not None and
                    now - idle < self.policy.pressure.idle_grace_seconds else 0)
        masks = []
        for eid in pending:
            _, start, rules, seconds = self.decisions[eid]
            if not rules or seconds is None or max(seconds, now-start) >= self.policy.short_seconds:
                return 0
            masks.append((1 << max(c.ways[0] for c in rules)) - 1)
        selected = max(masks)
        return 0 if selected == self.full[domain] else selected

    def _apply(self, key, target, *, reason):
        # Caller holds only this VM's lock. Slow procfs/resctrl access never
        # holds the shared metadata lock, so unrelated admissions can progress.
        if self.current.get(key) == target:
            return False
        before = monotonic()
        group = self.by_mask.get(target, self.background)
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

    def acquire(self, index, execution_id, command, *, duration):
        rules = classify_command(command, self.policy)
        seconds = duration['predicted_duration_seconds']
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                                    or not math.isfinite(seconds) or seconds < 0):
            raise ValueError('MPAM requires a finite nonnegative duration prediction')
        key = index, 'tool'
        with self.key_locks[key]:
            now = monotonic()
            with self.lock:
                if self.stopped or execution_id in self.calls:
                    raise RuntimeError(f'Invalid MPAM acquisition: {execution_id}')
                domain = self.vms[key][0]
                pending = self.requests.setdefault(key, {})
                if not pending:
                    self.busy[domain] += 1
                pending[execution_id] = 0
                self.calls[execution_id] = key
                self.decisions[execution_id] = key, now, rules, seconds
                self.idle_since.pop(key, None)
                target = self._target(key, now)
                enabled = self._enabled(domain, now)
            changed = self._apply(key, target, reason='admission')
            reason = ('unknown_class' if not rules else 'prediction_unavailable' if seconds is None
                      else 'long_or_medium_full' if seconds >= self.policy.short_seconds
                      else 'pressure_short' if target else 'shared_no_pressure')
            return self._event('assign', execution_id=execution_id, session_index=index, domain=domain,
                               classes=[c.name for c in rules] if rules else [], reason=reason,
                               pressure_enabled=enabled, membership_changed=changed,
                               predicted_duration_seconds=seconds, mask=hex(target or self.full[domain]),
                               requested_mask=hex(target or self.full[domain]),
                               ways=(target or self.full[domain]).bit_count(), release_required=True,
                               **{k: v for k, v in duration.items() if k != 'predicted_duration_seconds'})

    def release(self, execution_id, *, if_assigned=False):
        with self.lock:
            key = self.calls.get(execution_id)
            if key is None:
                if if_assigned or self.stopped:
                    return
                raise KeyError(execution_id)
        with self.key_locks[key]:
            with self.lock:
                if self.stopped:
                    return
                self.calls.pop(execution_id)
                self.decisions.pop(execution_id)
                pending = self.requests[key]
                del pending[execution_id]
                domain = self.vms[key][0]
                if not pending:
                    del self.requests[key]
                    self.busy[domain] -= 1
                    self.idle_since[key] = monotonic()
                # Protected demand is counted once per VM, not once per call.
                if not any(r and any(c.protect_long for c in r) and
                           max(s or 0, monotonic()-start) >= self.policy.long_seconds
                           for _, start, r, s in (self.decisions[eid] for eid in pending)):
                    self.long_ids[domain].discard(key)
                target = self._target(key, monotonic())
            self._apply(key, target, reason='release')
            return self._event('release', execution_id=execution_id, domain=domain,
                               mask=hex(target or self.full[domain]),
                               ways=(target or self.full[domain]).bit_count())

    def sample(self, *, load_by_pool=None):
        now = monotonic()
        load_by_pool = load_by_pool or {}
        pressure = self.policy.pressure
        with self.lock:
            if self.stopped:
                return []
            self.poll_count += 1
            protected = defaultdict(set)
            for key, start, rules, seconds in self.decisions.values():
                if rules and any(c.protect_long for c in rules) and max(seconds or 0, now-start) >= self.policy.long_seconds:
                    protected[self.vms[key][0]].add(key)
            self.long_ids = protected
            state_events = []
            for domain, pool in self.domain_pools.items():
                utilization = load_by_pool.get(pool)
                active, long_count = self.busy[domain], len(protected[domain])
                previous = self.pressure_state.get(domain, {}).get('enabled', False)
                eligible = (utilization is not None and math.isfinite(utilization)
                            and active >= pressure.min_active_vms and long_count >= pressure.min_protected_vms)
                high = eligible and utilization >= pressure.cpu_enter
                self.high_streak[domain] = self.high_streak[domain] + 1 if high else 0
                enabled = bool(eligible and ((previous and utilization > pressure.cpu_exit)
                               or self.high_streak[domain] >= pressure.enter_samples))
                self.pressure_state[domain] = dict(enabled=enabled, at=now)
                # A compact observation records actual low/high exposure, not
                # an assumed classification from workload concurrency alone.
                if enabled != previous or self.poll_count % 20 == 1:
                    state_events.append(dict(domain=domain, enabled=enabled,
                                             cpu_utilization=utilization, active_vms=active,
                                             protected_vms=long_count, high_streak=self.high_streak[domain]))
            keys = [k for k in self.vms if k[1] == 'tool' and (k in self.requests or self.current.get(k))]
        rows = [self._event('pressure', **state) for state in state_events]
        for key in keys:
            with self.key_locks[key]:
                with self.lock:
                    if self.stopped:
                        break
                    target = self._target(key, monotonic())
                    ids = list(self.requests.get(key, {}))
                if self._apply(key, target, reason='poll'):
                    rows.append(self._event('adjust', session_index=key[0], execution_ids=ids,
                                            mask=hex(target or self.full[self.vms[key][0]])))
        # Use the base occupancy sampler, not duration-band promotion.
        from .mpam import CachePartition
        return rows + CachePartition.sample(self)

    def stop(self, cancel):
        with self.lock:
            self.stopped = True
            if cancel:
                self.calls.clear()
                self.decisions.clear()
                self.requests.clear()
                self.long_ids.clear()

    def summary(self):
        return dict(mode='mpam', strategy='pressure_duration_v1', class_policy=self.policy.model_dump(),
                    full_masks=self.full, events=dict(self.events), transitions=dict(self.transitions),
                    pressure_states=dict(self.pressure_state), poll_count=self.poll_count,
                    idle_grace_seconds=self.policy.pressure.idle_grace_seconds)
