import asyncio
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
import pytest

from clawbox.experiments.response_history import ResponseDurationHistory, ResponseHistoryForecasts
from clawbox.experiments.spec import ClawTuneSignalsSpec, ExperimentSpec
from clawbox.experiments.scheduler_signals import SchedulerSignals


def test_history_uses_only_completed_surviving_responses_and_bounds_storage():
    h = ResponseDurationHistory(capacity=16)
    assert h.estimate(False, 0)[0] is None
    for n in range(1, 17):
        h.complete(False, float(n))
    assert h.estimate(False, 0) == (9., 5., 16, 'followup')
    assert h.estimate(False, 8) == (5., 3., 8, 'all')
    assert h.estimate(False, 16)[0] is None
    h.complete(True, 100.)
    assert len(h.recent) == 16 and len(h.values['all']) == 16
    assert h.estimate(True, 0)[0] == 10.


def test_clock_ticks_without_gpu_events_and_cancelled_requests_never_train():
    now = [0.]
    events = []
    f = ResponseHistoryForecasts(interval=.5, validity=2, clock=lambda: now[0],
                                publish=events.append, clusters=2)
    for _ in range(16):f.histories[0].complete(False, 10.)
    f.begin('s', 'r', 0, False)
    f.tick()
    assert events[-1]['remaining_s'] == 10
    now[0] = 2
    f.tick()
    assert events[-1]['remaining_s'] == 8 and events[-1]['remaining_p25_s'] == 8
    assert events[-1]['target'] == 'host_response_ready'
    f.finish('r', successful=False)
    assert len(f.histories[0].recent) == 16
    f.begin('s', 'q', 1, True)
    f.tick()
    assert events[-1]['remaining_s'] is None
    now[0] = 5
    f.finish('q', successful=True)
    assert f.histories[1].recent[-1][1] == 3
    assert not f.active
    assert not f.log_native('q', 'queued', 'e')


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


def test_source_configuration_is_validated_and_reaches_resolved_policy():
    with pytest.raises(ValueError, match='require gpu_response_forecasts'):
        ClawTuneSignalsSpec(gpu_response_forecasts=False, gpu_response_forecast_source='history')
    with pytest.raises(ValueError, match='requires gpu_scheduler_bridge'):
        ClawTuneSignalsSpec(gpu_scheduler_information='completion')
    from test_experiment_design import base
    raw=base()
    raw.setdefault('execution',{}).setdefault('clawtune_signals',{})['gpu_response_forecast_source']='history'
    spec=ExperimentSpec.model_validate(raw)
    assert all(p.gpu_response_forecast_source=='history' for p in spec.policies)


def test_local_forecast_accepted_only_by_matching_policy():
    from test_gpu_policy import coordinator, waiting, forecast
    for mode in ('history','gpu'):
        c=coordinator(gpu_response_forecast_source=mode)
        waiting(c, 's', 'r')
        event=forecast()
        event.update(session_id='s',request_id='r',remaining_s=20.)
        event.update(source='conditional_response_duration', output_length_source='unused',
                     target='host_response_ready',phase='waiting')
        result=c.observe_gpu_signal('s','r',event)
        assert (result['estimated_response_remaining_seconds'] is not None)==(mode=='history')
