"""Single delayed MPAM decision per call, based on host-live ToolKB evidence."""
import math
from time import monotonic

from .mpam import CachePartition
from .spec import MpamClassPolicy


def predicted_profile(pmu, min_samples):
    """Use ToolKB's own match and quantiles. Never classify the shell command here."""
    if not pmu:
        return None, 'no_pmu_prediction'
    ratio = pmu['llc_miss_rate']
    misses = pmu['llc_read_misses_per_cpu_second']
    accesses = pmu['llc_read_accesses_per_cpu_second']
    estimates = (ratio, misses, accesses)
    if any(row['status'] != 'available' for row in estimates):
        return None, 'pmu_unavailable'
    context = ratio['context']
    if (len(context) != 2 or context[0] != 'repo'
            or context[1] not in {'exact_command', 'command_prefix_depth_3', 'command_prefix_depth_4'}
            or any(row['context'] != context for row in estimates)):
        return None, 'weak_pmu_context'
    count = min(row['evidence_count'] for row in estimates)
    if count < min_samples:
        return None, 'insufficient_pmu_samples'
    # Native PMU predictions carry independent medians. Reject inconsistent
    # counters rather than clamping the derived rate into a useful-looking hit rate.
    if not (0 < ratio['p50'] <= ratio['p90'] <= 1
            and 0 < misses['p50'] <= accesses['p50'] < math.inf):
        return None, 'inconsistent_pmu'
    return dict(context=context, samples=count, miss_ratio=ratio['p50'],
                miss_ratio_p90=ratio['p90'], misses_per_cpu_second=misses['p50'],
                hits_per_cpu_second=accesses['p50'] - misses['p50']), None


