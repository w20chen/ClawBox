"""One-entry-per-call LLC containment with explicit repository/class pair evidence.

Candidate rules are research hypotheses, not measured gains. Existing per-VM
resctrl writes are reused; callbacks never queue for an optimization slot.
"""
from time import monotonic
import math

from .mpam import CachePartition, ClassDurationPartition, classify_command
from .mpam_pressure import PressureDurationPartition


class InterferencePartition(PressureDurationPartition):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.config = self.policy.interference
        self.records = {}

    def start(self):
        ClassDurationPartition.start(self)
        try:
            width = next(iter(self.full.values())).bit_count()
            if any(r.ways >= width for r in self.config.rules):
                raise ValueError('MPAM interference restriction must be narrower than full L3')
            for mask, group in self.by_mask.items():
                for domain in self.full:
                    self._mask(domain, mask, group)
                    self.initialized.add((group, domain))
        except BaseException:
            self.close()
            raise

    def _matches(self, record, rule, protected=False):
        classes = rule.protected_classes if protected else rule.restricted_classes
        repos = rule.protected_repositories if protected else rule.restricted_repositories
        return bool(record['classes'] and record['classes'] <= set(classes)
                    and set(rule.required_classes) <= record['classes']
                    and record['repository'] in repos)

    def _remaining(self, record, now):
        seconds = record['seconds']
        return max(0., seconds - (now-record['start'])) if seconds is not None else 0.

    def _beneficiaries(self, key, rule, now):
        domain = self.vms[key][0]
        remaining = {}
        restricted = {r['key'] for r in self.records.values() if r['mask']}
        for record in self.records.values():
            peer = record['key']
            if (peer != key and peer not in restricted and self.vms[peer][0] == domain and not self.current.get(peer, 0)
                    and self._matches(record, rule, protected=True)):
                remaining[peer] = max(remaining.get(peer, 0), self._remaining(record, now))
        return sorted((v for v in remaining.values() if v > 0), reverse=True)

    def _target(self, key, now):
        pending = self.requests.get(key, {})
        # Even known concurrent calls share vCPUs; revoke rather than oscillate.
        if len(pending) != 1:
            for eid in pending:
                self.records[eid]['mask'] = 0
            return 0
        record = self.records[next(iter(pending))]
        if not record['mask']:
            return 0
        rule = record['rule']
        if (self.busy[self.vms[key][0]] < self.config.min_active_vms
                or self._remaining(record, now) <= 0
                or len(self._beneficiaries(key, rule, now)) < self.config.min_protected_vms):
            record['mask'] = 0  # A revoked call never re-enters, even if peers return.
        return record['mask']

    def _choose(self, key, record, now):
        if not record['classes']:
            return None, 'unknown_class'
        if not record['repository']:
            return None, 'unknown_repository'
        if record['seconds'] is None:
            return None, 'prediction_unavailable'
        if len(self.requests[key]) != 1:
            return None, 'concurrent_vm_calls'
        domain = self.vms[key][0]
        if self.busy[domain] < self.config.min_active_vms:
            return None, 'insufficient_coactivity'
        restricted = {r['key'] for r in self.records.values()
                      if r['mask'] and self.vms[r['key']][0] == domain}
        restricted.update(k for k, mask in self.current.items()
                          if mask and self.vms[k][0] == domain)
        if len(restricted) >= self.config.max_restricted_vms:
            return None, 'restriction_budget_full'
        reason = 'no_pair_rule'
        for rule in self.config.rules:
            if not self._matches(record, rule):
                continue
            if rule.evidence == 'candidate' and not self.config.allow_unvalidated:
                reason = 'unvalidated_pair'; continue
            peers = self._beneficiaries(key, rule, now)
            if len(peers) < self.config.min_protected_vms:
                reason = 'no_matching_beneficiaries'; continue
            overlap = min(self._remaining(record, now), peers[self.config.min_protected_vms-1])
            budget = self.config.switch_budget_fraction
            if rule.net_gain_lower_bound is not None:
                budget = min(budget, rule.net_gain_lower_bound/2)
            needed = max(self.config.min_overlap_seconds, 2*self.config.switch_p95_seconds/budget)
            if overlap < needed:
                reason = 'switch_cost_not_amortized'; continue
            return rule, 'paired_containment' if rule.evidence == 'paired' else 'candidate_containment'
        return None, reason

    def acquire(self, index, execution_id, command, *, duration, repository=None):
        seconds = duration['predicted_duration_seconds']
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                                    or not math.isfinite(seconds) or seconds < 0):
            raise ValueError('MPAM requires a finite nonnegative duration prediction')
        classes = classify_command(command, self.policy)
        key = index, 'tool'
        with self.key_locks[key]:
            now = monotonic()
            with self.lock:
                if self.stopped or execution_id in self.calls:
                    raise RuntimeError(f'Invalid MPAM acquisition: {execution_id}')
                pending = self.requests.setdefault(key, {})
                if not pending:
                    self.busy[self.vms[key][0]] += 1
                pending[execution_id] = 0
                self.calls[execution_id] = key
                record = dict(key=key, start=now, seconds=seconds, repository=repository,
                              classes={c.name for c in classes} if classes else set(), mask=0, rule=None)
                self.records[execution_id] = record
                rule, reason = self._choose(key, record, now)
                if rule is not None:
                    record.update(rule=rule, mask=(1 << rule.ways)-1)
                target = self._target(key, now)
                domain = self.vms[key][0]
            changed = self._apply(key, target, reason='admission')
            return self._event('assign', execution_id=execution_id, session_index=index, domain=domain,
                               repository=repository, classes=sorted(record['classes']), reason=reason,
                               rule=rule.name if rule else None, evidence=rule.evidence if rule else None,
                               predicted_duration_seconds=seconds, membership_changed=changed,
                               requested_mask=hex(target or self.full[domain]),
                               mask=hex(target or self.full[domain]),
                               ways=(target or self.full[domain]).bit_count(), release_required=True)

    def release(self, execution_id, *, if_assigned=False):
        with self.lock:
            key = self.calls.get(execution_id)
            if key is None:
                if if_assigned or self.stopped:
                    return
                raise KeyError(execution_id)
        with self.key_locks[key]:
            with self.lock:
                self.calls.pop(execution_id)
                self.records.pop(execution_id)
                pending = self.requests[key]
                del pending[execution_id]
                if not pending:
                    del self.requests[key]
                    self.busy[self.vms[key][0]] -= 1
                target = self._target(key, monotonic())
            self._apply(key, target, reason='release')
            return self._event('release', execution_id=execution_id, domain=self.vms[key][0])

    def sample(self, **_unused):
        with self.lock:
            keys = [key for key, mask in self.current.items() if mask and key[1] == 'tool']
        rows = []
        for key in keys:
            with self.key_locks[key]:
                with self.lock:
                    if self.stopped:
                        break
                    target = self._target(key, monotonic())
                if self._apply(key, target, reason='revoke'):
                    rows.append(self._event('adjust', session_index=key[0], mask=hex(target or self.full[self.vms[key][0]])))
        return rows + CachePartition.sample(self)

    def stop(self, cancel):
        super().stop(cancel)
        if cancel:
            with self.lock:
                self.records.clear()

    def summary(self):
        return dict(mode='mpam', strategy='interference_shared_v1', class_policy=self.policy.model_dump(),
                    full_masks=self.full, events=dict(self.events), transitions=dict(self.transitions),
                    allow_unvalidated=self.config.allow_unvalidated,
                    control='admission-only entry; permanent per-call revocation; no CPU placement changes')
