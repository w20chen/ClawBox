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


def test_default_exec_eta_policy_and_opt_out():
    from clawbox.integrations.cpu_kv import CpuKVSpec
    launch = dict(collaboration_policy='cpu-kv', cpu_kv=CpuKVSpec(
        rank_native_pauses=True, lend_native_reservations=True, pause_horizon_s=7.))
    settings = ClawTuneSignalsSpec(gpu_scheduler_bridge=True)
    assert settings.exec_eta_policy(launch) == (True, True, 7.)
    assert settings.exec_eta_policy(dict(collaboration_policy='joint-kv')) == ExecEtaPolicy()
    assert ClawTuneSignalsSpec().exec_eta_policy(launch) == ExecEtaPolicy()
    for info in ('duration', 'completion'):
        reduced = ClawTuneSignalsSpec(gpu_scheduler_bridge=True, gpu_scheduler_information=info)
        assert reduced.exec_eta_policy(launch) == ExecEtaPolicy()
    assert settings.model_copy(update={'conditional_exec_eta': False}).exec_eta_policy(launch) == (False, True, 7.)
    assert settings.model_copy(update={'p90_exec_eta': False}).exec_eta_policy(launch) == (True, False, 7.)
    launch['cpu_kv'] = CpuKVSpec(rank_native_pauses=True)
    assert settings.exec_eta_policy(launch) == (False, True, 5.)


@pytest.mark.parametrize('duration,event', [(.096, 'conditional_exec_eta'), (12., 'p90_exec_eta')])
@pytest.mark.parametrize('case', ['revise', 'disabled', 'end', 'progress', 'turn', 'cancel', 'late'])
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
        collaboration='cpu-kv', settings=ClawTuneSignalsSpec(gpu_scheduler_bridge=True),
        live_bridge=True, progress_event=lambda *args: None,
        exec_eta=ExecEtaPolicy() if case == 'disabled' else ExecEtaPolicy(True, True))
    signals.start_turn(2)
    signals.forecast_tool('e', signals.tool_identity('e', 'exec'), duration, p90_ms=42000., public_tail=30.)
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
    if case == 'revise':
        assert sent[1] == dict(sent[0], remaining_s=29.75, valid_for_s=4.75)
        assert audit[-1]['event'] == event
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
