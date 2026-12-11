import hashlib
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
    from clawbox.experiments.worker import _clawtune_tool_progress_update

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


def test_live_bridge_retains_lattice_forecast_for_execution_start():
    from clawbox.experiments.worker import _scheduler_forecast_at_admission

    assert _scheduler_forecast_at_admission(7.5, live_bridge=True) == (7.5, False)
    assert _scheduler_forecast_at_admission(7.5, live_bridge=False) == (7.5, True)
    assert _scheduler_forecast_at_admission(None, live_bridge=True) == (None, False)


def test_tool_runtime_overlay_is_authenticated_installed_and_timed(tmp_path):
    from clawbox.experiments.spec import ToolRuntimeOverlaySpec
    from clawbox.experiments.worker import (
        _install_tool_runtime_overlay, _tool_runtime_overlay_bytes,
    )
    archive = tmp_path / "overlay.tar.gz"
    archive.write_bytes(b"small authenticated overlay")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    overlay = ToolRuntimeOverlaySpec(path=archive.as_posix(), sha256=digest)
    writes, commands, events = [], [], []

    class Client:
        @staticmethod
        def write_file(sandbox, path, data):
            writes.append((sandbox, path, data))

    class Executor:
        @staticmethod
        def execute(command, timeout):
            commands.append((command, timeout))
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

    _tool_runtime_overlay_bytes.cache_clear()
    evidence = _install_tool_runtime_overlay(
        Client(), "sandbox", Executor(), overlay,
        emit=events.append, session_id="session",
    )
    assert writes[0][2] == archive.read_bytes()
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
                                  final=False, tool_names=['search']))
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
    configure_collaboration(native, 'joint', forecast_horizon_s=30,
                            event_grace_s=4, late_grace_s=1)
    assert native['collaboration_policy'] == 'joint'
    assert native['router_scores'] is True
    assert native['policy']['collaboration']['forecast_horizon_s'] == 30

    thunder = policy_cfg()
    configure_policy(thunder, 'thunderagent')
    configure_collaboration(thunder, 'joint')
    assert thunder['router_policy'] == 'thunderagent'
    assert not thunder.get('router_scores')

    thunder_kv = policy_cfg()
    configure_policy(thunder_kv, 'thunderagent')
    configure_collaboration(thunder_kv, 'joint-kv')
    assert thunder_kv['router_policy'] == 'thunderagent'
    assert all(card['overlays'] == ['continuum-retention'] for card in thunder_kv['layout'])
    assert thunder_kv['policy']['collaboration_kv_retention']['mode'] == 'prefill'
    assert thunder_kv['policy']['collaboration_kv_retention']['retention_only'] is True

    continuum_kv = policy_cfg()
    continuum_profile = (Path(__file__).parents[1] / 'serving_sim' / 'params'
                         / 'continuum' / 'qwen36-r2-sim-prefill.json')
    configure_policy(continuum_kv, 'continuum', continuum_profile)
    configure_collaboration(continuum_kv, 'joint-kv')
    assert all(card['overlays'] == ['continuum'] for card in continuum_kv['layout'])
    assert 'collaboration_kv_retention' not in continuum_kv['policy']

    native_kv = policy_cfg()
    configure_policy(native_kv, 'native')
    with pytest.raises(ValueError, match='requires thunderagent or continuum'):
        configure_collaboration(native_kv, 'joint-kv')


def test_joint_collaboration_applies_forecast_and_event_to_next_route():
    forwarded = []
    engine = SimpleNamespace(collaboration_signal=lambda event, config:
                             forwarded.append((event, config)) or True)
    front = SimpleNamespace(program_worker={'p0': 3})
    sim = SimpleNamespace(front=front, engines=[engine])
    policy = CollaborationPolicy(sim, dict(mode='joint', forecast_horizon_s=30.,
        event_grace_s=5., late_grace_s=2.))
    forecast = signal(event='handoff.forecast', remaining_s=8., valid_for_s=10.)
    assert policy.observe(forecast, 10.) is True
    assert policy.planned_worker('p0', 18.) == 3
    policy.routed(program='p0', planned=3, chosen=3, counterfactual=1)
    assert policy.stats()['counts']['route_changed'] == 1
    assert len(forwarded) == 1

    finished = signal(2, event='tool.finished', observed_at=18.)
    assert policy.observe(finished, 18.) is True
    assert policy.planned_worker('p0', 22.) == 3
    policy.release('p0')
    assert policy.planned_worker('p0', 22.) is None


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
    assert policy.observe(forecast, 10.) is True
    assert [len(rows) for rows in forwarded] == [0, 1, 0]
    counts = policy.stats()['counts']
    assert counts['overlay_targeted'] == counts['overlay_dispatches'] == 1
    assert policy.planned_worker('p0', 18.) is None
    assert policy.stats()['counts']['route_hint_disabled'] == 1

    front.program_worker.clear()
    assert policy.observe(signal(2, event='tool.finished', observed_at=18.), 18.) is True
    assert [len(rows) for rows in forwarded] == [0, 1, 0]
    assert policy.stats()['counts']['overlay_no_target'] == 1


