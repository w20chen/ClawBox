"""Run the ordinary worker's resume callback with controlled native boundaries."""
from threading import Lock
from types import SimpleNamespace

import pytest

from clawbox.experiments.peer_resume import bind_peer_resume
from clawbox.experiments.tool_completion import ToolReservations, bind_tool_completion
from test_session_binding import pair


@pytest.fixture(autouse=True)
def available_space(monkeypatch):
    monkeypatch.setattr("clawbox.experiments.peer_resume.shutil.disk_usage",
                        lambda root: SimpleNamespace(total=100*1024**3, used=0))


class Settings(SimpleNamespace):
    def model_copy(self, *, update):
        return Settings(**(vars(self) | update))


def callback_environment(tmp_path, *, failure=None):
    scheduler, ledger, events, binding, source = pair()
    calls = []
    resources = Settings(
        lifecycle_reservation_mib=lambda amount, *, restoring: amount,
        snapshot_scheduling_storage=Settings(
            local_roots={'n0': str(tmp_path), 'n1': str(tmp_path)},
            restore_costs=Settings(provenance='calibration', resource_wait_seconds=10.,
                native_restore_seconds=.1, effective_transfer_mib_per_second=100., import_seconds=.01)),
        local_numa_node=0, cold_snapshot_root=str(tmp_path / 'n0'))
    arm = Settings(resources=resources, runtime=Settings(memory_mib=1),
        execution=Settings(resume_policy='cost-aware', migration_threshold_seconds=.25, arm_timeout_seconds=1))
    for i, domain in enumerate(scheduler.domains.values()):
        domain.arm = arm.model_copy(update={'resources': resources.model_copy(update={
            'local_numa_node': i, 'cold_snapshot_root': str(tmp_path / f'n{i}')})})
        domain.borrower = None
        domain.controller = None
    for role, vm in binding.lifecycles.items():
        vm.snapshot_pool = None
        vm._snapshot_key = None
        vm._generation = 1
        vm.sandbox_id = role
        def export(role=role):
            calls.append(('export', role))
            return {'role': role, 'objects': [{'object_id': role}]}
        def bind(ready, role=role):
            assert [item for item in calls if item[0] == 'stage'] == [('stage', 'runtime'), ('stage', 'tool')]
            calls.append(('bind', role))
            return {'import_elapsed_seconds': .1, 'import_phase_seconds': {'shared_decompress_s': .03,
                'target_decompress_s': .02, 'native_import_s': .04, 'catalog_lookup_s': .005,
                'metadata_alias_rewrite_s': .005}}
        def restore(role=role, vm=vm):
            calls.append(('restore', role))
            if failure == 'native':
                vm._state = 'unknown'
                raise ConnectionError('native result unknown')
            vm._state = 'running'
            vm.resident = True
            return .1
        vm.export_paused_generation = export
        vm.bind_replica = bind
        vm.restore = restore
    scheduler.suspend_pair('session', tool=binding.lifecycles['tool'], runtime=binding.lifecycles['runtime'])
    scheduler.sessions['other'] = ('n0', 2, 'another-template')
    def stage(manifest, target):
        calls.append(('stage', manifest['role']))
        if failure == 'transfer':
            raise ConnectionError('transfer failed')
        return {'storage_domain': target}
    reservations = ToolReservations()
    environment = dict(coordinator=source, reservations=reservations)
    peer_store = SimpleNamespace(
        estimate_missing=lambda manifest, node: {'payload_bytes': 1024**2},
        active_transfers=lambda source, target: 1, stage_replica=stage)
    environment['resume_peer_pair'] = bind_peer_resume(
        binding=binding, session_placement=scheduler, peer_store=peer_store, peer_cpu=None,
        priority_domain=None, reservations=reservations, events=SimpleNamespace(write=events.append),
        current_memory_samples=lambda: {},
        activate_destination=lambda domain: environment.update(coordinator=domain.coordinator),
    )
    return environment, scheduler, ledger, events, binding, calls


