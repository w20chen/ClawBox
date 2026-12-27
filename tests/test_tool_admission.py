"""Exercise the live admission callback without starting a VM."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from clawbox.experiments import tool_admission
from clawbox.experiments.openclaw_driver import NativeSSHRoute
from clawbox.experiments.session_binding import SessionResources
from clawbox.experiments.spec import AdmissionPolicy
from clawbox.experiments.tool_completion import ToolReservations


@pytest.fixture
def admission(monkeypatch, request):
    arm = SimpleNamespace(
        policy=SimpleNamespace(admission=AdmissionPolicy.FIXED),
        execution=SimpleNamespace(tool_call_cpu_policy='c2', mpam_class_policy=None,
                                  arm_timeout_seconds=30, command_timeout_seconds=30,
                                  tool_host_scheduler_observation=False, policy_progress_timeout_seconds=1),
        case=SimpleNamespace(repository='repo'),
        resources=SimpleNamespace(static_tool_memory_mib=8, prediction_reservation_scale=1),
        inference=SimpleNamespace(backend=SimpleNamespace(value='replay')),
    )
    resources = SessionResources(arm, Mock(), None)
    old = NativeSSHRoute('vm', 2222, 1, '127.0.0.1', 2223)
    new = NativeSSHRoute('vm', 2222, 2, '127.0.0.1', 2224)
    cache = tool_admission.ToolRoute(old, needs_preflight=False)
    vm = Mock(resident=True, sandbox='vm')
    priority = Mock(leaves={(0, 'tool'): 'cgroup'})
    priority.acquire_tool_call.return_value = {'release_required': True}
    sampler = Mock(startup_timing={})
    monkeypatch.setattr(tool_admission, 'SandboxRSSSampler', Mock(return_value=sampler))
    executor = Mock()
    executor.execute.return_value = SimpleNamespace(exit_code=0, stdout='s')
    reservations = ToolReservations()
    events = Mock()
    bridge = getattr(request, 'param', False)
    signals = Mock(coordinated=bridge, exec_pending={} if bridge else None)
    resolve = Mock(return_value=new)
    admit = tool_admission.bind_tool_admission(
        session_id='s', index=0, resources=resources, reservations=reservations,
        lifecycle=vm, tool_sandbox=SimpleNamespace(vcpu=2),
        client=SimpleNamespace(sandbox_id=str), runtime_executor=executor, runtime_memory=None,
        route_cache=cache, resolve_native_ssh_route=resolve,
        prepare_restored_tool=lambda **kw: cache.invalidate(),
        restore=lambda *args: setattr(vm, 'resident', True),
        wait_lock=Lock(), tool_prewarm_gate=Lock(), events=events, priority_domain=priority,
        access_tracker=None, prediction_provider=None, prediction_buffer=[],
        progress_control=None, progress_event=Mock(), signals=signals,
        policy_control=None, admission_eta=False, gpu_scheduler_bridge=bridge,
    )
    return SimpleNamespace(
        admit=admit, signals=signals, cache=cache,
        run=lambda key: admit(dict(execution_id=key, command_sha256='digest', operation='exec')),
        vm=vm, resources=resources, reservations=reservations, executor=executor,
        priority=priority, sampler=sampler, resolve=resolve, events=events,
    )


@pytest.mark.parametrize('admission', [True], indirect=True)
@pytest.mark.parametrize('command, lattice, expected', [
    ('python -m pytest -q', True, None),
    ('python script.py', True, 32000.),
    ('python script.py', False, 44000.),
])
def test_p90_uses_initial_model_and_skips_progress_adapters(
        admission, monkeypatch, command, lattice, expected):
    def model(p90):
        return dict(targets=dict(duration_ms=dict(
            status='available', p50=12000., p90=p90, unit='ms',
            metric_definition='retained_workload_elapsed')))

    prediction = dict(models={'lattice': model(32000.) if lattice else {}, 'tool': model(44000.)})
    monkeypatch.setattr('clawbox.experiments.prediction.resolve_command_prediction',
                        lambda *args: prediction)
    result = admission.admit(dict(execution_id='e', command_sha256='digest', operation='exec',
                                  command=command))
    assert result['progress_adapter'] == ('PytestProgress' if 'pytest' in command else None)
    call = admission.signals.forecast_tool.call_args
    assert call.args[2] == 12.
    assert call.kwargs['p90_ms'] == expected
    assert call.kwargs['has_adapter'] == ('pytest' in command)


@pytest.mark.parametrize('admission', [True], indirect=True)
@pytest.mark.parametrize('command, adapter', [('python -m pytest -q', 'PytestProgress'),
                                              ('python script.py', None)])
def test_real_adapter_takes_precedence_over_exec_tail(admission, monkeypatch, command, adapter):
    admission.signals.coordinated = True
    prediction = dict(exec_tail_seconds=30., models={'tool': {'targets': {'duration_ms': dict(
        status='available', p50=96., unit='ms', metric_definition='retained_workload_elapsed')}}})
    monkeypatch.setattr('clawbox.experiments.prediction.resolve_command_prediction',
                        lambda *args: prediction)
    result = admission.admit(dict(execution_id='e', command_sha256='digest', operation='exec',
                                  command=command))
    assert result['progress_adapter'] == adapter
    call = admission.signals.forecast_tool.call_args
    assert call.args[2] == .096
    assert call.kwargs['public_tail'] == (None if adapter else 30.)
    assert call.kwargs['has_adapter'] == bool(adapter)


def test_restore_rechecks_endpoint_once_even_if_sandbox_id_did_not_change(admission, monkeypatch):
    probe = Mock(wraps=tool_admission.native_ssh_identity_command)
    monkeypatch.setattr(tool_admission, 'native_ssh_identity_command', probe)
    admission.vm.resident = False
    assert admission.run('first')['port'] == 2224
    assert admission.run('second')['epoch'] == 2
    admission.resolve.assert_called_once_with('admit')
    probe.assert_called_once()
    admission.executor.execute.assert_called_once()


@pytest.mark.parametrize('prewarm', [True, False])
def test_restore_checks_new_identity_during_bridge_and_reuses_it(admission, prewarm):
    entered, finish = Event(), Event()
    def probe(command, timeout):
        assert 'StrictHostKeyChecking=yes' in command and '2224' in command
        entered.set()
        assert finish.wait(2)
        return SimpleNamespace(exit_code=0, stdout='s')
    def bridge():
        assert entered.wait(2)
        assert admission.cache.route is None
        finish.set()
    admission.executor.execute.side_effect = probe
    with ThreadPoolExecutor(1) as pool:
        admission.cache.prepare_restored(
            bridge=bridge, resolve=admission.resolve, pool=pool,
            runtime_executor=admission.executor, session_id='s',
            execution_id=None if prewarm else 'first',
            request_id='llm' if prewarm else None, timeout=30, events=admission.events)
    event = admission.events.write.call_args.args[0]
    assert event['event'] == 'native_ssh_identity_ready'
    assert event['request_id' if prewarm else 'execution_id'] == ('llm' if prewarm else 'first')
    assert admission.run('first')['port'] == 2224
    admission.executor.execute.assert_called_once()
    admission.resolve.assert_called_once_with('prewarm' if prewarm else 'restore')


@pytest.mark.parametrize('failure', ['identity', 'bridge'])
def test_failed_prewarm_never_publishes_endpoint_and_admission_rechecks(admission, failure):
    bridge = Mock()
    if failure == 'identity':
        admission.executor.execute.return_value = SimpleNamespace(exit_code=0, stdout='other')
    else:
        bridge.side_effect = RuntimeError('bridge failed')
    with ThreadPoolExecutor(1) as pool, pytest.raises(RuntimeError, match=failure):
        admission.cache.prepare_restored(
            bridge=bridge, resolve=admission.resolve, pool=pool,
            runtime_executor=admission.executor, session_id='s', request_id='llm',
            execution_id=None, timeout=30, events=admission.events)
    assert admission.cache.route is None and admission.cache.needs_preflight
    admission.executor.execute.assert_called_once()
    admission.executor.execute.return_value = SimpleNamespace(exit_code=0, stdout='s')
    admission.resolve.return_value = NativeSSHRoute('vm', 2222, 3, '127.0.0.1', 2225)
    assert admission.run('first')['port'] == 2225
    assert admission.executor.execute.call_count == 2


def test_handoff_during_prediction_uses_current_owner_for_reservation(admission):
    old = admission.resources.coordinator
    destination = Mock()

    def handoff(event):
        if event['event'] == 'tool_admission_queued':
            admission.resources.coordinator = destination

    admission.events.write.side_effect = handoff
    assert admission.run('e')['decision'] == 'ADMIT'
    old.begin_tool_admission.assert_not_called()
    destination.begin_tool_admission.assert_called_once_with(
        's', 8, 30, total_mib=8, already_active=False)
    destination.bind_tool_memory.assert_called_once_with('s')


@pytest.mark.parametrize('stop_fails', [False, True])
def test_late_admission_failure_releases_sampler_cpu_and_memory(admission, stop_fails):
    admission.vm.claim_first_tool_after_restore.side_effect = RuntimeError('claim failed')
    if stop_fails:
        admission.sampler.stop.side_effect = RuntimeError('stop failed')
    with pytest.raises(RuntimeError, match='claim failed'):
        admission.run('e')
    admission.sampler.stop.assert_called_once()
    admission.priority.release_tool_call.assert_called_once_with('e')
    admission.resources.coordinator.release.assert_called_once_with('s', 8, total_mib=8)
    admission.resources.coordinator.set_tool_active.assert_called_once_with('s', False)
    ledger = admission.reservations
    assert not (ledger.pending or ledger.active or ledger.routes or ledger.samplers or ledger.cpu_placements)
