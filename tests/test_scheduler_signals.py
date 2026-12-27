import hashlib
from concurrent.futures import Future
from pathlib import Path
import pytest
from types import SimpleNamespace

from serving_sim.signals.scheduler_signals import (
    SchedulerSignalError,
    SchedulerSignalStore,
    request_metadata,
)
from serving_sim.policies.config import configure_policy
from serving_sim.policies.collaboration import CollaborationPolicy, configure_collaboration


def signal(revision=1, event='tool.progress', **fields):
    value = dict(protocol=1, event=event, program_id='p0', turn_id=2,
                 revision=revision, observed_at=10.0)
    if event.startswith('tool.'):
        value.update(tool_call_id=2, tool_names=['search'])
    value.update(fields)
    return value


def test_live_tool_progress_is_aged_once_and_crosses_finishing_threshold():
    from clawbox.experiments.scheduler_signals import _clawtune_tool_progress_update

    message = {
        'type': 'execution.progress',
        'identity': {'execution_id': 'exec-1'},
        'observed_at': 100., 'expires_at': 103.,
        'payload': {'remaining_duration_ms': 6000.},
    }
    update = _clawtune_tool_progress_update(
        message, received_at=101., finishing_lead_s=5.,
    )
    assert update['remaining_s'] == pytest.approx(5.)
    assert update['valid_for_s'] == pytest.approx(2.)
    assert update['finishing'] is True
    assert _clawtune_tool_progress_update(
        {**message, 'payload': {'remaining_duration_ms': 7000.}},
        received_at=101., finishing_lead_s=5.,
    )['finishing'] is False


@pytest.mark.parametrize('policy,live', [('off', False), ('joint-kv', False), ('joint-kv', True), ('cpu-kv', False), ('cpu-kv', True)])
def test_tool_forecast_timing_identity_and_teardown(policy, live, monkeypatch):
    from clawbox.experiments.scheduler_signals import SchedulerSignals

    sent, progress, audit = [], [], []

    def send(**fields):
        sent.append(fields)
        return {'accepted': True, 'revision': len(sent)}

    def submit(**fields):
        future = Future()
        future.set_result(send(**fields))
        return future

    signals = SchedulerSignals(
        client=SimpleNamespace(scheduler_signal=send, submit_scheduler_signal=submit),
        binding={'trace_id': 'trace'}, session_id='session', collaboration=policy,
        settings=SimpleNamespace(gpu_scheduler_information='all', finishing_lead_seconds=5, progress_min_delta_seconds=.5,
                                 progress_min_interval_seconds=1),
        live_bridge=live, events=SimpleNamespace(write=audit.append),
        progress_event=lambda *args: progress.append(args),
    )
    signals.start_turn(2)
    if signals.coordinated:
        identity = signals.tool_identity('e', 'bash')
        signals.forecast_tool('e', identity, 7.5)
    assert len(sent) == int(policy != 'off' and not live)
    signals.start_turn(3)
    signals.tool_progress({'execution_id': 'e', 'phase': 'start'})
    assert len(sent) == int(policy != 'off')
    monkeypatch.setattr('time.time', lambda: 101.)
    for _ in range(2):
        signals.clawtune_signal({
            'type': 'execution.progress', 'observed_at': 100., 'expires_at': 103.,
            'identity': {'execution_id': 'e'}, 'payload': {'remaining_duration_ms': 6000},
        })
    signals.tool_progress({'execution_id': 'e', 'phase': 'end'})
    signals.tool_event('e', 'tool.finished')
    signals.finish(False, completed=True)
    signals.finish(True, completed=False)
    assert progress == [('start', 'e'), ('complete', 'e')]
    assert not signals.forecasts and not signals.progress_updates
    assert sum(e['event'] == 'clawtune_scheduler_signal' for e in audit) == 2
    assert sent[-1]['event'] == 'program.finished' and sent[-1]['turn_id'] == 3
    if policy == 'off':
        assert len(sent) == 1 and not signals.tools and not signals.sent
    else:
        assert [e['event'] for e in sent[:-1]] == [
            'handoff.forecast', 'tool.progress', 'tool.finishing', 'tool.finished',
        ]
        assert [e['remaining_s'] for e in sent[:3]] == [7.5, 5., 5.]
        assert all((e['turn_id'], e['tool_call_id'], e['tool_names']) == (2, 1, ['bash'])
                   for e in sent[:-1])


