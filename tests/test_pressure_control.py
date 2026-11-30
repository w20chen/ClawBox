from experiment_fixtures import policy as fixture_policy
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
import time

import pytest

from clawbox.experiments.pressure import PressureControl, Phase, MIB
from clawbox.experiments.spec import PressureControlSpec
from clawbox.experiments.spec_types import RuntimeControl
from clawbox.experiments.policy import PolicyCoordinator, AdmissionRequest
from clawbox.experiments.policy_control import _Session


class Feedback:
    blocked = True

    def resource_feedback(self):
        return {'memory_blocked': self.blocked}


def sample(group, tick=0):
    for name, value in {
        'memory.stat': f'anon {128*MIB}\nactive_file 0\npgscan {tick*100}\n',
        'memory.current': str(128*MIB), 'memory.events.local': 'oom_kill 0\n',
        'memory.pressure': f'some avg10=0.00 total={tick*500000}\n',
        'cpu.pressure': f'some avg10=0.00 total={tick*500000}\n',
        'cpu.stat': f'usage_usec {tick*500000}\n', 'cpuset.mems.effective': '0',
    }.items():
        (group/name).write_text(value)


def control(tmp_path, mode='adaptive_joint', *, options=None, **flags):
    sample(tmp_path)
    controller = PressureControl(tmp_path, mode=mode, options=options or PressureControlSpec(cooldown_seconds=.01), **flags)
    domain = Feedback()
    for role in ('runtime', 'tool'):
        leaf = tmp_path/role
        leaf.mkdir()
        sample(leaf)
        for name, value in {'cpu.weight': '100', 'memory.low': '0', 'memory.high': 'max'}.items():
            (leaf/name).write_text(value)
        controller.register('s', role, leaf, 0, domain)
        controller.generation('s', role, 'vm-'+role)
        controller.vms['s', role].cooldown_until = 0
    return controller, domain


def advance(controller, tmp_path, monkeypatch, tick):
    monkeypatch.setattr('clawbox.experiments.pressure.time.monotonic', lambda: 100+tick)
    for path in (tmp_path, tmp_path/'tool', tmp_path/'runtime'):
        sample(path, tick)
    controller.poll()


def test_ordering_roles_and_generation(tmp_path):
    c, _ = control(tmp_path)
    c.event('s', 'model_end', 'm')
    c.event('s', 'model_start', 'm')
    assert c.vms['s', 'runtime'].phase == Phase.INACTIVE
    c.event('s', 'model_start', 'm2')
    c.event('s', 'ready', 'e')
    assert c.vms['s', 'tool'].phase == Phase.READY
    c.event('s', 'start', 'e')
    c.event('s', 'start', 'e')
    assert c.vms['s', 'tool'].phase == Phase.TOOL_ACTIVE
    assert c.vms['s', 'runtime'].phase == Phase.LLM_WAITING
    c.event('s', 'complete', 'e')
    c.event('s', 'start', 'e')
    c.event('s', 'ready', 'e')
    assert c.vms['s', 'tool'].phase == Phase.LLM_WAITING
    c.generation('s', 'tool', 'new')
    assert c.vms['s', 'tool'].generation == 2
    assert c.vms['s', 'tool'].sandbox == 'new'


def test_low_pressure_no_leaf_scan(tmp_path, monkeypatch):
    c, d = control(tmp_path)
    d.blocked = False
    c.event('s', 'ready', 'e')
    c.event('s', 'start', 'e')
    monkeypatch.setattr(c, '_sample', lambda *_: pytest.fail('low-pressure leaf scan'))
    c.poll()
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'


