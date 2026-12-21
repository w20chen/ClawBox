from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from clawbox.experiments.exec_eta import ExecEtaPolicy, eligible, public_exec_tail, remaining_at_p50, revision
from clawbox.experiments.scheduler_signals import SchedulerSignals
from clawbox.experiments.spec import ClawTuneSignalsSpec


def test_tail_uses_only_public_exec_survivors():
    from tool_resource.runtime_kb import CompletedCall, RuntimeToolResourceKB

    def estimate(durations):
        calls = [CompletedCall('r', 'exec', 'cmd', 0., d) for d in durations]
        kb = RuntimeToolResourceKB.fit_public(calls)
        kb.freeze()
        return public_exec_tail(kb)

    assert estimate([3, 10, 20, 30]) is None
    assert estimate([3, 10, 20, 30, 40]) == 20
    assert revision(6, 1, 5) is None
    assert revision(30, 5, 5) is None


def test_only_expired_tool_name_fallback_is_eligible():
    lattice = dict(status='unavailable')
    tool = dict(status='available', context=['public', 'tool_name'], p50=96)
    models = {k: dict(targets=dict(duration_ms=v))
              for k, v in [('lattice', lattice), ('tool', tool)]}
    assert eligible(models)
    lattice['status'] = 'available'
    assert not eligible(models)
    lattice['status'] = 'unavailable'
    tool['p50'] = 11000
    assert not eligible(models)
    tool.update(p50=96, context=['repo', 'exact_command'])
    assert not eligible(models)


def test_long_exec_with_usable_p90_only():
    assert remaining_at_p50(10., 30000., 5.) is None
    assert remaining_at_p50(12., 17000., 5.) is None
    assert remaining_at_p50(12., 18000., 6.) is None
    assert remaining_at_p50(12., None, 5.) is None
    assert remaining_at_p50(12., float("inf"), 5.) is None
    assert remaining_at_p50(12., 18000., 5.) == 6.
    assert revision(6., 1., 5.) is None
    assert revision(22., 5., 5.) is None


def test_extended_revision_charges_delay_and_respects_horizon():
    for remaining, horizon, expected in [(10., 5., 5.), (12., 5., 7.), (30., 5., 10.), (14., 8., 6.)]:
        assert revision(remaining, .25, horizon, extend=True) == dict(
            remaining_s=remaining - .25, valid_for_s=expected - .25)
    assert revision(30., 5., 5., extend=True) is None
    assert revision(30., .25, 5., extend=False)['valid_for_s'] == 4.75


def test_default_exec_eta_policy_and_opt_out():
    from clawbox.integrations.cpu_kv import CpuKVSpec
    launch = dict(collaboration_policy='cpu-kv', cpu_kv=CpuKVSpec(
        rank_native_pauses=True, lend_native_reservations=True, pause_horizon_s=7.))
    settings = ClawTuneSignalsSpec(gpu_scheduler_bridge=True)
    assert settings.exec_eta_policy(launch) == ExecEtaPolicy(True, True, 7., True)
    assert settings.exec_eta_policy(dict(collaboration_policy='joint-kv')) == ExecEtaPolicy()
    assert ClawTuneSignalsSpec().exec_eta_policy(launch) == ExecEtaPolicy()
    for info in ('duration', 'completion'):
        reduced = ClawTuneSignalsSpec(gpu_scheduler_bridge=True, gpu_scheduler_information=info)
        assert reduced.exec_eta_policy(launch) == ExecEtaPolicy()
    for flag, field in [('conditional_exec_eta', 'conditional'), ('p90_exec_eta', 'p90'),
                        ('silent_exec_eta', 'silent')]:
        assert settings.model_copy(update={flag: False}).exec_eta_policy(launch) == (
            settings.exec_eta_policy(launch)._replace(**{field: False}))
    launch['cpu_kv'] = CpuKVSpec(rank_native_pauses=True)
    assert settings.exec_eta_policy(launch) == ExecEtaPolicy(False, True, 5., True)
    launch['cpu_kv'] = CpuKVSpec()
    assert not settings.exec_eta_policy(launch).enabled


def test_qualification_binds_each_active_change():
    from clawbox.experiments.qualification import _tool_capabilities
    from clawbox.integrations.cpu_kv import CpuKVSpec

    def capabilities(**kwargs):
        settings = ClawTuneSignalsSpec(gpu_scheduler_bridge=True, **kwargs)
        launch = dict(collaboration_policy='cpu-kv', cpu_kv=CpuKVSpec(rank_native_pauses=True))
        return _tool_capabilities(SimpleNamespace(
            execution=SimpleNamespace(clawtune_signals=settings, tool_runtime_overlay=None,
                                      kb_observation_mode='sync'),
            inference=SimpleNamespace(configuration=dict(serving_sim_launch=launch)),
            resources=SimpleNamespace(prediction_mode='host-live')))

    default = capabilities()
    for name in ('silent_exec_eta', 'extend_exec_eta', 'extend_pytest_eta'):
        assert capabilities(**{name: False}) != default
    assert 'extend_pytest_eta' not in capabilities(pytest_eta_smoothing=False)
    assert 'extend_exec_eta' not in capabilities(p90_exec_eta=False)
    assert 'exec_eta' not in capabilities(gpu_scheduler_information='duration')