@pytest.mark.parametrize('policy', ['joint-kv', 'cpu-kv'])
def test_worker_live_tool_bridge_selection(policy):
    from clawbox.experiments.scheduler_signals import live_tool_bridge_enabled
    assert live_tool_bridge_enabled(requested=True, backend='serving_sim', collaboration=policy)
    assert not live_tool_bridge_enabled(requested=False, backend='serving_sim', collaboration=policy)
    assert not live_tool_bridge_enabled(requested=True, backend='replay', collaboration=policy)
    assert not live_tool_bridge_enabled(requested=True, backend='serving_sim', collaboration='off')


def test_pytest_smoothing_requires_live_bridge():
    from clawbox.experiments.spec import ClawTuneSignalsSpec

    assert not ClawTuneSignalsSpec().pytest_eta_smoothing
    default = ClawTuneSignalsSpec(gpu_scheduler_bridge=True)
    assert default.pytest_eta_smoothing
    assert ClawTuneSignalsSpec.model_validate(default.model_dump()) == default
    assert not ClawTuneSignalsSpec(gpu_scheduler_bridge=True, pytest_eta_smoothing=False).pytest_eta_smoothing
    with pytest.raises(ValueError, match='pytest_eta_smoothing requires gpu_scheduler_bridge'):
        ClawTuneSignalsSpec(pytest_eta_smoothing=True)


@pytest.fixture
def progress_bridge(monkeypatch):
    from clawbox.experiments.scheduler_signals import SchedulerSignals
    from clawbox.experiments.spec import ClawTuneSignalsSpec

    def create(enabled=None, extend=True):
        sent = []

        def send(**fields):
            sent.append(fields)
            return {'accepted': True, 'revision': len(sent)}

        def submit(**fields):
            future = Future()
            future.set_result(send(**fields))
            return future

        signals = SchedulerSignals(
            client=SimpleNamespace(scheduler_signal=send, submit_scheduler_signal=submit),
            binding={'trace_id': 'trace'}, session_id='s', collaboration='joint-kv',
            settings=ClawTuneSignalsSpec(gpu_scheduler_bridge=True, extend_pytest_eta=extend, **(
                {} if enabled is None else {'pytest_eta_smoothing': enabled})),
            live_bridge=True, events=SimpleNamespace(write=lambda row: None),
            progress_event=lambda *args: None,
        )

        def update(t, seconds, execution='a', source='pytest.completed_percent', kind='estimated', ttl=2.):
            monkeypatch.setattr('time.time', lambda: t + .125)
            signals.clawtune_signal(dict(
                type='execution.progress', observed_at=t, expires_at=t + ttl,
                identity=dict(execution_id=execution),
                payload=dict(remaining_duration_ms=seconds * 1000,
                             remaining_source=source, remaining_kind=kind),
            ))

        return signals, sent, update
    return create


@pytest.mark.parametrize('source', ['pytest.completed_percent', 'pytest.completed_tests'])
def test_pytest_smoothing_is_per_execution_and_drives_finishing(progress_bridge, source):
    signals, sent, update = progress_bridge()
    update(10, 100.125, source=source)
    update(12, 1.125, source=source)
    update(13, 25.125, execution='b', source=source)
    assert [row['remaining_s'] for row in sent] == [100., 10., 25.]
    assert all(row['event'] == 'tool.progress' for row in sent)
    update(14, 2.625, source=source)
    assert [row['event'] for row in sent[-2:]] == ['tool.progress', 'tool.finishing']
    assert all(row['remaining_s'] == 5. for row in sent[-2:])
    assert [row['valid_for_s'] for row in sent] == [9.875, 1.875, 9.875, 1.875, 1.875]
    update(16, 1.125, source=source)
    assert sum(row['event'] == 'tool.finishing' for row in sent) == 1
    signals.tool_event('a', 'tool.finished')
    update(17, 10., source=source)
    assert sent[-1]['event'] == 'tool.finished'
    assert set(signals.progress_updates) == {'b'}
    signals.finish(True, completed=False)
    update(18, 10., execution='b', source=source)
    assert not signals.progress_updates and sent[-1]['event'] == 'program.cancelled'


def test_long_pytest_validity_requires_both_estimates_and_early_progress(progress_bridge):
    signals, sent, update = progress_bridge()
    update(1, 60., ttl=.125)
    assert not sent and not signals.progress_updates
    update(10, 15.125)
    update(12, 14.125)  # Raw below threshold.
    update(14, 15.125)  # Smoothed below threshold.
    update(30, 21.125)  # More elapsed than the smoothed residual.
    update(31, 21.125, execution='b')
    assert [s['valid_for_s'] for s in sent] == [9.875, 1.875, 1.875, 1.875, 9.875]
    assert [s.get('max_delivery_s') for s in sent] == [1.875, None, None, None, 1.875]


