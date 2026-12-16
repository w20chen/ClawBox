"""Opt-in B candidate: preserve an observed cluster and a bounded idle lease.

Linux last-processor observations are placement hints, not cache residency or
proof of inter-call reuse. All methods run under the caller's session/registry
locks. Original B does not construct this controller.
"""
from pathlib import Path
from time import monotonic

from .spec import ToolCallCpuLocalitySpec
from .topology import parse_cpu_list


def observed_cluster(threads, groups):
    """Require every known vCPU's last processor to belong to one candidate."""
    if not threads:
        return None, {'reason': 'vcpu_identity_unavailable'}
    cpus = []
    try:
        for tid, name in threads:
            stat = Path(f'/proc/{tid}/stat').read_text().rsplit(')', 1)
            if stat[0].split('(', 1)[1] != name:
                return None, {'reason': 'vcpu_identity_changed'}
            cpus.append(int(stat[1].split()[36]))  # proc stat field 39: processor
    except (OSError, ValueError, IndexError):
        return None, {'reason': 'last_cpu_unavailable'}
    group = next((g for g in groups if set(cpus) <= parse_cpu_list(g)), None)
    return group, {'reason': 'common_last_cpu_cluster' if group else 'dispersed_last_cpus',
                   'vcpu_last_cpus': cpus, 'observation': 'last_processor_snapshot_not_residency'}


class BLocality:
    def __init__(self, domain, settings):
        self.domain = domain
        self.settings = ToolCallCpuLocalitySpec.model_validate(settings)
        self.deadlines = {}
        self.cooldowns = {}

    def choose(self, key, groups, available):
        group, info = observed_cluster(self.domain._vcpu_threads.get(key), groups)
        if group is not None and group not in available:
            return None, {**info, 'reason': 'observed_cluster_unavailable', 'observed_cluster': group}
        return group, info

    def cooling(self, key):
        return monotonic() < self.cooldowns.get(key, 0.)

    def expanded(self, key):
        self.deadlines.pop(key, None)
        self.cooldowns[key] = monotonic() + self.settings.cooldown_seconds

    def expire(self, key):
        if key not in self.deadlines or monotonic() < self.deadlines[key]:
            return None
        d = self.domain
        # Clear the lease only after successful restoration. Failure propagates.
        full = d._full_masks[key]
        threads = d._apply_thread_affinity(key[0], key[1], full)
        fine, seconds = d._release_binding_slot(key)
        self.deadlines.pop(key)
        if d._active_calls.get(key):
            d._expanded.add(key)  # no rebind during a remaining inherited call
        else:
            d._full_masks.pop(key, None)
        event = dict(event='tool_call_cpu_placement', action='restore_c0',
                     mode='b', strategy='b-locality-v1', reason='locality_lease_expired',
                     session_index=key[0], from_cpus=fine, to_cpus=full,
                     threads=threads, bound_seconds=seconds)
        d._record_topology_event(event)
        return event

    def release(self, execution_id):
        d = self.domain
        key = d._call_keys[execution_id]
        active, eligible = d._active_calls[key], d._eligible_calls[key]
        # Only completion of an eligible long call creates/renews a lease.
        # Short/unknown calls cannot keep renewing a narrow affinity forever.
        if (key in d._fine_masks and execution_id in eligible
                and not (eligible - {execution_id})):
            self.deadlines[key] = monotonic() + self.settings.idle_hold_seconds
        active.remove(execution_id)
        eligible.discard(execution_id)
        d._call_keys.pop(execution_id)
        event = dict(event='tool_call_cpu_placement', mode='b', strategy='b-locality-v1',
                     action='retain_locality' if key in d._fine_masks else 'complete_full_numa',
                     execution_id=execution_id, session_index=key[0],
                     selected_cpus=d._fine_masks.get(key), active_calls=len(active),
                     eligible_calls=len(eligible), lease_deadline=self.deadlines.get(key))
        if not active:
            d._active_calls.pop(key)
            d._eligible_calls.pop(key)
            d._expanded.discard(key)
            if key not in d._fine_masks:
                d._full_masks.pop(key, None)
        d._record_topology_event(event)
        return event

    def forget(self, key):
        """A replacement VM has no physical-cache continuity with the old one."""
        d = self.domain
        if key in d._fine_masks:
            d._release_binding_slot(key)
        d._full_masks.pop(key, None)
        d._preferred_groups.pop(key, None)
        d._expanded.discard(key)
        self.deadlines.pop(key, None)
        self.cooldowns.pop(key, None)

    def stop(self):
        d = self.domain
        for key in tuple(self.deadlines):
            d._apply_thread_affinity(key[0], key[1], d._full_masks[key], strict=False)
            self.forget(key)
        self.cooldowns.clear()