def test_idle_cpu_wait_restores_before_tool_admission(tmp_path):
    c, _ = control(tmp_path, options=PressureControlSpec(idle_cpu_weight=1))
    c.event('s', 'model_start', 'm')
    assert [(tmp_path/r/'cpu.weight').read_text() for r in ('runtime', 'tool')] == ['1', '1']
    c.event('s', 'ready', 'e')
    assert [(tmp_path/r/'cpu.weight').read_text() for r in ('runtime', 'tool')] == ['100', '100']
    c.event('s', 'dependency_wait', 'e')
    assert [(tmp_path/r/'cpu.weight').read_text() for r in ('runtime', 'tool')] == ['1', '1']
    c.event('s', 'dependency_ready', 'e')
    assert [(tmp_path/r/'cpu.weight').read_text() for r in ('runtime', 'tool')] == ['100', '100']
    c.event('s', 'start', 'e')
    c.event('s', 'model_start', 'm2')
    assert [(tmp_path/r/'cpu.weight').read_text() for r in ('runtime', 'tool')] == ['100', '100']


def test_idle_cpu_requires_all_pending_requests_to_be_deferred(tmp_path):
    c, _ = control(tmp_path, options=PressureControlSpec(idle_cpu_weight=1))
    c.event('s', 'ready', 'a')
    c.event('s', 'dependency_wait', 'a')
    c.event('s', 'ready', 'b')
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'
    c.event('s', 'dependency_wait', 'b')
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '1'
    c.event('s', 'dependency_ready', 'b')
    c.event('s', 'start', 'b')
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'
    c.event('s', 'complete', 'b')
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '1'
    c.event('s', 'complete', 'a')
    c.event('s', 'dependency_wait', 'a')
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'


def test_idle_cpu_poll_does_not_rewrite_or_scan_and_close_restores(tmp_path, monkeypatch):
    c, _ = control(tmp_path, options=PressureControlSpec(idle_cpu_weight=1))
    c.event('s', 'model_start', 'm')
    revisions = [v.control_revision for v in c.vms.values()]
    monkeypatch.setattr(c, '_sample', lambda *_: pytest.fail('idle VM scan'))
    c.poll()
    c.poll()
    assert [v.control_revision for v in c.vms.values()] == revisions
    c.close()
    assert [(tmp_path/r/'cpu.weight').read_text() for r in ('runtime', 'tool')] == ['100', '100']


def test_idle_cpu_transition_and_new_generation_restore_priority(tmp_path):
    c, _ = control(tmp_path, options=PressureControlSpec(idle_cpu_weight=1))
    c.event('s', 'model_start', 'm')
    c.transition('s', 'tool')
    c.poll()
    assert [(tmp_path/r/'cpu.weight').read_text() for r in ('runtime', 'tool')] == ['100', '100']
    c.generation('s', 'tool', 'replacement')
    c.poll()
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '1'
    c.event('s', 'model_end', 'm')
    c.event('s', 'model_start', 'm')
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'


def test_idle_cpu_disabled_preserves_default_weight(tmp_path):
    c, _ = control(tmp_path)
    c.event('s', 'model_start', 'm')
    c.event('s', 'ready', 'e')
    c.event('s', 'dependency_wait', 'e')
    c.poll()
    assert [(tmp_path/r/'cpu.weight').read_text() for r in ('runtime', 'tool')] == ['100', '100']


def test_slow_leaf_poll_does_not_block_other_session_creation(tmp_path, monkeypatch):
    c, d = control(tmp_path)
    c.event('s', 'ready', 'e')
    c.event('s', 'start', 'e')
    entered, resume = Event(), Event()
    original = c._sample

    def slow_sample(vm, now):
        entered.set()
        assert resume.wait(3)
        return original(vm, now)

    monkeypatch.setattr(c, '_sample', slow_sample)
    with ThreadPoolExecutor(3) as pool:
        poll = pool.submit(c.poll)
        try:
            assert entered.wait(2)
            # Independent cgroup registration and generation must not wait
            # for the old session's blocked kernel read.
            def create():
                c.register('new', 'runtime', tmp_path/'runtime', 0, d)
                c.generation('new', 'runtime', 'new-runtime')
                c.event('new', 'model_start', 'm')
            pool.submit(create).result(timeout=1)
            completion = pool.submit(c.event, 's', 'complete', 'e')
            assert not completion.done()
        finally:
            resume.set()
        poll.result(timeout=2)
        completion.result(timeout=2)
    assert c.vms['new', 'runtime'].phase == Phase.LLM_WAITING
    assert c.vms['s', 'tool'].phase == Phase.INACTIVE
    assert not c.vms['s', 'tool'].modified