@pytest.mark.parametrize('smooth,extend', [(False, True), (True, False)])
def test_long_pytest_validity_opt_out(progress_bridge, smooth, extend):
    _, sent, update = progress_bridge(smooth, extend)
    update(10, 100.)
    assert sent[0]['valid_for_s'] == 1.875 and 'max_delivery_s' not in sent[0]


def test_pytest_smoothing_preserves_raw_throttle_and_skips_suppressed_samples(progress_bridge):
    for enabled in (False, True):
        _, sent, update = progress_bridge(enabled)
        update(10, 100.125)
        update(12, 9.125)
        update(12.25, 8.875)  # Same raw deadline, far from smoothed deadline.
        update(11, 900.)  # Late callback.
        update(13, 30.125)
        assert [row['remaining_s'] for row in sent] == [100., 30. if enabled else 9., 30.]


@pytest.mark.parametrize('source,kind', [
    ('pytest.completed_percent', 'exact'), ('curl.time_left', 'estimated'),
    ('pytest.unknown', 'estimated'),
])
def test_pytest_smoothing_excludes_exact_and_other_sources(progress_bridge, source, kind):
    _, sent, update = progress_bridge()
    update(10, 100.125)
    update(11, 30.125, source=source, kind=kind)
    assert sent[-1]['valid_for_s'] == 1.875 and 'max_delivery_s' not in sent[-1]
    update(12, 1.125, source=source, kind=kind)
    assert [row['event'] for row in sent] == ['tool.progress'] * 3 + ['tool.finishing']
    assert [row['remaining_s'] for row in sent] == [100., 30., 1., 1.]


@pytest.mark.parametrize('cancelled', [True, False])
def test_late_ssh_completion_after_terminal_stays_local(cancelled):
    from clawbox.experiments.scheduler_signals import SchedulerSignals

    audit, progress, sent = [], [], []
    def acknowledge(**fields):
        sent.append(fields['event'])
        return {'accepted': True, 'revision': 1}

    signals = SchedulerSignals(
        client=SimpleNamespace(scheduler_signal=acknowledge),
        binding={'trace_id': 'trace'}, session_id='session', collaboration='joint-kv',
        settings=SimpleNamespace(gpu_scheduler_information='all'), live_bridge=True, events=SimpleNamespace(write=audit.append),
        progress_event=lambda *args: progress.append(args))
    signals.finish(cancelled, completed=not cancelled)
    signals.tool_progress({'execution_id': 'late', 'phase': 'end'})
    signals.publish('runtime.ready', turn_id=1)
    assert sent == ['program.cancelled' if cancelled else 'program.finished']
    assert progress == [('complete', 'late')]
    assert [e['signal'] for e in audit if e.get('reason') == 'program_already_terminal'] == [
        'tool.finished', 'runtime.ready']


@pytest.mark.parametrize('matched', [True, False])
def test_tool_runtime_overlay_is_authenticated_installed_and_timed(tmp_path, monkeypatch, matched):
    import subprocess
    from clawbox.experiments.spec import ToolRuntimeOverlaySpec
    from clawbox.experiments.worker import (
        _install_tool_runtime_overlay, _tool_runtime_overlay_bytes,
    )
    archive = tmp_path / "overlay.tar.gz"
    archive.write_bytes(b"small authenticated overlay")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    # The guest contract uses a slash-rooted host path. On Windows resolve
    # the same temporary file on its own drive without passing a drive prefix.
    if archive.drive:
        monkeypatch.chdir(tmp_path)
    overlay = ToolRuntimeOverlaySpec(path=archive.as_posix()[len(archive.drive):], sha256=digest)
    writes, commands, events = [], [], []

    class Client:
        @staticmethod
        def write_file(sandbox, path, data):
            writes.append((sandbox, path, data))

    class Executor:
        @staticmethod
        def execute(command, timeout):
            subprocess.run(['/bin/sh', '-n', '-c', command], check=True)
            commands.append((command, timeout))
            if len(commands) == 1:
                return SimpleNamespace(exit_code=0 if matched else 1,
                                       stdout='bridge-ready-v1', stderr='')
            return SimpleNamespace(exit_code=0, stdout='', stderr='')

    _tool_runtime_overlay_bytes.cache_clear()
    evidence = _install_tool_runtime_overlay(
        Client(), "sandbox", Executor(), overlay,
        emit=events.append, session_id="session", bridge_options={},
    )
    assert evidence['skipped_exact_match'] is evidence['prewarm_preserved'] is matched
    assert evidence['prewarm_triggered'] is not matched
    assert 'tool-runtime-overlay.json' in commands[0][0] and 'guest-collector.token' in commands[0][0]
    assert 'pkill' not in commands[0][0]
    if matched:
        assert not writes and len(commands) == 1 and evidence['uploaded_bytes'] == 0
    else:
        assert writes[0][2] == archive.read_bytes()
        install = commands[1][0]
        assert install.index('sha256sum -c') < install.index('pkill') < install.index('tar -xzf')
        assert install.index('tar -xzf') < install.index('--prewarm --ready-file')
        assert 'until test -s /run/clawtune/prewarmed' in install
    assert digest in commands[0][0]
    assert "tool_progress_signals" in commands[0][0]
    assert evidence == events[0]
    assert evidence["bytes"] == len(archive.read_bytes())
    assert evidence["service_seconds"] >= 0


