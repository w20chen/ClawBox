"""Pressure feedback and bounded controls; admission and lifecycle own execution.

All event IDs are local to one run. Completed IDs are tombstones: a delayed
start cannot resurrect an execution. No replay oracle is consumed here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from threading import Event, RLock, Thread
import time

from .control_timing import timed_lock
from .spec_types import RuntimeControl

MIB = 1024 ** 2


class Phase(StrEnum):
    TOOL_ACTIVE = 'TOOL_ACTIVE'
    LLM_WAITING = 'LLM_WAITING'
    READY = 'READY'
    TRANSITION = 'TRANSITION'
    INACTIVE = 'INACTIVE'


@dataclass
class VMState:
    session: str
    role: str
    group: Path
    node: int | None
    sandbox: str = ''
    generation: int = 0
    phase: Phase = Phase.TRANSITION
    active: set[str] = field(default_factory=set)
    pending: set[str] = field(default_factory=set)
    finished: set[str] = field(default_factory=set)
    waits: set[str] = field(default_factory=set)
    responses: set[str] = field(default_factory=set)
    latest_event: str = 'registered'
    current_bytes: int = 0
    saved: dict[str, str] = field(default_factory=dict)
    previous: dict = field(default_factory=dict)
    action_since: float | None = None
    cooldown_until: float = 0
    modified: set[str] = field(default_factory=set)
    control_revision: int = 0

    def refresh(self):
        self.phase = (Phase.TOOL_ACTIVE if self.active else Phase.READY if self.pending
                      else Phase.LLM_WAITING if self.waits else Phase.INACTIVE)


def counters(path: Path) -> dict[str, int]:
    return {k: int(v) for k, v in (line.split() for line in path.read_text().splitlines())}


def psi(path: Path) -> int | None:
    if not path.exists():
        return None
    line = next(row for row in path.read_text().splitlines() if row.startswith('some '))
    return int(dict(item.split('=') for item in line.split()[1:])['total'])


def locate_cgroup(sandbox_id: str, parent: Path, proc: Path = Path('/proc')) -> Path:
    for p in proc.iterdir():
        if not p.name.isdigit():
            continue
        try:
            argv = (p/'cmdline').read_bytes().split(b'\0')
            if b'-id' not in argv or argv[argv.index(b'-id')+1] != sandbox_id.encode():
                continue
            if not any(x.endswith(b'containerd-shim-cube-rs') for x in argv):
                continue
            relative = next(line[3:] for line in (p/'cgroup').read_text().splitlines() if line.startswith('0::'))
            group = Path('/sys/fs/cgroup')/relative.lstrip('/')
            group = group.resolve()
            if group == parent.resolve() or not group.is_relative_to(parent.resolve()):
                raise RuntimeError('Cube VM is outside the configured memory domain')
            return group
        except (FileNotFoundError, ProcessLookupError):
            continue
    raise RuntimeError(f'no owned Cube VMM cgroup found for {sandbox_id}')


def verify_leaf_controls(group, *, cpu_idle=False):
    group = Path(group)
    saved = {name: (group / name).read_text().strip()
             for name in ('cpu.weight', 'memory.low', 'memory.high')}
    if cpu_idle and (group/'cpu.idle').read_text().strip() != '1':
        raise RuntimeError(f'Expected idle CPU group at {group}')
    expected_weight = saved['cpu.weight'] if cpu_idle else '100'
    if saved != {'cpu.weight': expected_weight, 'memory.low': '0', 'memory.high': 'max'}:
        raise RuntimeError(f'VM leaf has nondefault controls: {group}')
    return saved


def read_domain_oom_kills(group):
    # Hierarchical memory.events includes descendants even after VM teardown.
    return counters(Path(group) / 'memory.events')['oom_kill']


class PressureControl:
    def __init__(self, parent, *, mode, options, interval=.5, emit=lambda _: None):
        self.parent = Path(parent)
        self.mode = RuntimeControl(mode)
        self.options = options
        self.interval = interval
        self.emit = emit
        self.lock = RLock()
        # Registry only. Never wait for a session or do cgroup I/O
        # while holding this lock. Stable session locks also serialize both
        # roles across generation changes and late model/tool callbacks.
        self.session_locks = {}
        self.vms = {}
        self.domains = {}
        self.stop_event = Event()
        self.thread = None
        self.error = None
        self.stats = {'polls': 0, 'poll_seconds': 0., 'memory_protections': 0,
                      'rollbacks': 0}
        self.provenance = {'backend': self.mode.value, 'mapping': 'stable_flat_per_vm',
                           'memory_protection_enabled': True, **options.model_dump()}
        self.last_pressure = {}
        self.parent_previous = None

    @contextmanager
    def _session_state(self, session):
        # Entries are never removed or replaced during an arm. Existing
        # sessions need only their own stable lock, including the poller.
        lock = self.session_locks.get(session)
        if lock is None:
            with timed_lock(self.lock, 'pressure.state'):
                lock = self.session_locks.setdefault(session, RLock())
        with timed_lock(lock, 'pressure.session'):
            yield

    def _snapshot(self):
        with timed_lock(self.lock, 'pressure.state'):
            return tuple(self.vms.values()), dict(self.domains)

    def _restore_all(self, error=None):
        vms, _ = self._snapshot()
        for vm in vms:
            with self._session_state(vm.session):
                if self.vms.get((vm.session, vm.role)) is not vm:
                    continue
                try:
                    self._restore(vm)
                except Exception as exc:
                    if error is None:
                        raise
                    error.add_note(str(exc))

    def _psi(self, group, resource):
        path = group / f'{resource}.pressure'
        value = psi(path)
        if value is None:
            raise RuntimeError(
                f'{resource} PSI is required by the enabled runtime control: missing {path}. '
                'Enable PSI on the host (CONFIG_PSI=y; boot with psi=1 if disabled by default), '
                'reboot and verify the cgroup pressure files, or explicitly disable the '
                'corresponding runtime mechanism in the experiment configuration.')
        return value

    def register(self, session, role, group, node, coordinator, *, cpu_idle=False):
        with self._session_state(session):
            previous = self.vms.get((session, role))
            if previous is not None:
                self._restore(previous)
            vm = VMState(session, role, Path(group), node)
            if role == 'tool':
                self._psi(vm.group, 'memory')
            vm.saved = verify_leaf_controls(vm.group, cpu_idle=cpu_idle)
            if previous is not None:
                previous.group = vm.group
                previous.node = vm.node
                previous.saved = vm.saved
                previous.previous.clear()
                vm = previous
            with timed_lock(self.lock, 'pressure.state'):
                self.vms[session, role] = vm
                self.domains[session] = coordinator

    def generation(self, session, role, sandbox):
        with self._session_state(session):
            vm = self.vms[session, role]
            self._restore(vm)
            vm.generation += 1
            vm.sandbox = sandbox
            vm.previous.clear()
            vm.cooldown_until = time.monotonic() + self.options.cooldown_seconds
            vm.refresh()
            vm.latest_event = 'vmm_verified'
            event = {'event': 'pressure_vm_generation', 'session_id': session,
                     'role': role, 'generation': vm.generation, 'sandbox_id': sandbox,
                     'cgroup': str(vm.group), 'node': vm.node}
        self.emit(event)

    def transition(self, session, role):
        with self._session_state(session):
            vm = self.vms[session, role]
            self._restore(vm)
            vm.phase = Phase.TRANSITION

    def event(self, session, kind, identifier):
        with self._session_state(session):
            for role in ('runtime', 'tool'):
                vm = self.vms.get((session, role))
                if vm is None:
                    continue
                if kind == 'model_start' and identifier not in vm.responses:
                    vm.waits.add(identifier)
                elif kind == 'model_end':
                    vm.responses.add(identifier)
                    vm.waits.discard(identifier)
                elif role == 'tool':
                    if kind == 'ready' and identifier not in vm.finished:
                        vm.pending.add(identifier)
                    elif kind == 'start' and identifier in vm.pending and identifier not in vm.finished:
                        vm.pending.discard(identifier)
                        vm.active.add(identifier)
                    elif kind == 'complete':
                        vm.finished.add(identifier)
                        vm.active.discard(identifier)
                        vm.pending.discard(identifier)
                vm.latest_event = f'{kind}:{identifier}'
                vm.refresh()
                # End-of-tool/model conditions must remove biases immediately.
                if kind in ('complete', 'model_end'):
                    self._restore(vm)

    def unregister(self, session):
        with self._session_state(session):
            for role in ('runtime', 'tool'):
                with timed_lock(self.lock, 'pressure.state'):
                    vm = self.vms.pop((session, role), None)
                if vm:
                    self._restore(vm)
            with timed_lock(self.lock, 'pressure.state'):
                self.domains.pop(session, None)

    def _restore(self, vm):
        if vm.action_since is not None:
            vm.cooldown_until = max(vm.cooldown_until, time.monotonic() + self.options.cooldown_seconds)
        if vm.modified:
            path = vm.group / 'memory.low'
            if path.exists():
                path.write_text(vm.saved['memory.low'])
                vm.control_revision += 1
                self.stats['rollbacks'] += 1
            vm.modified.clear()
        vm.action_since = None

    def _sample(self, vm, now):
        stat = counters(vm.group / 'memory.stat')
        current = int((vm.group / 'memory.current').read_text())
        sample = {'at': now, 'memory_psi': self._psi(vm.group, 'memory'),
                  'scan': stat.get('pgscan', 0)}
        previous = vm.previous
        vm.previous = sample
        vm.current_bytes = current
        dt = now - previous.get('at', now)
        def stalled(key):
            return (dt > 0 and sample[key] is not None and previous.get(key) is not None
                    and (sample[key] - previous[key]) / (dt * 1e6) >= self.options.psi_ratio)
        return {'reclaim': stalled('memory_psi') and sample['scan'] > previous.get('scan', sample['scan']),
                'working_set': min(current, stat.get('anon', 0) + stat.get('active_file', 0)),
                'current_bytes': current, 'stat': stat,
                'memory_psi_total': sample['memory_psi']}

    def poll(self):
        began = time.monotonic()
        parent_sample = (began, self._psi(self.parent, 'memory'),
                         counters(self.parent / 'memory.stat').get('pgscan', 0))
        previous = self.parent_previous
        self.parent_previous = parent_sample
        reclaim_contended = bool(previous and parent_sample[1] is not None and previous[1] is not None
            and began > previous[0] and parent_sample[2] > previous[2]
            and (parent_sample[1] - previous[1]) / ((began - previous[0]) * 1e6) >= self.options.psi_ratio)
        # Never hold our lock while acquiring the admission lock.
        lock_requested_ns = time.monotonic_ns()
        with timed_lock(self.lock, 'pressure.state'):
            lock_acquired_ns = time.monotonic_ns()
            vms = tuple(self.vms.values())
            domains = dict(self.domains)
            lock_finished_ns = time.monotonic_ns()
        feedback = {coordinator: coordinator.resource_feedback()
                    for coordinator in set(domains.values())}
        protection_left = int(self.options.protection_budget_mib * MIB)
        for vm in vms:
            actions = []
            with self._session_state(vm.session):
                # unregister/restore may have replaced the leaf since the
                # registry snapshot. The session lock protects generation and
                # all cgroup accesses until this leaf's action is finished.
                if self.vms.get((vm.session, vm.role)) is not vm:
                    continue
                domain = domains.get(vm.session)
                signal = feedback.get(domain, {})
                blocked = signal.get('memory_blocked', False)
                previous_pressure = self.last_pressure.get(domain, 0)
                if blocked:
                    self.last_pressure[domain] = began
                contended = blocked or reclaim_contended or began - previous_pressure < self.options.exit_hysteresis_seconds
                if vm.role != 'tool' or vm.phase is not Phase.TOOL_ACTIVE:
                    self._restore(vm)
                    continue
                if not contended:
                    self._restore(vm)
                    vm.previous.clear()
                    continue
                # Active leaves only: no per-request scans or reads of idle VMs.
                sample = self._sample(vm, began)
                if (not contended or began < vm.cooldown_until
                        or (vm.action_since is not None
                            and began - vm.action_since >= self.options.action_window_seconds)):
                    if vm.action_since is not None:
                        vm.cooldown_until = began + self.options.cooldown_seconds
                    self._restore(vm)
                    continue
                low = 0
                if sample['reclaim']:
                    low = min(sample['working_set'], protection_left)
                    protection_left -= low
                path = vm.group / 'memory.low'
                if path.read_text().strip() != str(low):
                    vm.modified.add('memory.low')
                    path.write_text(str(low))
                    vm.control_revision += 1
                    self.stats['memory_protections'] += int(low > 0)
                    actions.append({'event': 'pressure_control_action', 'session_id': vm.session,
                                    'generation': vm.generation, 'control': 'memory.low', 'value': str(low),
                                    'phase': vm.phase.value, 'feedback': signal, 'sample': sample})
                if low:
                    vm.action_since = vm.action_since or began
                else:
                    if vm.action_since is not None:
                        vm.cooldown_until = began + self.options.cooldown_seconds
                    vm.action_since = None
            for action in actions:
                self.emit(action)
        self.stats['polls'] += 1
        self.stats['poll_seconds'] += time.monotonic() - began
        self.emit({'event': 'pressure_poll_timing', 'start_ns': int(began * 1e9),
                   'lock_requested_ns': lock_requested_ns,
                   'lock_acquired_ns': lock_acquired_ns, 'lock_finished_ns': lock_finished_ns,
                   'completed_ns': time.monotonic_ns(), 'vm_count': len(vms)})

    def check(self):
        if self.error:
            raise RuntimeError('pressure controller failed; controls restored') from self.error
        if self.stop_event.is_set():
            raise RuntimeError('pressure controller stopped')

    def check_prerequisites(self):
        self._psi(self.parent, 'memory')

    def start(self):
        self.check_prerequisites()
        self.emit({'event': 'runtime_memory_started', **self.provenance})
        if not self.mode.adaptive:
            return
        def run():
            try:
                while not self.stop_event.wait(self.interval):
                    self.poll()
            except Exception as exc:
                self.error = exc
                self._restore_all(exc)
        self.thread = Thread(target=run, name='pressure-progress', daemon=True)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)
            if self.thread.is_alive():
                raise RuntimeError('pressure controller did not stop')
        self._restore_all()
        self.emit({'event': 'runtime_memory_stopped', **self.provenance, **self.stats})
        if self.error:
            raise RuntimeError('pressure controller failed') from self.error
