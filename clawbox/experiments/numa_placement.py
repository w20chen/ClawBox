"""Compute placement using the existing atomic memory-admission coordinators.

CPU commitments are offered vCPUs, never measured utilization. Memory claims
belong exclusively to PolicyCoordinator/DemandLedger and are consumed by the
worker's normal VM creation path.
"""
from __future__ import annotations

from pathlib import Path
from threading import Semaphore
from .control_timing import operation, span, timed_lock
import time

from .policy import AdmissionTimeout
from .topology import parse_cpu_list

MIB = 1024**2


class CpuMonitor:
    def __init__(self, cpus, *, proc=Path('/proc'), interval=.2):
        self.cpus = {key: parse_cpu_list(value) for key, value in cpus.items()}
        self.proc = proc
        self.interval = interval
        self.previous = None
        self.last = 0.0
        self.values = {key: {'cpu_utilization': None, 'scheduling_pressure': None} for key in cpus}
        self.sample()

    def sample(self):
        now = time.monotonic()
        if now - self.last < self.interval:
            return self.values
        stat = {}
        for line in (self.proc/'stat').read_text().splitlines():
            fields = line.split()
            if fields[0].startswith('cpu') and fields[0][3:].isdigit():
                values = list(map(int, fields[1:9]))  # guest time is already in user/nice
                stat[int(fields[0][3:])] = (sum(values), values[3] + values[4])
        scheduling = {}
        enabled = self.proc/'sys/kernel/sched_schedstats'
        if enabled.exists() and enabled.read_text().strip() == '1':
            for line in (self.proc/'schedstat').read_text().splitlines():
                fields = line.split()
                if fields[0].startswith('cpu') and fields[0][3:].isdigit() and len(fields) >= 10:
                    scheduling[int(fields[0][3:])] = (int(fields[7]), int(fields[8]))
        sample = {}
        for key, cpus in self.cpus.items():
            if not cpus <= stat.keys():
                raise RuntimeError(f'configured CPUs missing from /proc/stat: {key}')
            total = sum(stat[c][0] for c in cpus)
            idle = sum(stat[c][1] for c in cpus)
            run_wait = (tuple(sum(scheduling[c][i] for c in cpus) for i in (0, 1))
                        if cpus <= scheduling.keys() else None)
            sample[key] = total, idle, run_wait
            old = self.previous.get(key) if self.previous else None
            utilization = pressure = None
            if old and total > old[0] and idle >= old[1]:
                utilization = max(0., min(1., 1 - (idle-old[1])/(total-old[0])))
            if old and old[2] is not None and run_wait is not None:
                run, wait = (run_wait[i]-old[2][i] for i in (0, 1))
                if run >= 0 and wait >= 0 and run+wait > 0:
                    pressure = wait/(run+wait)
            self.values[key] = {'cpu_utilization': utilization, 'scheduling_pressure': pressure}
        self.previous, self.last = sample, now
        return self.values