def test_tool_runtime_overlay_rejects_changed_or_oversized_input(tmp_path):
    from clawbox.experiments.worker import _tool_runtime_overlay_bytes
    archive = tmp_path / "overlay.tar.gz"
    archive.write_bytes(b"changed")
    _tool_runtime_overlay_bytes.cache_clear()
    with pytest.raises(RuntimeError, match="SHA256 mismatch"):
        _tool_runtime_overlay_bytes(archive.as_posix(), "0" * 64, 100)
    with pytest.raises(RuntimeError, match="above the configured"):
        _tool_runtime_overlay_bytes(
            archive.as_posix(), hashlib.sha256(archive.read_bytes()).hexdigest(), 1,
        )


def test_monotonic_revision_duplicate_and_conflict():
    store = SchedulerSignalStore()
    first = signal(remaining_s=3.0, valid_for_s=1.0)
    assert store.observe(first, 10.0)['duplicate'] is False
    assert store.observe(dict(first), 10.0)['duplicate'] is True
    with pytest.raises(SchedulerSignalError, match='different contents') as exc:
        store.observe(dict(first, remaining_s=2.0), 10.0)
    assert exc.value.status_code == 409
    store.observe(signal(3, event='tool.finished'), 11.0)
    with pytest.raises(SchedulerSignalError, match='stale revision'):
        store.observe(signal(2, event='tool.started'), 11.0)


def test_forecast_expires_without_erasing_audit():
    store = SchedulerSignalStore()
    store.observe(signal(remaining_s=3.0, valid_for_s=1.0), 10.0)
    assert store.snapshot('p0', 10.5)['remaining_s'] == 3.0
    expired = store.snapshot('p0', 11.0)
    assert expired['forecast_expired'] is True
    assert 'remaining_s' not in expired
    assert 'remaining_s' in store.audit[0]


@pytest.mark.parametrize('arrival,expiry', [(11.99, 20.), (12., 12.), (14., 12.)])
def test_delivery_deadline_is_distinct_from_progress_validity(arrival, expiry):
    store = SchedulerSignalStore()
    message = signal(remaining_s=30., valid_for_s=10., max_delivery_s=2.)
    store.observe(message, arrival)
    assert store.audit[0]['expires_at'] == expiry
    assert store.observe(message, 15.)['duplicate']
    assert ('remaining_s' in store.snapshot('p0', 15.)) == (arrival < 12.)
    assert store.snapshot('p0', 20.)['forecast_expired']
    for bad in (0, 11, float('nan'), True):
        with pytest.raises(SchedulerSignalError, match='max_delivery_s'):
            store.observe(dict(message, max_delivery_s=bad), 15.)
    with pytest.raises(SchedulerSignalError, match='max_delivery_s'):
        store.observe(dict(message, event='tool.finishing'), 15.)


def test_terminal_is_final_and_future_observation_is_rejected():
    store = SchedulerSignalStore()
    terminal = signal(event='program.finished', completed=True)
    assert store.observe(terminal, 10.0)['terminal'] is True
    with pytest.raises(SchedulerSignalError, match='already terminal'):
        store.observe(signal(2, event='turn.started'), 11.0)
    with pytest.raises(SchedulerSignalError, match='ahead'):
        SchedulerSignalStore().observe(signal(observed_at=12.0), 11.0)


