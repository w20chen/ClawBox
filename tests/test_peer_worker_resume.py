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
    environment['store'] = peer_store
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


@pytest.mark.parametrize('policy', ['load-aware', 'cost-aware'])
def test_unblocked_home_skips_export(tmp_path, policy):
    env, scheduler, _, events, binding, calls = callback_environment(tmp_path)
    scheduler.release('other')
    binding.domain.arm.execution.resume_policy = policy
    assert env['resume_peer_pair']('runtime', speculative=False, admission_info={}) is None
    assert not calls and binding.current == 'n0'
    decision, = [e for e in events if e['event'] == 'resume_placement_decision']
    assert decision['export_skipped'] == 'home_immediately_available'
    assert decision['decision_seconds'] >= 0 and decision['selected_domain'] == 'n0'


def test_directional_transfer_and_pinned_warm_destination(tmp_path):
    from contextlib import contextmanager
    env, _, _, events, binding, calls = callback_environment(tmp_path)
    costs = binding.domain.arm.resources.snapshot_scheduling_storage.restore_costs
    costs.transfer_mib_per_second_by_direction = {'n0->n1': 50, 'n1->n0': 100}
    vm = binding.lifecycles['tool']
    @contextmanager
    def guard(key):
        yield
        assert vm.cold_snapshot_root == str(tmp_path/'n1') and vm.snapshot_home_node == 1
        calls.append(('unpin', 'tool'))
    vm.snapshot_pool = Settings(consume_guard=guard)
    vm._snapshot_key = 'warm-key'
    env['resume_peer_pair']('runtime', speculative=False, admission_info={})
    decision, = [e for e in events if e['event'] == 'resume_placement_decision']
    assert decision['candidates']['n1']['artifact_seconds'] == pytest.approx(2 / 50 + .02)
    assert calls.index(('unpin', 'tool')) < calls.index(('restore', 'runtime'))


def test_warm_alias_does_not_hide_identical_cold_dependency(tmp_path):
    env, _, _, events, binding, _ = callback_environment(tmp_path)
    for role, vm in binding.lifecycles.items():
        domain = 'shared_dram' if role == 'tool' else 'n0'
        vm.export_paused_generation = lambda role=role, domain=domain: dict(
            role=role, objects=[dict(object_id='identical', storage_domain=domain)])
    env['store'].estimate_missing = lambda manifest, node: {
        'payload_bytes': 4096 * len({obj['object_id'] for obj in manifest['objects']
                                     if obj['storage_domain'] != 'shared_dram'})}
    env['resume_peer_pair']('runtime', speculative=False, admission_info={})
    decision, = [e for e in events if e['event'] == 'resume_placement_decision']
    assert decision['candidates']['n1']['missing_payload_bytes'] == 4096


def test_first_import_with_unknown_outcome_fences_both_roles(tmp_path):
    env, _, _, events, binding, calls = callback_environment(tmp_path)

    def lost_reply(ready):
        raise ConnectionError('lost import response')

    binding.lifecycles['runtime'].bind_replica = lost_reply
    with pytest.raises(ConnectionError, match='lost import'):
        env['resume_peer_pair']('runtime', speculative=False, admission_info={})
    assert binding.transition == 'unknown'
    assert events[-1]['source_authoritative'] is False
    with pytest.raises(RuntimeError, match='unknown'):
        env['resume_peer_pair']('tool', speculative=False, admission_info={})
    assert not any(action == 'restore' for action, _ in calls)


def test_tool_only_pause_keeps_live_runtime_and_cpu_lease(tmp_path):
    env, scheduler, _, events, binding, calls = callback_environment(tmp_path)
    scheduler.release('other')
    scheduler.resume_cpu('session', 'n0', timeout=1.)
    runtime = binding.lifecycles['runtime']
    runtime._state, runtime.resident = 'running', True
    assert not scheduler.suspend_pair('session', tool=binding.lifecycles['tool'], runtime=runtime)
    assert env['resume_peer_pair']('tool', speculative=False, admission_info={}) is None
    assert not calls and binding.current == 'n0' and binding.epoch == 0
    assert scheduler.sessions['session'][0] == 'n0'
    assert any(row.get('reason') == 'runtime_resident' for row in events)


