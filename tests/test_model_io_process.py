from concurrent.futures import ThreadPoolExecutor
from threading import Event
import json
import pytest
from test_serving_sim_gateway import client_factory, simulator, complete


def test_model_process_keeps_live_policy_signals_and_prompt_and_cleans_up(client_factory):
    received=Event()
    def callback(record):
        assert record['event']=='think_end'
        record['_clawbox_log_signal']=False
        received.set()
    with simulator() as server, client_factory(server,model_process=True) as client:
        process=client.model_io.process
        with ThreadPoolExecutor(1) as pool:
            future=pool.submit(complete,client,callback)
            assert received.wait(3)
            assert not future.done()
            assert server.posts[0]['messages']==[{'role':'user','content':'real prompt'}]
            server.finish.set()
            status,kind,body=future.result(3)
            assert status==200 and kind=='text/event-stream'
            assert b'actual GPU output' in body and body.endswith(b'data: [DONE]\n\n')
        assert process.is_alive()
        output=client.output
    assert not process.is_alive()
    assert not (output/'observations.jsonl').read_text().strip()
    rows=[json.loads(line) for line in (output/'model-io/requests.jsonl').read_text().splitlines()]
    assert [r['event'] for r in rows]==['request_submitted','request_completed']


@pytest.mark.parametrize('mode,expected', [('error','error event'),('truncated','terminal response'),
    ('incomplete_event','incomplete event'),('wrong_binding','replay binding mismatch'),
    ('before_headers','disconnected')])
def test_model_process_propagates_errors_once_with_original_diagnostics(client_factory,mode,expected):
    with simulator(mode) as server, client_factory(server,model_process=True) as client:
        with pytest.raises(RuntimeError,match=expected) as caught: complete(client)
        assert len(server.posts)==1
        detail=caught.value.serving_sim_diagnostic
        assert detail['error']['chain']
        assert 'real prompt' not in json.dumps(detail)


@pytest.mark.parametrize('stop',['timeout','cancel','process_death'])
def test_model_process_cancellation_and_death_close_pending_stream(client_factory,stop):
    with simulator() as server, client_factory(server,model_process=True) as client:
        process=client.model_io.process
        with ThreadPoolExecutor(1) as pool:
            future=pool.submit(complete,client,None,.3 if stop=='timeout' else 5)
            assert server.started.wait(3)
            if stop=='cancel':client.cancel('request')
            if stop=='process_death':process.terminate();process.join(3)
            with pytest.raises((RuntimeError,TimeoutError)):
                future.result(4)
            assert server.disconnected.wait(3)
        assert len(server.posts)==1
    assert not process.is_alive()
