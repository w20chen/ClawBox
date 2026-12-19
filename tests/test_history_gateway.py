from concurrent.futures import ThreadPoolExecutor
from threading import Event
import asyncio

from test_serving_sim_gateway import simulator, client_factory, complete


def test_history_replaces_gpu_information_without_changing_model_response(client_factory):
    got=Event()
    observations=[]
    def callback(record):
        observations.append(record.copy())
        got.set()
    with simulator() as server, client_factory(server, forecast_source='history') as client:
        async def train():
            for _ in range(16):
                client.history_forecasts.histories[0].complete(True, 10.)
        asyncio.run_coroutine_threadsafe(train(), client.loop).result(2)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending=pool.submit(complete,client,callback)
            assert got.wait(2)
            assert all(x['source']=='conditional_response_duration' for x in observations)
            assert all(0 < x['remaining_s'] <= 10 for x in observations)
            server.finish.set()
            response=pending.result(3)
            assert response[:2]==(200, 'text/event-stream')
            assert b'actual GPU output' in response[2] and b'[DONE]' in response[2]
        assert len(client.history_forecasts.histories[0].recent)==17
        assert not client.history_forecasts.active