def test_unregister_during_poll_snapshot_does_not_touch_removed_leaf(tmp_path, monkeypatch):
    c, d = control(tmp_path)
    c.event('s', 'ready', 'e')
    c.event('s', 'start', 'e')
    def feedback():
        c.unregister('s')
        return {'memory_blocked': True}
    monkeypatch.setattr(d, 'resource_feedback', feedback)
    monkeypatch.setattr(c, '_sample', lambda *_: pytest.fail('removed leaf sampled'))
    c.poll()
    assert not c.vms


def test_generation_event_sink_does_not_hold_pressure_locks(tmp_path):
    c, _ = control(tmp_path)
    entered, resume = Event(), Event()
    def emit(event):
        entered.set()
        assert resume.wait(3)
    c.emit = emit
    with ThreadPoolExecutor(2) as pool:
        generation = pool.submit(c.generation, 's', 'runtime', 'new-runtime')
        try:
            assert entered.wait(2)
            pool.submit(c.event, 's', 'model_start', 'm').result(timeout=1)
        finally:
            resume.set()
        generation.result(timeout=2)


def test_memory_reclaim_retries_after_cooldown_despite_residual_pressure(tmp_path, monkeypatch):
    c, d = control(tmp_path, 'phase_memcg', options=PressureControlSpec(cooldown_seconds=2))
    c.event('s', 'ready', 'e')
    c.event('s', 'start', 'e')
    advance(c, tmp_path, monkeypatch, 0)
    advance(c, tmp_path, monkeypatch, 1)
    assert int((tmp_path/'tool'/'memory.low').read_text()) == 128*MIB
    assert (tmp_path/'runtime'/'memory.low').read_text() == '0'
    assert (tmp_path/'tool'/'memory.high').read_text() == 'max'
    advance(c, tmp_path, monkeypatch, 4)
    assert (tmp_path/'tool'/'memory.low').read_text() == '0'
    advance(c, tmp_path, monkeypatch, 5)
    assert (tmp_path/'tool'/'memory.low').read_text() == '0'
    advance(c, tmp_path, monkeypatch, 6)
    assert int((tmp_path/'tool'/'memory.low').read_text()) == 128*MIB
    c.event('s', 'complete', 'e')
    assert (tmp_path/'tool'/'memory.low').read_text() == '0'


def train_release(c):
    for i in range(3):
        c.execution_ready('s', str(i), ('template', 'command'))
        c.event('s', 'start', str(i))
        c.execution_complete('s', str(i), {
            'host_cgroup_baseline_bytes': 128*MIB,
            'host_cgroup_peak_bytes': 256*MIB,
            'host_cgroup_final_bytes': 128*MIB,
        }, 10., True)


@pytest.mark.parametrize('memory,cpu', [(False, False), (True, False), (False, True), (True, True)])
def test_explicit_controls_are_independent(tmp_path, monkeypatch, memory, cpu):
    c, _ = control(tmp_path, 'explicit', memory_protection=memory, cpu_release_boost=cpu)
    monkeypatch.setattr('clawbox.experiments.pressure.time.monotonic', lambda: 100.)
    train_release(c)
    c.execution_ready('s', 'new', ('template', 'command'))
    c.execution_admitted('s', 'new', 0)
    c.event('s', 'start', 'new')
    advance(c, tmp_path, monkeypatch, 0)
    advance(c, tmp_path, monkeypatch, 1)
    assert int((tmp_path/'tool'/'memory.low').read_text()) == (128*MIB if memory else 0)
    assert int((tmp_path/'tool'/'cpu.weight').read_text()) == (200 if cpu else 100)
    assert (tmp_path/'tool'/'memory.high').read_text() == 'max'
    c.event('s', 'complete', 'new')
    assert (tmp_path/'tool'/'memory.low').read_text() == '0'
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'


