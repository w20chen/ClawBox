"""Exercise the live admission callback without starting a VM."""
import shlex
import subprocess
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


def test_identity_frame_is_the_legacy_probe_on_older_bridges():
    route = NativeSSHRoute('vm', 2222, 2, '127.0.0.1', 2224)
    args = shlex.split(tool_admission.native_ssh_identity_command(route, 'session'))
    assert 'StrictHostKeyChecking=yes' in args and 'HostKeyAlias=clawbox-tool-vm' in args
    assert 'UpdateHostKeys=no' in args and 'BatchMode=yes' in args
    assert args[-1] == ': __CLAWBOX_IDENTITY_V1__; printf %s "$TASK_ID"'
    result = subprocess.run(['/bin/sh', '-c', args[-1]], env={'TASK_ID': 'session'},
                            capture_output=True, check=True)
    assert result.stdout == b'session'


@pytest.mark.parametrize('code,identity', [(255, ''), (0, 'other'), (0, 's '), (1, 's')])
def test_failed_ssh_identity_does_not_downgrade_or_publish(admission, code, identity):
    admission.executor.execute.return_value = SimpleNamespace(exit_code=code, stdout=identity)
    admission.prewarm()
    assert admission.cache.key is admission.cache.bridge_version is None
    admission.executor.execute.assert_called_once()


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
    vm = Mock(resident=True, sandbox='vm', generation=0, epoch=1)
    cache = tool_admission.ToolRoute(old, lambda: (vm.sandbox, vm.generation, vm.epoch),
                                    needs_preflight=False)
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
    def endpoint(phase):
        vm.epoch += 1
        return NativeSSHRoute(vm.sandbox, 2222, vm.epoch, '127.0.0.1', 2222 + vm.epoch)

    bridge_ready = Mock()
    resolve = Mock(side_effect=endpoint)
    admit = tool_admission.bind_tool_admission(
        session_id='s', index=0, resources=resources, reservations=reservations,
        lifecycle=vm, tool_sandbox=SimpleNamespace(vcpu=2),
        runtime_executor=executor, runtime_memory=None,
        route_cache=cache, resolve_native_ssh_route=resolve,
        prepare_restored_tool=bridge_ready,
        restore=lambda *args: setattr(vm, 'resident', True),
        wait_lock=Lock(), tool_prewarm_gate=Lock(), events=events, priority_domain=priority,
        access_tracker=None, prediction_provider=None, prediction_buffer=[],
        progress_control=None, progress_event=Mock(), signals=signals,
        policy_control=None, admission_eta=False, gpu_scheduler_bridge=bridge,
    )
    return SimpleNamespace(
        admit=admit, signals=signals,
        cache=cache, bridge=bridge_ready,
        prewarm=lambda: cache.prewarm(bridge_ready, resolve, executor, 's', 'request', 30, events),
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


def test_prewarm_admission_reuses_verified_generation(admission):
    admission.vm.generation += 1
    admission.prewarm()
    assert admission.cache.key == ('vm', 1, 2)
    assert admission.run('first')['port'] == 2224
    sampler = tool_admission.SandboxRSSSampler.call_args.kwargs
    assert sampler['cache'] is admission.vm.rss_cache
    assert sampler['generation'] == 1
    admission.bridge.assert_called_once_with(request_id='request')
    admission.resolve.assert_called_once_with('prewarm')
    admission.executor.execute.assert_called_once()


@pytest.mark.parametrize('field', ['generation', 'epoch', 'sandbox'])
def test_prewarm_rejects_replaced_version(admission, field):
    admission.prewarm()
    setattr(admission.vm, field, 'other' if field == 'sandbox' else 7)
    assert admission.run('first')['port'] != 2224
    assert admission.resolve.call_count == admission.executor.execute.call_count == 2


@pytest.mark.parametrize('failure', ['bridge', 'resolve', 'identity', 'generation'])
def test_prewarm_failure_retries_synchronously(admission, failure):
    if failure == 'bridge':
        admission.bridge.side_effect = TimeoutError()
    elif failure == 'resolve':
        admission.resolve.side_effect = RuntimeError('not published')
    elif failure == 'identity':
        admission.executor.execute.side_effect = TimeoutError()
    else:
        def change_generation(*args):
            admission.vm.generation += 1
            return SimpleNamespace(exit_code=0, stdout='s')
        admission.executor.execute.side_effect = change_generation
    admission.prewarm()
    assert admission.cache.key is None and admission.cache.bridge_version is None
    admission.executor.execute.side_effect = None
    admission.bridge.side_effect = None
    admission.resolve.side_effect = None
    admission.resolve.return_value = NativeSSHRoute('vm', 2222, admission.vm.epoch, '127.0.0.1', 3333)
    assert admission.run('first')['port'] == 3333
    admission.bridge.assert_called_with(execution_id='first')
    admission.resolve.assert_called_with('admit')
    assert admission.executor.execute.call_args.args[1] == 30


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


def test_peer_prewarm_defers_identity_until_admission(admission):
    admission.cache.prewarm(admission.bridge, admission.resolve, admission.executor, 's', 'llm',
                            30, admission.events, defer_identity=True)
    admission.resolve.assert_not_called()
    admission.executor.execute.assert_not_called()
    assert admission.run('first')['port'] == 2224
    admission.resolve.assert_called_once_with('admit')
    admission.executor.execute.assert_called_once()


def test_parallel_prewarm_rejects_replaced_generation(admission):
    def replace(**kwargs):
        admission.vm.generation += 1

    with ThreadPoolExecutor(1) as pool, pytest.raises(tool_admission.LifecycleError, match='changed'):
        admission.cache.prewarm(replace, admission.resolve, admission.executor, 's', 'llm',
                                30, admission.events, pool=pool)
    assert admission.cache.route is admission.cache.key is admission.cache.bridge_version is None
    assert admission.run('first')['port'] == 2225
    assert admission.executor.execute.call_count == 2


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