def test_joint_kv_bridge_omits_lifecycle_notices_without_a_consumer():
    from clawbox.experiments.worker import _scheduler_signal_required

    for event in (
        'turn.started', 'tool.started', 'handoff.forecast', 'tool.progress',
        'tool.finishing', 'tool.finished', 'runtime.restore_eta', 'runtime.ready',
        'program.finished', 'program.cancelled',
    ):
        assert not _scheduler_signal_required('off', event)
    assert not _scheduler_signal_required('joint-kv', 'turn.started')
    assert not _scheduler_signal_required('joint-kv', 'tool.started')
    for event in (
        'handoff.forecast', 'tool.progress', 'tool.finishing',
        'tool.finished', 'runtime.restore_eta', 'runtime.ready',
        'program.finished', 'program.cancelled',
    ):
        assert _scheduler_signal_required('joint-kv', event)
    assert _scheduler_signal_required('joint', 'turn.started')


def test_joint_priority_marks_only_causally_planned_returns():
    cfg = policy_cfg()
    configure_policy(cfg, 'native')
    configure_collaboration(cfg, 'joint-priority')
    assert cfg['collaboration_policy'] == 'joint-priority'

    sim = SimpleNamespace(front=SimpleNamespace(program_worker={}), engines=[])
    policy = CollaborationPolicy(sim, dict(mode='joint-priority', forecast_horizon_s=30.,
        event_grace_s=5., late_grace_s=2.))
    ordinary = SimpleNamespace(collaboration_planned=None)
    returning = SimpleNamespace(collaboration_planned=3)
    assert policy.request_priority(ordinary) == 0
    assert policy.request_priority(returning) == -1
    assert policy.stats()['counts']['return_priority_requests'] == 1


def test_joint_sjf_marks_causal_short_returns_without_worker_hint():
    cfg = policy_cfg()
    configure_policy(cfg, 'thunderagent')
    configure_collaboration(cfg, 'joint-sjf', short_output_tokens=128)
    assert cfg['collaboration_policy'] == 'joint-sjf'
    assert cfg['policy']['collaboration']['short_output_tokens'] == 128

    sim = SimpleNamespace(front=SimpleNamespace(program_worker={'p0': 3}), engines=[])
    policy = CollaborationPolicy(sim, dict(mode='joint-sjf', forecast_horizon_s=30.,
        event_grace_s=5., late_grace_s=2., short_output_tokens=128))
    assert policy.observe(signal(event='tool.finished'), 10.) is True
    assert policy.causal_return('p0', 11.) is True
    assert policy.planned_worker('p0', 11.) is None
    short = SimpleNamespace(collaboration_returned=True, O=96)
    long = SimpleNamespace(collaboration_returned=True, O=256)
    ordinary = SimpleNamespace(collaboration_returned=False, O=32)
    assert policy.request_priority(short) == -1
    assert policy.request_priority(long) == 0
    assert policy.request_priority(ordinary) == 0
    policy.routed(program='p0', planned=None, chosen=2, causal_returned=True)
    assert policy.causal_return('p0', 11.) is False
    counts = policy.stats()['counts']
    assert counts['short_return_requests'] == counts['long_return_requests'] == 1


def test_joint_sjf_rescues_only_short_exact_returns_after_a_hold():
    sim = SimpleNamespace(front=SimpleNamespace(program_worker={'p0': 3}), engines=[])
    policy = CollaborationPolicy(sim, dict(mode='joint-sjf', forecast_horizon_s=30.,
        event_grace_s=5., late_grace_s=2., short_output_tokens=128))
    short = SimpleNamespace(job='p0', O=96)
    long = SimpleNamespace(job='p0', O=256)

    # Forecasts still drive priority, but only exact readiness can rescue a hold.
    assert policy.observe(signal(event='handoff.forecast', remaining_s=1.,
                                 valid_for_s=2.), 10.) is True
    assert policy.thunderagent_rescue(short, 11.) is False

    assert policy.observe(signal(2, event='tool.finished', observed_at=11.), 11.) is True
    assert policy.thunderagent_rescue(long, 12.) is False
    assert policy.thunderagent_rescue(short, 12.) is True
    assert policy.thunderagent_rescue(short, 17.) is False
    counts = policy.stats()['counts']
    assert counts['ta_rescue_requests'] == 1
    assert counts['ta_rescue_long_return'] == 1