def test_event_specific_fields_are_required():
    value = signal(event='handoff.forecast')
    with pytest.raises(SchedulerSignalError, match='handoff.forecast requires'):
        SchedulerSignalStore().observe(value, 10.0)
    value = signal(event='tool.started')
    del value['tool_names']
    with pytest.raises(SchedulerSignalError, match='tool.started requires'):
        SchedulerSignalStore().observe(value, 10.0)


def test_request_metadata_is_strict_and_causal_fields_are_explicit():
    value = request_metadata(dict(protocol=1, program_id='p', turn_id=1,
                                  tool_names=['search']))
    assert 'final' not in value
    with pytest.raises(SchedulerSignalError, match='unknown'):
        request_metadata(dict(value, final=True))
    assert value['tool_names'] == ['search']
    with pytest.raises(SchedulerSignalError, match='unknown'):
        request_metadata(dict(value, remaining_s=1.0))
    with pytest.raises(SchedulerSignalError, match='positive integer'):
        request_metadata(dict(value, turn_id=0))


def policy_cfg(cards=2):
    return dict(router='dynamo', layout=[dict(role='A', overlays=[]) for _ in range(cards)],
                topology=dict(router=dict(affinity_s=0)), validity={})


def test_policy_configuration_records_implementation_and_digests(tmp_path):
    native = policy_cfg()
    configure_policy(native, 'native')
    assert native['router_policy'] == 'kv'
    assert native['policy']['name'] == 'native'

    thunder = policy_cfg()
    configure_policy(thunder, 'thunderagent')
    assert thunder['router_policy'] == 'thunderagent'
    assert thunder['topology']['router']['affinity_s'] == 1800
    assert len(thunder['policy']['policy_yaml_sha256']) == 64

    profile = tmp_path / 'profile.json'
    profile.write_text('{}')
    continuum = policy_cfg()
    configure_policy(continuum, 'continuum', profile)
    assert continuum['layout'][0]['overlays'] == ['continuum']
    assert continuum['policy']['profile_sha256'] == continuum['layout'][0]['continuum_profile_sha256']


def test_collaboration_configuration_is_public_and_preserves_thunder_classifier():
    native = policy_cfg()
    configure_policy(native, 'native')
    configure_collaboration(native, 'off')
    assert native['collaboration_policy'] == 'off'
    assert not native.get('router_scores')

    thunder_kv = policy_cfg()
    configure_policy(thunder_kv, 'thunderagent')
    configure_collaboration(thunder_kv, 'joint-kv', forecast_horizon_s=30)
    assert thunder_kv['policy']['collaboration']['forecast_horizon_s'] == 30
    assert thunder_kv['router_policy'] == 'thunderagent'
    assert all(card['overlays'] == ['continuum-retention'] for card in thunder_kv['layout'])
    assert thunder_kv['policy']['collaboration_kv_retention']['mode'] == 'prefill'
    assert thunder_kv['policy']['collaboration_kv_retention']['retention_only'] is True

    control = policy_cfg()
    configure_policy(control, 'thunderagent')
    configure_collaboration(control, 'retention-only')
    assert control['policy']['collaboration_kv_retention'] == thunder_kv['policy']['collaboration_kv_retention']
    assert control['layout'] == thunder_kv['layout']

    continuum_kv = policy_cfg()
    continuum_profile = (Path(__file__).parents[1] / 'serving_sim' / 'params'
                         / 'continuum' / 'qwen36-r2-sim-prefill.json')
    configure_policy(continuum_kv, 'continuum', continuum_profile)
    configure_collaboration(continuum_kv, 'joint-kv')
    assert all(card['overlays'] == ['continuum'] for card in continuum_kv['layout'])
    assert 'collaboration_kv_retention' not in continuum_kv['policy']
    assert not continuum_kv.get('router_scores')

    native_kv = policy_cfg()
    configure_policy(native_kv, 'native')
    with pytest.raises(ValueError, match='requires thunderagent or continuum'):
        configure_collaboration(native_kv, 'joint-kv')


@pytest.mark.parametrize('mode', [
    'events', 'prediction', 'joint', 'events-priority', 'prediction-priority',
    'joint-priority', 'joint-sjf',
])
def test_removed_modes_fail_before_installing_an_overlay(mode):
    cfg = policy_cfg()
    configure_policy(cfg, 'thunderagent')
    with pytest.raises(ValueError, match='collaboration_policy'):
        configure_collaboration(cfg, mode)
    assert all(not card['overlays'] for card in cfg['layout'])