def test_short_lattice_and_disabled_adapter_do_not_schedule_revisions():
    signals = SchedulerSignals(
        client=SimpleNamespace(), binding={}, session_id='s', events=None,
        collaboration='cpu-kv', settings=ClawTuneSignalsSpec(gpu_scheduler_bridge=True),
        live_bridge=True, progress_event=None, exec_eta=ExecEtaPolicy(True, True, silent=False))
    signals.forecast_tool('short', (1, 1, 'exec'), 2., p90_ms=60000.)
    signals.forecast_tool('adapter', (1, 2, 'exec'), 12., p90_ms=60000., has_adapter=True)
    assert not signals.exec_pending


@pytest.mark.parametrize('duration,event', [(.096, 'conditional_exec_eta'), (12., 'p90_exec_eta'),
                                            (2., 'silent_exec_eta'), (17., 'silent_exec_eta')])
@pytest.mark.parametrize('case', ['revise', 'original_ttl', 'disabled', 'end', 'progress', 'turn', 'cancel', 'late'])
def test_one_shot_timer_starts_at_execution_and_yields_to_real_events(monkeypatch, case, duration, event):
    sent, timers, audit = [], [], []
    now = [100.]
    monkeypatch.setattr('time.monotonic', lambda: now[0])

    def send(**fields):
        sent.append(fields)
        return {'accepted': True, 'revision': len(sent)}

    def submit(**fields):
        f = Future()
        f.set_result(send(**fields))
        return f

    loop = SimpleNamespace(call_soon_threadsafe=lambda f, *a: f(*a), time=lambda: now[0],
                           call_at=lambda *args: timers.append(args))
    signals = SchedulerSignals(
        client=SimpleNamespace(loop=loop, scheduler_signal=send, submit_scheduler_signal=submit),
        binding={'trace_id': 't'}, session_id='s', events=SimpleNamespace(write=audit.append),
        collaboration='cpu-kv', settings=ClawTuneSignalsSpec(gpu_scheduler_bridge=True,
                                                             extend_exec_eta=case != 'original_ttl'),
        live_bridge=True, progress_event=lambda *args: None,
        exec_eta=ExecEtaPolicy() if case == 'disabled' else ExecEtaPolicy(True, True, silent=True))
    signals.start_turn(2)
    silent = event == 'silent_exec_eta'
    signals.forecast_tool('e', signals.tool_identity('e', 'exec'), duration, p90_ms=42000.,
                          public_tail=30., has_adapter=silent)
    assert not timers and not sent
    now[0] += 20
    signals.tool_progress(dict(execution_id='e', phase='start'))
    assert sent[0]['remaining_s'] == duration
    if case == 'disabled':
        assert not timers
        return
    (when, callback, *args), = timers
    assert when == 120. + max(10., duration)
    if case == 'end':
        signals.tool_progress(dict(execution_id='e', phase='end'))
    if case == 'cancel':
        signals.finish(True, completed=False)
    if case == 'turn':
        signals.start_turn(3)
    if case == 'progress':
        signals.clawtune_signal(dict(type='execution.progress', observed_at=100., identity=dict(execution_id='e'),
                                     payload=dict(remaining_duration_ms=9000)))
    now[0] = when + (5 if case == 'late' else .25)
    before = len(sent)
    callback(*args)
    if case in ('revise', 'original_ttl'):
        assert sent[1] == dict(sent[0], remaining_s=9.75 if silent else 29.75,
                               valid_for_s=4.75 if silent or case == 'original_ttl' else 9.75)
        assert audit[-1]['event'] == event
        if silent:
            signals.clawtune_signal(dict(type='execution.progress', observed_at=100.,
                                         identity=dict(execution_id='e'), payload=dict(remaining_duration_ms=2000)))
            assert [s['event'] for s in sent[2:]] == ['tool.progress', 'tool.finishing']
            assert all(s['tool_call_id'] == sent[0]['tool_call_id'] for s in sent)
    else:
        assert len(sent) == before


@pytest.mark.parametrize('level,expected', [
    ('completion', ['tool.finished', 'runtime.ready', 'program.finished']),
    ('duration', ['handoff.forecast', 'runtime.restore_eta', 'tool.finished', 'runtime.ready', 'program.finished']),
    ('all', ['handoff.forecast', 'runtime.restore_eta', 'tool.progress', 'tool.finishing',
             'tool.finished', 'runtime.ready', 'program.finished']),
])
def test_information_controls_preserve_completion_and_teardown(level, expected):
    sent, log = [], []
    def send(**fields):
        sent.append(fields['event'])
        return {'accepted':True, 'revision':len(sent)}
    s=SchedulerSignals(client=SimpleNamespace(scheduler_signal=send), binding={'trace_id':'t'},
        session_id='s', events=SimpleNamespace(write=log.append), collaboration='joint-kv',
        settings=ClawTuneSignalsSpec(gpu_scheduler_bridge=True, gpu_scheduler_information=level),
        live_bridge=True, progress_event=lambda *a:None)
    for event in ['handoff.forecast', 'runtime.restore_eta', 'tool.progress', 'tool.finishing',
                  'tool.finished', 'runtime.ready', 'program.finished']:
        s.publish(event, wait=True, turn_id=1, remaining_s=10.)
    assert sent==expected
    filtered=[e['signal'] for e in log if e['event']=='gpu_scheduler_information_filtered']
    assert len(filtered)+len(sent)==7
