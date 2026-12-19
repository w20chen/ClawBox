"""Verify phase ablations over actual HTTP/SSE, preserving model completion."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import json
import time

import pytest
from test_serving_sim_gateway import simulator, client_factory, complete
from clawbox.experiments.spec import ClawTuneSignalsSpec


@pytest.mark.parametrize('mode,kept', [
    ('all', {'queued', 'decoding', 'finished'}),
    ('no_queue', {'decoding', 'finished'}),
    ('no_decode', {'queued', 'finished'}),
])
def test_filter_only_selected_forecast_phase(client_factory, mode, kept):
    done = Event(); seen = []
    def callback(record):
        seen.append(record.copy())
        if record.get('phase') == 'finished': done.set()
    with simulator() as server, client_factory(server, response_information=mode) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(complete, client, callback)
            assert server.started.wait(2)
            cases = [('queued', 3.), ('decoding', 3.), ('queued', None),
                     ('decoding', None), ('unknown', None), ('finished', None)]
            for sequence, (phase, remaining) in enumerate(cases, 2):
                server.signals.put(('signal', f'epoch:{sequence}', dict(
                    event='response_forecast', phase=phase, role='A', engine_id='card-0',
                    session_id='session', request_id='request', wall_t=time.time(), t=1.,
                    remaining_s=remaining, valid_for_s=2.)))
            assert done.wait(3)
            forecasts = [r for r in seen if r['event']=='response_forecast']
            assert {r['phase'] for r in forecasts if r['remaining_s'] is not None} == kept-{'finished'}
            assert {r['phase'] for r in forecasts if r['remaining_s'] is None} == {'queued', 'decoding', 'unknown', 'finished'}
            server.finish.set()
            result = response.result(3)
            assert b'actual GPU output' in result[2] and b'[DONE]' in result[2]
    rows = [json.loads(line) for line in (client.output/'observations.jsonl').read_text().splitlines()]
    filtered = [r for r in rows if r.get('forecast_information_filtered')]
    assert len(filtered) == (0 if mode=='all' else 1)
    assert all(r['remaining_s'] is not None for r in filtered)
    assert {r['phase'] for r in rows if r['event']=='response_forecast'} == {'queued','decoding','unknown','finished'}


def test_phase_ablation_rejects_history_or_disabled_forecast():
    for kwargs in [dict(gpu_response_forecast_source='history'), dict(gpu_response_forecasts=False)]:
        with pytest.raises(ValueError, match='GPU phase ablations'):
            ClawTuneSignalsSpec(gpu_response_information='no_queue', **kwargs)