def test_thunderagent_rescue_uses_no_classifier_lifecycle():
    from serving_sim.routers.dynamo import DynamoRouter
    from serving_sim.workload.call import Call

    seen = []
    native = SimpleNamespace(route=lambda *args: seen.append(args) or (2, 64, 4))
    router = object.__new__(DynamoRouter)
    router.ta = False
    router.scores = False
    router._now = lambda: 12.
    router._tokens = lambda call: b'prompt'
    router._session = lambda call: ('p0', False)
    call = Call(7, 'p0', SimpleNamespace(), 1, (), None,
                1, 1, None, 0., 0.)

    assert router._route(native, call, '7', 'aggregated',
                         bypass_classifier=True) == (2, 64, 4)
    assert seen[0][3] == 'prefill'
    assert seen[0][-1] == ('p0', False)


def test_prediction_and_event_ablations_consume_only_their_signal_class():
    sim = SimpleNamespace(front=SimpleNamespace(program_worker={'p0': 2}), engines=[])
    prediction = CollaborationPolicy(sim, dict(mode='prediction', forecast_horizon_s=30.,
        event_grace_s=5., late_grace_s=2.))
    assert prediction.observe(signal(event='tool.finished'), 10.) is False
    assert prediction.observe(signal(2, event='handoff.forecast', remaining_s=2., valid_for_s=3.), 10.) is True

    events = CollaborationPolicy(sim, dict(mode='events', forecast_horizon_s=30.,
        event_grace_s=5., late_grace_s=2.))
    assert events.observe(signal(event='handoff.forecast', remaining_s=2., valid_for_s=3.), 10.) is False
    assert events.observe(signal(2, event='tool.finished'), 10.) is True


@pytest.mark.parametrize('mode,accepted,rejected', [
    ('events-priority', 'tool.finished', 'handoff.forecast'),
    ('prediction-priority', 'handoff.forecast', 'tool.finished'),
])
def test_priority_ablations_share_one_action_but_keep_signal_classes(
    mode, accepted, rejected,
):
    sim = SimpleNamespace(front=SimpleNamespace(program_worker={'p0': 2}), engines=[])
    policy = CollaborationPolicy(sim, dict(mode=mode, forecast_horizon_s=30.,
        event_grace_s=5., late_grace_s=2.))
    rows = {
        'tool.finished': signal(event='tool.finished'),
        'handoff.forecast': signal(event='handoff.forecast', remaining_s=2., valid_for_s=3.),
    }
    assert policy.observe(rows[rejected], 10.) is False
    assert policy.observe(rows[accepted], 10.) is True
    assert policy.planned_worker('p0', 11.) == 2
    returning = SimpleNamespace(collaboration_planned=2)
    assert policy.request_priority(returning) == -1


def test_parallel_tool_forecasts_keep_any_live_dependency_until_one_route():
    sim = SimpleNamespace(front=SimpleNamespace(program_worker={'p0': 4}), engines=[])
    policy = CollaborationPolicy(sim, dict(mode='prediction', forecast_horizon_s=60.,
        event_grace_s=5., late_grace_s=2.))
    short = signal(event='handoff.forecast', tool_call_id=1,
                   remaining_s=2., valid_for_s=2.)
    long = signal(2, event='handoff.forecast', tool_call_id=2,
                  remaining_s=20., valid_for_s=20.)
    assert policy.observe(long, 10.) is True
    assert policy.observe(short, 11.) is True
    assert policy.planned_worker('p0', 25.) == 4
    policy.routed(program='p0', planned=4, chosen=4)
    assert policy.planned_worker('p0', 25.) is None


def test_call_carries_collaboration_plan_across_native_router_hold():
    from serving_sim.workload.call import Call
    call = Call(1, 'p0', SimpleNamespace(), 1, (), None, 1, 1, None, 0., 0.)
    assert call.collaboration_planned is None
    assert call.collaboration_counterfactual is None
    call.collaboration_planned = 3
    call.collaboration_counterfactual = 1
    assert (call.collaboration_planned, call.collaboration_counterfactual) == (3, 1)