def test_response_promotes_queued_peer_restore_before_authority_moves(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from experiment_fixtures import policy

    env, scheduler, _, events, binding, _ = callback_environment(tmp_path)
    source = env['coordinator']
    target = scheduler.domains['n1'].coordinator
    for coordinator in (source, target):
        coordinator.policy = policy('predicted-wait-snapshot', runtime_checkpoint='amortized',
            snapshot_timing=dict(initial_checkpoint_seconds=2., initial_restore_seconds=3.,
                                 prewarm_memory_budget_mib=16, demand_restore_headroom=True))
    # The selected destination fills to HIGH during transfer. Only demand fits.
    target.progress_budget_bytes = 12 * 1024**2
    vm = binding.lifecycles['tool']
    original = vm.bind_replica
    sampled = Event()
    def bind(ready):
        def full():
            sampled.set()
            return 10 * 1024**2, 100 * 1024**2
        target.physical_sample = full
        return original(ready)
    vm.bind_replica = bind
    info = {}
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(env['resume_peer_pair'], 'runtime', speculative=True, admission_info=info)
        assert sampled.wait(2)
        source.complete_model_wait('session', 'request')
        task.result(timeout=3)
    assert binding.current == 'n1'
    assert info['promoted_on_response'] and not info['speculative']
    assert target._sessions['session'].response_ready
    assert not target._waiters


def test_migrated_runtime_observes_queue_service_and_ready_on_destination(tmp_path):
    from clawbox.experiments.snapshot_timing import SnapshotCostModel
    from clawbox.experiments.worker import ExperimentWorker

    env, scheduler, _, events, binding, _ = callback_environment(tmp_path)
    source = env['coordinator']
    target = scheduler.domains['n1'].coordinator
    for domain in scheduler.domains.values():
        domain.coordinator.snapshot_costs = SnapshotCostModel(Settings(sample_window=32, quantile=.9))
        domain.arm.resources.restore_growth_margin_mib = None
    vm = binding.lifecycles['runtime']
    vm._session_binding = binding
    vm._session_resume_handler = env['resume_peer_pair']
    vm.timings = [{}]
    vm.begin_runtime_window = lambda: None
    key = source.snapshot_cost_key('session', 'runtime')
    ExperimentWorker._restore_with_one_victim(
        None, binding.domain.arm, 'session', vm, source, SimpleNamespace(write=events.append),
        role='runtime')
    assert binding.current == 'n1'
    target.observe_restore_ready('session', 'runtime', .04)
    assert not source._restore_cost_keys
    assert not source.snapshot_costs._samples
    assert target.snapshot_costs.estimate(key, 'queue')[1] == 1
    assert target.snapshot_costs.estimate(key, 'restore')[1] == 1
    assert target.snapshot_costs.estimate(key, 'ready') == (.04, 1)


def test_model_response_after_commit_before_resource_refresh(tmp_path):
    from threading import Event
    from clawbox.experiments.model_wait import ModelWait
    from clawbox.experiments.session_binding import SessionResources

    env, _, _, events, binding, _ = callback_environment(tmp_path)
    arm = Settings(policy=Settings(snapshot_timing=object(), consumes_gpu_signals=True))
    session = SessionResources(arm, env['coordinator'], None)
    env['resume_peer_pair']('runtime', speculative=False, admission_info={})
    assert binding.domain.coordinator is not session.coordinator
    for vm in binding.lifecycles.values():
        vm.checkpoint_since = lambda started: None
    wait = ModelWait(
        session_id='session', session=session, session_binding=binding,
        runtime_snapshot_enabled=True, runtime_lifecycle=binding.lifecycles['runtime'],
        lifecycle=binding.lifecycles['tool'], events=Settings(write=events.append),
        policy_events=Settings(preparation=None), signals=None, timeline={}, wait_lock=Lock(),
        tool_prewarm_gate=Lock(), prewarm_stopping=Event(), arm_cancel=None,
        progress_event=lambda *a: None, restore=None, reconnect_relay=None,
        observe_openclaw_agent_pid=None, prepare_restored_tool=None)
    from clawbox.experiments.control_timing import timing_details
    with timing_details(False):
        wait.before_model_response_ready(1, {}, dict(request_id='request', request_started_at=1, model_generated_at=2))
    assert binding.domain.coordinator._sessions['session'].response_ready
    assert any(e['event'] == 'snapshot_response_timing' for e in events)
    response = next(e for e in events if e['event'] == 'model_response_timing')
    assert response['control_stage_seconds']['model_response.snapshot_outcome'] >= 0
    assert 'spans' not in response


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