def test_cpu_requires_measured_release_cpu_pressure_and_local_blocking(tmp_path, monkeypatch):
    c, d = control(tmp_path, 'release_cpu')
    monkeypatch.setattr('clawbox.experiments.pressure.time.monotonic', lambda: 100.)
    train_release(c)
    c.execution_ready('s', 'new', ('template', 'command'))
    c.execution_admitted('s', 'new', 0)
    c.event('s', 'start', 'new')
    advance(c, tmp_path, monkeypatch, 0)
    advance(c, tmp_path, monkeypatch, 1)
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '200'
    assert (tmp_path/'runtime'/'cpu.weight').read_text() == '100'
    assert (tmp_path/'tool'/'memory.low').read_text() == '0'
    d.blocked = False
    advance(c, tmp_path, monkeypatch, 2)
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'
    c.close()


@pytest.mark.parametrize('idle_weight', ['0', '1'])
def test_explicit_idle_group_keeps_memory_control_without_cpu_boost(tmp_path, monkeypatch, idle_weight):
    c, d = control(tmp_path)
    leaf = tmp_path/'tool'
    (leaf/'cpu.idle').write_text('1')
    (leaf/'cpu.weight').write_text(idle_weight)
    with pytest.raises(RuntimeError, match='nondefault controls'):
        c.register('s', 'tool', leaf, 0, d)
    c.register('s', 'tool', leaf, 0, d, cpu_idle=True)
    c.generation('s', 'tool', 'idle-vm')
    c.vms['s', 'tool'].cooldown_until = 0
    monkeypatch.setattr('clawbox.experiments.pressure.time.monotonic', lambda: 100.)
    train_release(c)
    c.execution_ready('s', 'new', ('template', 'command'))
    c.execution_admitted('s', 'new', 0)
    c.event('s', 'start', 'new')
    advance(c, tmp_path, monkeypatch, 0)
    advance(c, tmp_path, monkeypatch, 1)
    assert int((leaf/'memory.low').read_text()) == 128*MIB
    assert (leaf/'cpu.weight').read_text() == idle_weight
    assert c.stats['cpu_boosts'] == 0
    c.event('s', 'complete', 'new')
    c.close()
    assert (leaf/'memory.low').read_text() == '0'
    assert (leaf/'cpu.idle').read_text() == '1'
    assert (leaf/'cpu.weight').read_text() == idle_weight


def test_missing_release_evidence_does_not_boost(tmp_path, monkeypatch):
    c, _ = control(tmp_path, 'release_cpu')
    c.event('s', 'ready', 'e')
    c.event('s', 'start', 'e')
    advance(c, tmp_path, monkeypatch, 0)
    advance(c, tmp_path, monkeypatch, 1)
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'


@pytest.mark.parametrize('factor', [2., 3.])
def test_slow_execution_can_boost_after_expected_finish_but_not_ttl(tmp_path, monkeypatch, factor):
    c, _ = control(tmp_path, 'release_cpu', options=PressureControlSpec(
        cooldown_seconds=.01, release_forecast_ttl_factor=factor))
    monkeypatch.setattr('clawbox.experiments.pressure.time.monotonic', lambda: 100.)
    train_release(c)
    c.execution_ready('s', 'slow', ('template', 'command'))
    c.execution_admitted('s', 'slow', 0)
    c.event('s', 'start', 'slow')
    # CPU contention becomes observable after the historical 10-second duration.
    advance(c, tmp_path, monkeypatch, 11)
    advance(c, tmp_path, monkeypatch, 12)
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '200'
    advance(c, tmp_path, monkeypatch, 14)  # bounded action still times out
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'
    advance(c, tmp_path, monkeypatch, 15)
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '200'
    advance(c, tmp_path, monkeypatch, int(10*factor))
    advance(c, tmp_path, monkeypatch, int(10*factor)+1)
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'


def test_guest_completion_without_host_charge_release_does_not_boost(tmp_path, monkeypatch):
    c, _ = control(tmp_path, 'release_cpu')
    monkeypatch.setattr('clawbox.experiments.pressure.time.monotonic', lambda: 100.)
    for i in range(3):
        c.execution_ready('s', str(i), ('template', 'command'))
        c.execution_complete('s', str(i), {
            'host_cgroup_baseline_bytes': 0,
            'host_cgroup_peak_bytes': 128*MIB,
            'host_cgroup_final_bytes': 128*MIB,
        }, 10., True)
    c.execution_ready('s', 'new', ('template', 'command'))
    c.execution_admitted('s', 'new', 0)
    c.event('s', 'start', 'new')
    advance(c, tmp_path, monkeypatch, 0)
    advance(c, tmp_path, monkeypatch, 1)
    assert (tmp_path/'tool'/'cpu.weight').read_text() == '100'