def test_worker_stages_both_roles_then_restores_runtime_and_moves_authority(tmp_path):
    env, scheduler, ledger, events, binding, calls = callback_environment(tmp_path)
    original = env['coordinator']._sessions['session']
    result = env['resume_peer_pair']('runtime', speculative=False, admission_info={})
    assert result['elapsed'] == .1
    assert binding.current == 'n1' and binding.epoch == 1
    for vm in binding.lifecycles.values():
        assert vm.snapshot_home_node == 1
        assert vm.cold_snapshot_root == str(tmp_path / 'n1')
    assert env['coordinator'] is scheduler.domains['n1'].coordinator
    assert env['coordinator']._sessions['session'] is original
    assert 'request' in original.model_waits
    assert binding.lifecycles['tool']._state == 'swapped'
    assert calls == [('export', 'runtime'), ('export', 'tool'),
                     ('stage', 'runtime'), ('stage', 'tool'),
                     ('bind', 'runtime'), ('bind', 'tool'), ('restore', 'runtime')]
    assert not ledger.claims
    # Tool restore uses the committed destination and the same CPU pair lease.
    assert env['resume_peer_pair']('tool', speculative=False, admission_info={}) is None
    assert len(calls) == 7
    assert scheduler.sessions['session'][0] == 'n1'
    assert any(event['event'] == 'session_migration_committed' for event in events)
    imports = [event for event in events if event['event'] == 'peer_native_import_completed']
    assert len(imports) == 2 and imports[0]['import_elapsed_seconds'] == .1
    assert imports[0]['import_phase_seconds']['shared_decompress_s'] == .03


@pytest.mark.parametrize('failure,transition', [('transfer', 'stable'), ('native', 'unknown')])
def test_worker_failed_migration_never_resumes_source_implicitly(tmp_path, failure, transition):
    env, _, ledger, _, binding, calls = callback_environment(tmp_path, failure=failure)
    with pytest.raises(ConnectionError):
        env['resume_peer_pair']('runtime', speculative=False, admission_info={})
    assert binding.current == 'n0'
    assert binding.transition == transition
    assert not ledger.claims
    assert [call for call in calls if call[0] == 'restore'] == (
        [('restore', 'runtime')] if failure == 'native' else [])
    if failure == 'native':
        with pytest.raises(RuntimeError, match='unknown'):
            env['resume_peer_pair']('runtime', speculative=False, admission_info={})


def test_worker_pending_tool_request_keeps_pair_home(tmp_path):
    env, scheduler, _, events, binding, calls = callback_environment(tmp_path)
    scheduler.release('other')
    env['reservations'].pending.add('tool-request')
    assert env['resume_peer_pair']('runtime', speculative=False, admission_info={}) is None
    assert binding.current == 'n0' and not calls
    assert scheduler.sessions['session'][0] == 'n0'
    assert any(event.get('reason') == 'pending_tool_admission' for event in events)


@pytest.mark.parametrize('abandoned', [False, True])
def test_tool_release_after_migration_uses_destination(tmp_path, monkeypatch, abandoned):
    env, scheduler, _, events, binding, _ = callback_environment(tmp_path)
    reservations = env['reservations']
    vm = binding.lifecycles['tool']
    vm.complete_first_tool_after_restore = lambda *a, **kw: None
    complete, abandon = bind_tool_completion(
        reservations=reservations, coordinator=env['coordinator'], session_binding=binding,
        session_id='session', wait_lock=Lock(), events=SimpleNamespace(write=events.append),
        lifecycle=vm, access_tracker=None, priority_domain=None, progress_control=None,
        prediction_buffer=SimpleNamespace(complete=lambda *a: None), timeline={},
        progress_event=lambda *a: None, publish_scheduler_tool_event=lambda *a: None)
    env['resume_peer_pair']('runtime', speculative=False, admission_info={})
    destination = scheduler.domains['n1'].coordinator
    actions = []
    monkeypatch.setattr(destination, 'release',
                        lambda sid, local, total_mib: actions.append((sid, local, total_mib)))
    idle = 'set_tool_active_if_registered' if abandoned else 'set_tool_active'
    monkeypatch.setattr(destination, idle, lambda sid, active: actions.append((sid, active)))
    reservations.active['exec'] = (8, 12)
    reservations.routes['exec'] = SimpleNamespace(sandbox_id='tool', epoch=1, host='n1', port=22)
    reservations.samplers['exec'] = SimpleNamespace(stop=lambda: {})
    if abandoned:
        abandon({'execution_id': 'exec'}, {})
    else:
        complete(dict(execution_id='exec', execution_started_at=1, ssh_reaped_at=2,
                      execution_completed_at=3, endpoint_sandbox_id='tool', endpoint_epoch=1,
                      endpoint_host='n1', endpoint_port=22, exit_code=0))
    assert actions == [('session', 8, 12), ('session', False)]
    assert not (reservations.active or reservations.routes or reservations.samplers)
