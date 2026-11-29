import asyncio
import time

from clawbox.experiments.serving_sim_client import sse_events


def test_buffered_events_yield_to_model_io_without_dropping_or_reordering():
    class Buffered:
        async def aiter_lines(self):
            for i in range(100):
                yield f'id: epoch:{i}'
                yield 'event: response_forecast'
                yield f'data: {i}'
                yield ''

    async def run():
        received, observed = [], []
        async def ready_model_io():
            await asyncio.sleep(0)
            observed.append(len(received))
        other = asyncio.create_task(ready_model_io())
        async for kind, identity, payload in sse_events(Buffered()):
            assert kind == 'response_forecast'
            assert identity == f'epoch:{payload}'
            received.append(int(payload))
            # Real policy callbacks perform synchronous work/lock waits.
            time.sleep(.001)
        await other
        assert received == list(range(100))
        assert 0 < observed[0] < 100
    asyncio.run(run())