def test_off_ignores_forecasts_and_events():
    sim = SimpleNamespace(front=SimpleNamespace(program_worker={'p0': 1}))
    policy = CollaborationPolicy(sim, dict(mode='off'))
    assert not policy.observe(signal(event='handoff.forecast', remaining_s=8., valid_for_s=10.))
    assert not policy.observe(signal(2, event='tool.finished'))
    assert not policy.observe(signal(3, event='program.finished'))
    assert policy.stats()['counts'] == dict(received=3, ignored_by_mode=2, terminal=1)


def test_joint_kv_sends_retention_update_only_to_current_worker():
    forwarded = [[], [], []]
    engines = [
        SimpleNamespace(collaboration_signal=lambda event, config, i=i:
                        forwarded[i].append((event, config)) or True)
        for i in range(3)
    ]
    front = SimpleNamespace(
        program_worker={'p0': 1},
        engine={i: engine for i, engine in enumerate(engines)},
    )
    sim = SimpleNamespace(front=front, engines=engines)
    policy = CollaborationPolicy(sim, dict(mode='joint-kv', forecast_horizon_s=30.,
        event_grace_s=5., late_grace_s=2.))

    forecast = signal(event='handoff.forecast', remaining_s=8., valid_for_s=10.)
    assert policy.observe(forecast) is True
    assert [len(rows) for rows in forwarded] == [0, 1, 0]
    counts = policy.stats()['counts']
    assert counts['overlay_targeted'] == counts['overlay_dispatches'] == 1
    front.program_worker['p0'] = 2
    assert policy.observe(signal(2, event='tool.finished', observed_at=18.))
    assert [len(rows) for rows in forwarded] == [0, 1, 1]
    assert not policy.observe(signal(3, event='program.cancelled'))

    front.program_worker.clear()
    assert policy.observe(signal(4, event='runtime.ready', program_id='other'))
    assert [len(rows) for rows in forwarded] == [0, 1, 1]
    assert policy.stats()['counts']['overlay_no_target'] == 1


def test_joint_kv_bridge_omits_lifecycle_notices_without_a_consumer():
    from clawbox.experiments.scheduler_signals import _scheduler_signal_required

    for event in (
        'turn.started', 'tool.started', 'handoff.forecast', 'tool.progress',
        'tool.finishing', 'tool.finished', 'runtime.restore_eta', 'runtime.ready',
    ):
        assert not _scheduler_signal_required('off', event)
    for event in ('program.finished', 'program.cancelled'):
        assert _scheduler_signal_required('off', event)
    assert not _scheduler_signal_required('joint-kv', 'turn.started')
    assert not _scheduler_signal_required('joint-kv', 'tool.started')
    for event in (
        'handoff.forecast', 'tool.progress', 'tool.finishing',
        'tool.finished', 'runtime.restore_eta', 'runtime.ready',
        'program.finished', 'program.cancelled',
    ):
        assert _scheduler_signal_required('joint-kv', event)


@pytest.mark.parametrize('held', [False, True])
def test_native_worker_owns_kv_after_immediate_or_deferred_admission(held):
    from serving_sim.routers.dynamo import DynamoRouter
    from serving_sim.workload.call import Call

    requests, submitted, released = [], [], []
    router = object.__new__(DynamoRouter)
    router.sim = SimpleNamespace(t=12.)
    router.ta = True
    router.tick_ms = 1
    router.scores = False
    router._now = lambda: router.sim.t
    router._tokens = lambda call: b'prompt'
    router.book, router.held = {}, {}
    router.program_worker = {'p0': 1}
    router.agg = SimpleNamespace(
        route=lambda *args: requests.append(args) or (None if held else (2, 1, 0)),
        take_released=lambda: [('7', 2, 1, 0)],
        release_program=released.append,
    )
    worker = SimpleNamespace(idx=2, e={'max_model_len': 4096},
                             submit=lambda *args: submitted.append(args))
    router.engine = {2: worker}
    router.engines = [worker]
    router.pool = {'A': router.engines}
    call = Call(7, 'p0', SimpleNamespace(), 1, (), None, 1, 1, None, 0., 10.)
    router.route(call)
    assert requests == [(12., '7', b'prompt', 'aggregated', False, None, ('p0', False))]
    if held:
        assert not submitted and router.held == {7: call}
        assert router.program_worker == {'p0': 1}
        router._release_held()
        assert not router.held
    assert submitted == [(call, 'agg')]
    assert router.program_worker == {'p0': 2}
    router.on_release('p0')
    assert released == ['p0']
    assert router.program_worker == {}