@pytest.mark.parametrize('value', [0, 1, float('inf'), float('nan')])
def test_forecast_ttl_factor_must_be_finite_and_allow_slowdown(value):
    with pytest.raises(ValueError):
        PressureControlSpec(release_forecast_ttl_factor=value)


@pytest.mark.parametrize('resource', ['memory', 'cpu'])
def test_enabled_control_rejects_missing_parent_psi_before_start(tmp_path, resource):
    c, _ = control(tmp_path, 'explicit', **{
        'memory_protection': resource == 'memory', 'cpu_release_boost': resource == 'cpu'})
    (tmp_path/f'{resource}.pressure').unlink()
    events = []
    c.emit = events.append
    for _ in range(2):
        with pytest.raises(RuntimeError, match=rf'{resource} PSI.*psi=1'):
            c.start()
    assert c.thread is None
    assert not events


@pytest.mark.parametrize('resource', ['memory', 'cpu'])
def test_missing_tool_psi_rejects_registration(tmp_path, resource):
    c, _ = control(tmp_path)
    c.unregister('s')
    (tmp_path/'tool'/f'{resource}.pressure').unlink()
    with pytest.raises(RuntimeError, match=rf'{resource} PSI'):
        c.register('s', 'tool', tmp_path/'tool', 0, Feedback())
    assert ('s', 'tool') not in c.vms


@pytest.mark.parametrize('mode,memory,cpu,missing', [
    ('no_control', False, False, ['memory', 'cpu']),
    ('pressure_lifecycle', False, False, ['memory', 'cpu']),
    ('explicit', False, False, ['memory', 'cpu']),
    ('explicit', True, False, ['cpu']),
    ('explicit', False, True, ['memory']),
])
def test_unused_psi_is_not_required(tmp_path, mode, memory, cpu, missing):
    c, _ = control(tmp_path, mode, memory_protection=memory, cpu_release_boost=cpu)
    for resource in missing:
        (tmp_path/f'{resource}.pressure').unlink()
        (tmp_path/'tool'/f'{resource}.pressure').unlink()
    c.start()
    c.close()


def test_lost_required_leaf_psi_restores_active_controls(tmp_path, monkeypatch):
    c, _ = control(tmp_path, 'phase_memcg')
    c.event('s', 'ready', 'e')
    c.event('s', 'start', 'e')
    advance(c, tmp_path, monkeypatch, 0)
    advance(c, tmp_path, monkeypatch, 1)
    assert int((tmp_path/'tool'/'memory.low').read_text()) > 0
    (tmp_path/'tool'/'memory.pressure').unlink()
    c.interval = .001
    c.start()
    c.thread.join(2)
    assert not c.thread.is_alive()
    assert (tmp_path/'tool'/'memory.low').read_text() == '0'
    with pytest.raises(RuntimeError, match='failed'):
        c.check()
    with pytest.raises(RuntimeError, match='failed'):
        c.close()


def test_failure_restores_modified_controls(tmp_path):
    c, _ = control(tmp_path)
    vm = c.vms['s', 'tool']
    vm.modified.add('cpu.weight')
    (vm.group/'cpu.weight').write_text('200')
    c.poll = lambda: (_ for _ in ()).throw(OSError('missing cgroup counter'))
    c.interval = .001
    c.start()
    c.thread.join(2)
    assert (vm.group/'cpu.weight').read_text() == '100'
    with pytest.raises(RuntimeError, match='failed'):
        c.check()
    with pytest.raises(RuntimeError, match='failed'):
        c.close()