class PredictivePartition(CachePartition):
    def __init__(self, prefix, policy, emit, *, occupancy_interval=0.):
        self.policy = MpamClassPolicy.model_validate(policy)
        self.config = self.policy.predictive
        super().__init__(prefix, self.config.ways, emit, occupancy_interval=occupancy_interval)
        self.records = {}

    def _remaining(self, record, now):
        seconds = record['seconds']
        return max(0., seconds - (now-record['start'])) if seconds is not None else 0.

    def _predicted_peers(self, record, now):
        # Within a shared LLC, look for actual concurrent users with more
        # predicted hits and a lower miss fraction even at their historical P90.
        src = record['profile']
        domain = self.vms[record['key']][0]
        for eid, other in self.records.items():
            peer, dst = other['key'], other['profile']
            if (not dst or peer == record['key'] or self.vms[peer][0] != domain
                    or now - other['start'] < self.config.confirm_seconds
                    or len(self.requests[peer]) != 1 or other['mask'] or self.current.get(peer)
                    or dst['hits_per_cpu_second'] <= src['hits_per_cpu_second']
                    or src['miss_ratio'] - dst['miss_ratio_p90'] < self.config.min_miss_ratio_gap):
                continue
            remaining = self._remaining(other, now)
            if remaining > 0:
                yield remaining, eid

    def _target(self, key, now):
        pending = self.requests.get(key, {})
        # Even known concurrent calls share vCPUs; revoke rather than oscillate.
        if len(pending) != 1:
            for eid in pending:
                self.records[eid]['mask'] = 0
                self.records[eid].pop('confirm_at', None)
            return 0
        record = self.records[next(iter(pending))]
        if not record['mask']:
            return 0
        supported = any(eid == record['peer_id'] for _, eid in self._predicted_peers(record, now))
        if (self.busy[self.vms[key][0]] < self.config.min_active_vms
                or self._remaining(record, now) <= 0 or not supported):
            record['mask'] = 0  # A revoked call never re-enters, even if peers return.
        return record['mask']

    def _choose(self, key, record, now):
        if not record['profile']:
            return None, record['skip']
        if record['profile']['misses_per_cpu_second'] < self.config.min_misses_per_cpu_second:
            return None, 'low_miss_traffic'
        if not record['repository']:
            return None, 'unknown_repository'
        if record['seconds'] is None:
            return None, 'prediction_unavailable'
        if len(self.requests[key]) != 1:
            return None, 'concurrent_vm_calls'
        if 'confirm_at' not in record:
            if record['seconds'] < self.config.confirm_seconds + self.config.min_overlap_seconds:
                return None, 'short_overlap'
            record['confirm_at'] = now + self.config.confirm_seconds
            return None, 'pending_confirmation'
        domain = self.vms[key][0]
        if self.busy[domain] < self.config.min_active_vms:
            return None, 'insufficient_coactivity'
        restricted = {r['key'] for r in self.records.values()
                      if r['mask'] and self.vms[r['key']][0] == domain}
        restricted.update(k for k, mask in self.current.items()
                          if mask and self.vms[k][0] == domain)
        if len(restricted) >= self.config.max_restricted_vms:
            return None, 'restriction_budget_full'
        remaining, eid = max(self._predicted_peers(record, now), default=(0, None))
        if eid is None:
            return None, 'no_reuse_peer'
        overlap = min(self._remaining(record, now), remaining)
        if overlap < self.config.min_overlap_seconds:
            return None, 'short_overlap'
        record.update(peer_id=eid, overlap=overlap)
        return self.mask, 'predicted_reuse'

    def acquire(self, index, execution_id, *, duration, repository, pmu):
        seconds = duration['predicted_duration_seconds']
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                                    or not math.isfinite(seconds) or seconds < 0):
            raise ValueError('MPAM requires a finite nonnegative duration prediction')
        profile, skip = predicted_profile(pmu, self.config.min_samples)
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
                              profile=profile, skip=skip, mask=0)
                self.records[execution_id] = record
                _, reason = self._choose(key, record, now)
                target = self._target(key, now)
                domain = self.vms[key][0]
            changed = self._apply(key, target, reason='admission')
            return self._event('assign', execution_id=execution_id, session_index=index, domain=domain,
                               repository=repository, reason=reason, pmu_profile=profile,
                               duration_model=duration.get('duration_prediction_model'),
                               predicted_duration_seconds=seconds, membership_changed=changed,
                               requested_mask=hex(target or self.full[domain]),
                               mask=hex(target or self.full[domain]),
                               ways=(target or self.full[domain]).bit_count(), release_required=True)

    def release(self, execution_id):
        with self.lock:
            key = self.calls.get(execution_id)
            if key is None:
                if self.stopped:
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

    def sample(self):
        with self.lock:
            keys = {key: None for key, mask in self.current.items() if mask and key[1] == 'tool'}
            now = monotonic()
            keys.update((r['key'], eid) for eid, r in self.records.items()
                        if 'confirm_at' in r and now >= r['confirm_at'])
        rows = []
        for key, eid in keys.items():
            with self.key_locks[key]:
                with self.lock:
                    if self.stopped:
                        break
                    now = monotonic()
                    if eid is not None:
                        record = self.records.get(eid)
                        if not record or 'confirm_at' not in record:
                            continue
                        mask, reason = self._choose(key, record, now)
                        del record['confirm_at']  # One attempt even if no peer or no room.
                        if mask is not None:
                            record['mask'] = mask
                    target = self._target(key, now)
                    domain = self.vms[key][0]
                changed = self._apply(key, target, reason='confirm' if target else 'revoke')
                if eid is not None:
                    rows.append(self._event('predictive_decision', session_index=key[0], domain=domain,
                                            execution_id=eid, reason=reason, membership_changed=changed,
                                            peer_execution_id=record.get('peer_id'),
                                            predicted_overlap_seconds=record.get('overlap'),
                                            ways=(target or self.full[domain]).bit_count()))
                elif changed:
                    rows.append(self._event('adjust', session_index=key[0], mask=hex(target or self.full[domain])))
        return rows + self._sample_occupancy()

    def stop(self, cancel):
        with self.lock:
            self.stopped = True
            if cancel:
                self.calls.clear()
                self.requests.clear()
                self.records.clear()
                self.busy.clear()

    def summary(self):
        return dict(mode='mpam', strategy='clawtune-predictive-v1',
                    class_policy=self.policy.model_dump(), full_masks=self.full,
                    events=dict(self.events), transitions=dict(self.transitions))
