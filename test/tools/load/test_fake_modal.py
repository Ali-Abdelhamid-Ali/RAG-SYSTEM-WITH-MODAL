import asyncio
import json

import httpx
import pytest

from tools.load.fakes import fake_modal as gpu


def test_bounded_fifo_cancellation_and_rejection():
    async def run():
        capacity = gpu.Capacity(gpu.CapacitySettings(mode='modelled',max_running=1,queue_limit=1))
        release = asyncio.Event()
        order = []
        async def task(name):
            async with capacity.slot():
                order.append(name)
                await release.wait()
        first = asyncio.create_task(task('first'))
        await asyncio.sleep(0)
        second = asyncio.create_task(task('second'))
        await asyncio.sleep(0)
        assert capacity.stats()['running'] == 1 and capacity.stats()['queue_depth'] == 1
        with pytest.raises(gpu.Full):
            async with capacity.slot():
                pass
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert capacity.stats()['queue_depth'] == 0
        third = asyncio.create_task(task('third'))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first,third)
        assert order == ['first','third']
        assert capacity.running == 0 and capacity.completed == 2 and capacity.rejected == 1
    asyncio.run(run())


def test_cold_capacity_and_real_response_shapes(monkeypatch):
    async def run():
        capacity = gpu.Capacity(gpu.CapacitySettings(mode='modelled',max_running=1,queue_limit=0,cold_seconds=30))
        monkeypatch.setattr(gpu,'CAPACITY',capacity)
        monkeypatch.setattr(gpu,'LATENCY','modelled')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gpu.app),base_url='http://fake.invalid') as c:
            assert (await c.get('/readyz')).status_code == 503
            assert (await c.get('/health')).status_code == 200
            assert (await c.get('/stats')).json()['cold']
            capacity.cold_until = 0
            capacity.running = 1
            r = await c.post('/v1/chat/completions',json={'messages':[]})
            assert r.status_code == 503 and r.headers['retry-after'] == '1'
            capacity.running = 0
            monkeypatch.setattr(gpu,'LATENCY','zero')
            capacity.settings = gpu.CapacitySettings(mode='zero')
            r = (await c.post('/v1/hybrid/embeddings',json={'input':['cornea']})).json()
            assert len(r['data'][0]['embedding']) == 1024 and r['data'][0]['sparse_embedding']['indices']
            r = (await c.post('/v1/chat/completions',json={'messages':[{'role':'user','content':'cornea'}]})).json()
            assert r['choices'][0]['message']['content'] and r['usage']['total_tokens'] > 0
    asyncio.run(run())


def test_modelled_budget_and_configuration(monkeypatch):
    sleeps = []
    now = [100.0]
    async def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
    monkeypatch.setattr(gpu.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(gpu.asyncio,'sleep',sleep)
    capacity = gpu.Capacity(gpu.CapacitySettings(mode='modelled',prefill_tps=10000,decode_tps=100,sequence_decode_tps=100))
    capacity.running = 2
    asyncio.run(capacity.infer(1000,10))
    assert sum(sleeps) == pytest.approx(0.3)
    with pytest.raises(ValueError):
        gpu.CapacitySettings(mode='unknown')
    with pytest.raises(ValueError):
        gpu.CapacitySettings(max_running=0)