class VM:
    resident = True
    configured_memory_bytes = 256*MIB
    timings = [{'operation': op, 'status': 'ok', 'service_seconds': 1.}
               for op in ('checkpoint', 'restore')]

    def __init__(self):
        self.charge = 256*MIB

    def checkpoint_and_evict(self, **_):
        self.resident = False
        self.charge = 0
        return 1.


def coordinator():
    c = PolicyCoordinator(fixture_policy('predicted-wait-snapshot'),
        budget_mib=256, emergency_free_mib=0, operation_headroom_mib=0,
        physical_sample=lambda: (256*MIB, 1024*MIB))
    return c


def test_release_eligibility_local_measurement_and_runtime_safety():
    c = coordinator()
    tool, runtime = VM(), VM()
    c.register('idle', tool)
    c.register_runtime('idle', runtime)
    c.register_memory('idle', tool=lambda: (tool.charge, tool.charge), lifecycle=lambda: (0, 0))
    c.begin_model_wait('idle', 'model')
    ticket = object()
    c._waiters.append(ticket)
    c._waiter_requests[ticket] = AdmissionRequest('new', 128*MIB, 'create', False)
    c.set_tool_active('idle', True)
    assert c._select_victim_locked(exclude='') is None
    c.set_tool_active('idle', False)
    assert c.evict_one_for_watermark()
    assert not tool.resident and not runtime.resident
    assert not c.evict_one_for_watermark()


def test_actual_wait_does_not_require_cost_or_duration_prediction():
    c = coordinator()
    vm = VM()
    vm.timings = []
    c.register('s', vm)
    c.begin_model_wait('s', 'm')
    assert c._select_victim_locked(exclude='') is not None


def test_existing_admission_retries_after_actual_tool_release():
    c = coordinator()
    tool, runtime = VM(), VM()
    c.physical_sample = lambda: (tool.charge, 1024*MIB)
    c.demand.sample = c.physical_sample
    c.register('idle', tool)
    c.register_runtime('idle', runtime)
    c.register_memory('idle', tool=lambda: (tool.charge, tool.charge), lifecycle=lambda: (0, 0))
    c.begin_model_wait('idle', 'm')
    c.acquire('new', 128, 1, wait_class='create')
    assert not tool.resident and not runtime.resident
    c.release('new', 128, wait_class='create')


def test_start_endpoint_rejects_stale_generation_and_late_start():
    seen = []
    s = _Session('s', 'token', lambda _: {'sandbox_id': 'vm', 'epoch': 2},
                 lambda _: {}, start=lambda body: seen.append(body['execution_id']))
    request = {'execution_id': 'e', 'command_sha256': 'a'*64}
    s.admission(request)
    with pytest.raises(ValueError, match='endpoint'):
        s.execution_start({**request, 'endpoint_sandbox_id': 'vm', 'endpoint_epoch': 1})
    start = {**request, 'endpoint_sandbox_id': 'vm', 'endpoint_epoch': 2}
    s.execution_start(start)
    s.execution_start(start)
    s.execution_start({**start, 'phase': 'end'})
    s.execution_start(start)
    s.completion(request)
    s.execution_start(start)
    assert seen == ['e', 'e']


def test_supported_modes_are_explicit_and_cgroup_ablations_resident():
    assert not RuntimeControl.NO_CONTROL.adaptive
    for name in ('phase_memcg', 'release_cpu'):
        p = fixture_policy(name)
        assert p.runtime_control.value == "explicit"
        assert p.memory_protection == (name == "phase_memcg")
        assert p.cpu_release_boost == (name == "release_cpu")
        assert (p.reclamation.value == 'snapshot_pause') == p.runtime_control.coordinates_release


def test_response_completion_removes_wait_candidate():
    c = coordinator()
    vm = VM()
    c.register('s', vm)
    c.register_memory('s', tool=lambda: (256*MIB, 256*MIB), lifecycle=lambda: (0, 0))
    c.begin_model_wait('s', 'm')
    ticket = object()
    c._waiters.append(ticket)
    c._waiter_requests[ticket] = AdmissionRequest('new', 128*MIB, 'create', False)
    c.complete_model_wait('s', 'm')
    assert c._select_victim_locked(exclude='') is None