class SessionPlacement:
    """Choose and reserve under the shared admission lock; keep placement stable."""
    def __init__(self, domains, *, cpu_overcommit, monitor, emit):
        self.domains = domains
        self.monitor = monitor
        self.emit = emit
        self.condition = next(iter(domains.values())).coordinator.demand.condition
        self.capacity = {key: len(parse_cpu_list(d.cpus))*cpu_overcommit for key, d in domains.items()}
        self.sessions = {}
        self.suspended = {}
        self.waiting = set()
        self.session_placement_count = 0
        self.same_template_colocations = 0
        self.template_affinity_decisions = 0
        self.template_affinity_changes = 0
        self._memory_feedback = {}
        # A session waiting for capacity repeatedly releases the admission
        # condition, but 1,280 simultaneous waiters create a wake-up herd that
        # can starve release and telemetry for minutes. At most one fixed
        # waiter per domain, or one load-aware waiter per domain, needs to rank
        # the same state. This gate is not held by release paths.
        self._fixed_placement_gates = {
            key: Semaphore(1) for key in domains
        }
        self._load_placement_gate = Semaphore(max(1, len(domains)))

    @operation('placement.ranking_memory')
    def _placement_memory(self, key, memory_mib):
        # Ranking shares the CPU monitor's 200-ms observation cadence. Do not
        # resample every active claim for every waiting session under the same
        # lock. acquire() below still checks current memory before reserving.
        now = time.monotonic()
        cache_key = key, memory_mib
        cached = self._memory_feedback.get(cache_key)
        if cached is None or now-cached[0] >= .2:
            c = self.domains[key].coordinator
            # Ranking needs a conservative pressure estimate, not a second
            # exact scan of every VM's kernel counters under the global lock.
            # _pressure_reasons resolves exact demand when the upper bound
            # would block; c.acquire rechecks atomically before committing.
            cached = (now, c.physical_sample()[0], c.demand.pending_upper_bound(c.demand_scope),
                      c._pressure_reasons(memory_mib*MIB+c.startup_headroom_bytes))
            self._memory_feedback[cache_key] = cached
        return cached

    def acquire(self, session_id, *, vcpus, memory_mib, timeout, fixed=None,
                template_id=None, template_aware=False,
                template_sharing_supported=False, balance_slack=0.10):
        with timed_lock(self.condition, 'placement.condition'):
            if session_id in self.sessions or session_id in self.waiting:
                raise RuntimeError(f'duplicate session placement: {session_id}')
            self.waiting.add(session_id)
        try:
            gate = (
                self._fixed_placement_gates[fixed]
                if fixed is not None else self._load_placement_gate
            )
            gate_started = time.monotonic()
            if not gate.acquire(timeout=timeout):
                raise AdmissionTimeout(
                    f'NUMA placement arbitration timed out for {session_id}'
                )
            try:
                return self._acquire(
                    session_id, vcpus=vcpus, memory_mib=memory_mib,
                    timeout=max(0., timeout - (time.monotonic() - gate_started)),
                    fixed=fixed, template_id=template_id,
                    template_aware=template_aware,
                    template_sharing_supported=template_sharing_supported,
                    balance_slack=balance_slack,
                )
            finally:
                gate.release()
        finally:
            with timed_lock(self.condition, 'placement.condition'):
                self.waiting.remove(session_id)

    def _acquire(self, session_id, *, vcpus, memory_mib, timeout, fixed=None,
                 template_id=None, template_aware=False,
                 template_sharing_supported=False, balance_slack=0.10):
        started = time.monotonic()
        keys = [fixed] if fixed is not None else list(self.domains)
        if not any(vcpus <= self.capacity[k] for k in keys):
            raise ValueError('VM pair exceeds placement CPU capacity; increase execution.placement_cpu_overcommit or compute CPUs')
        if not any(
            memory_mib * MIB + self.domains[k].coordinator.operation_headroom_bytes
            <= self.domains[k].coordinator.budget_bytes
            for k in keys
        ):
            raise ValueError(
                'VM pair plus policy operation headroom exceeds placement memory budget; '
                + ('increase the eligible compute-node capacity'
                   if any(self.domains[k].coordinator.resident_capacity_accounting for k in keys)
                   else 'increase the eligible compute-node HIGH watermark')
            )
        while True:
            with timed_lock(self.condition, 'placement.condition'):
                remaining = timeout-(time.monotonic()-started)
                if remaining <= 0:
                    raise AdmissionTimeout(f'NUMA placement timed out for {session_id}')
                with span('placement.cpu_sample'):
                    cpu = self.monitor.sample()
                candidates = []
                for key in keys:
                    domain = self.domains[key]
                    c = domain.coordinator
                    offered = sum(
                        item[1] for item in self.sessions.values() if item[0] == key
                    )
                    if offered+vcpus > self.capacity[key]:
                        continue
                    sampled_at, used, pending, reasons = self._placement_memory(key, memory_mib)
                    memory_pressure = (used+pending+memory_mib*MIB+c.operation_headroom_bytes)/c.budget_bytes
                    measured = [v for v in cpu[key].values() if v is not None]
                    cpu_pressure = max([offered/self.capacity[key], *measured])
                    if c.creation_watermark_blocked():
                        reasons += ('local_high_hysteresis',)
                    same_template_peers = sum(
                        item[0] == key and item[2] == template_id
                        for item in self.sessions.values()
                    ) if template_id else 0
                    evidence = dict(cpu[key], offered_vcpus=offered, cpu_capacity=self.capacity[key],
                                    resident_bytes=used, outstanding_bytes=pending,
                                    memory_budget_bytes=c.budget_bytes, safety_reasons=list(reasons),
                                    feedback_sample_age_seconds=max(0,time.monotonic()-sampled_at))
                    evidence['outstanding_bytes_kind'] = 'nominal_upper_bound'
                    evidence.update(
                        template_id=template_id,
                        same_template_peers=same_template_peers,
                        template_sharing_supported=template_sharing_supported,
                    )
                    candidates.append((bool(reasons), (cpu_pressure+memory_pressure)/2, key, evidence))
                if not candidates:
                    with span('placement.cpu_capacity_wait'):
                        self.condition.wait(min(.2, remaining))
                    continue
                # A feasible node always wins. With none feasible, use the
                # existing admission queue/reclamation briefly, then resample
                # all nodes rather than permanently waiting on one domain.
                feasible = [item for item in candidates if not item[0]]
                ranked = feasible or candidates
                # Compare both choices on the same observation, before reserving CPU.
                ordinary = min(ranked, key=lambda item: item[:3])
                _, best_pressure, ordinary_key, _ = ordinary
                affinity_applied = bool(
                    fixed is None and template_aware and template_id
                    and template_sharing_supported and feasible
                )
                if affinity_applied:
                    balanced = [
                        item for item in feasible
                        if item[1] <= best_pressure + balance_slack
                    ]
                    _, score, key, evidence = min(
                        balanced,
                        key=lambda item: (
                            -item[3]["same_template_peers"],
                            item[1], item[2],
                        ),
                    )
                else:
                    _, score, key, evidence = ordinary
                changed = key != ordinary_key
                colocated = evidence["same_template_peers"] > 0
                c = self.domains[key].coordinator
                self.sessions[session_id] = key, vcpus, template_id
            try:
                admission_info = {}
                c.acquire(session_id, memory_mib, remaining, wait_class='create', admission_info=admission_info,
                          blocked_head_timeout_s=.2)
            except AdmissionTimeout:
                with self.condition:
                    self.sessions.pop(session_id)
                    self.condition.notify_all()
                continue
            except BaseException:
                with self.condition:
                    self.sessions.pop(session_id)
                    self.condition.notify_all()
                raise
            try:
                with self.condition:
                    self._memory_feedback.clear()  # The new claim changes ranking immediately.
                self.emit({'event':'session_placement', 'session_id':session_id, 'compute_domain':key,
                           'after_pause_session':admission_info.get('after_pause_session'),
                           'score':score, 'wait_seconds':time.monotonic()-started,
                           'without_affinity_domain': ordinary_key,
                           'without_affinity_score': best_pressure,
                           'same_template_colocated': colocated,
                           'template_affinity_changed': changed,
                           'template_aware_requested':template_aware,
                           'template_affinity_applied':affinity_applied,
                           'template_affinity_reason':(
                               'disabled' if not template_aware else
                               'fixed_placement' if fixed is not None else
                               'no_template' if not template_id else
                               'sharing_not_verified' if not template_sharing_supported else
                               'no_feasible_node' if not feasible else
                               'changed_node' if changed else 'same_choice'
                           ),
                           'candidates':{item[2]:item[3] for item in candidates}, **evidence})
            except BaseException:
                c.release(session_id, memory_mib, wait_class='create')
                c.release_resident_capacity(session_id)
                with self.condition:
                    self.sessions.pop(session_id)
                    self.condition.notify_all()
                raise
            # Count committed placements only. Admission can time out and retry.
            with self.condition:
                self.session_placement_count += 1
                self.same_template_colocations += int(colocated)
                self.template_affinity_decisions += int(affinity_applied)
                self.template_affinity_changes += int(changed)
            return key

    def sample(self, *, memory_by_domain=None, queue_by_domain=None,
               blocking=True):
        if not self.condition.acquire(blocking=blocking):
            return {
                key: {"measurement": "unavailable_admission_lock_busy"}
                for key in self.domains
            }
        try:
            cpu = self.monitor.sample()
            captured = time.monotonic()
            sessions = {key: tuple(d.coordinator._sessions.values()) for key,d in self.domains.items()}
            counters = {key: dict(
                    waiting_sessions_global=len(self.waiting),
                    admitted_sessions=sum(item[0] == key for item in self.sessions.values()),
                ) for key,d in self.domains.items()}
            evidence_by_domain = {
                key: domain.coordinator.demand.pending_evidence(
                    domain.coordinator.demand_scope
                )
                for key, domain in self.domains.items()
            }
        finally:
            self.condition.release()
        # Reporting must not hold admission while kernel reads or a lifecycle
        # transition is in progress. Claim membership/baselines are snapshotted.
        result = {}
        for key,domain in self.domains.items():
            c = domain.coordinator
            resident = (memory_by_domain[key] if memory_by_domain is not None
                        else c.physical_sample()[0])
            evidence = evidence_by_domain[key]
            pending = evidence['outstanding_bytes']
            queue = queue_by_domain[key] if queue_by_domain is not None else c.queue_snapshot()
            result[key] = dict(cpu[key], **counters[key], **queue, **evidence, resident_bytes=resident,
                remaining_budget_bytes=c.budget_bytes-resident-pending if pending is not None else None,
                cpu_psi=None, bandwidth_utilization=None,
                running_vms=sum(int(s.lifecycle.resident)+int(s.runtime_lifecycle is not None and s.runtime_lifecycle.resident)
                                for s in sessions[key]),
                resident_pairs=sum(bool(s.lifecycle.resident and s.runtime_lifecycle is not None and s.runtime_lifecycle.resident)
                                   for s in sessions[key]),
                resident_sessions=sum(bool(s.lifecycle.resident or (s.runtime_lifecycle is not None and s.runtime_lifecycle.resident))
                                      for s in sessions[key]),
                observation_seconds=time.monotonic()-captured)
        return result

    def release(self, session_id):
        with self.condition:
            self.sessions.pop(session_id, None)
            self.suspended.pop(session_id, None)
            self._memory_feedback.clear()
            self.condition.notify_all()

    def suspend_pair(self, session_id, *, tool, runtime):
        """Release offered CPU only once both native roles are confirmed paused."""
        with self.condition:
            for vm in (tool, runtime):
                state = getattr(vm, '_state', None)
                if getattr(state, 'value', state) != 'swapped':
                    return False
            item = self.sessions.pop(session_id, None)
            if item is None:
                return session_id in self.suspended
            self.suspended[session_id] = item
            self._memory_feedback.clear()
            self.condition.notify_all()
        self.emit({'event': 'session_cpu_lease_released', 'session_id': session_id,
                   'compute_domain': item[0], 'vcpus': item[1],
                   'reason': 'both_swapped'})
        return True

    def resume_cpu(self, session_id, target, *, timeout):
        """Reserve the complete pair once; memory stays in DemandLedger.restore."""
        started = time.monotonic()
        with self.condition:
            existing = self.sessions.get(session_id)
            if existing is not None:
                if existing[0] != target:
                    raise RuntimeError('cannot move a resident CPU lease')
                return 0.0
            old = self.suspended[session_id]
            if old[1] > self.capacity[target]:
                raise ValueError('restored pair exceeds target CPU capacity')
            while True:
                existing = self.sessions.get(session_id)
                if existing is not None:
                    if existing[0] != target:
                        raise RuntimeError('concurrent resume selected a different target')
                    return time.monotonic() - started
                offered = sum(item[1] for item in self.sessions.values() if item[0] == target)
                if offered + old[1] <= self.capacity[target]:
                    break
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise AdmissionTimeout(f'CPU restore lease timed out for {session_id}')
                self.condition.wait(min(.2, remaining))
            self.sessions[session_id] = (target, old[1], old[2])
            self.suspended.pop(session_id)
            self._memory_feedback.clear()
        waited = time.monotonic() - started
        self.emit({'event': 'session_cpu_lease_acquired', 'session_id': session_id,
                   'compute_domain': target, 'vcpus': old[1], 'wait_seconds': waited})
        return waited

    def resume_candidates(self, session_id, *, memory_mib, speculative=False):
        """Current hard capacity and measured queue evidence, without future replay."""
        with self.condition:
            item = self.suspended.get(session_id) or self.sessions[session_id]
            result = {}
            for key, domain in self.domains.items():
                c = domain.coordinator
                offered = sum(row[1] for sid, row in self.sessions.items()
                              if row[0] == key and sid != session_id)
                sampled_at, used, pending, reasons = self._placement_memory(key, memory_mib)
                # Restore does not allocate the one-time creation headroom.
                reasons = c._pressure_reasons(memory_mib*MIB,
                    restore_headroom=c.restore_headroom('restore', speculative))
                queue = c.restore_queue_observation(session_id, memory_mib, speculative=speculative)
                waits = c._lifecycle_wait_samples['restore']
                # Historical admitted restore waits provide a causal estimate.
                # With no measured waits, blocked capacity is unknown, not zero.
                blocked = offered + item[1] > self.capacity[key] or bool(reasons) or queue['blocked']
                estimate = (sum(waits[-32:]) / len(waits[-32:]) if waits else None)
                result[key] = {
                    'eligible': item[1] <= self.capacity[key]
                                and memory_mib*MIB+c.operation_headroom_bytes <= c.budget_bytes,
                    'blocked': blocked, 'offered_vcpus': offered,
                    'restore_admission_queue': queue,
                    'cpu_capacity': self.capacity[key], 'safety_reasons': list(reasons),
                    'resource_wait_seconds': estimate if blocked else 0.0,
                    'resource_wait_source': 'observed_restore_wait_mean_last32' if blocked and waits
                                            else 'unknown' if blocked else 'currently_available',
                    'resident_bytes': used, 'outstanding_nominal_bytes': pending,
                    'sample_age_seconds': max(0., time.monotonic()-sampled_at),
                }
            return result
