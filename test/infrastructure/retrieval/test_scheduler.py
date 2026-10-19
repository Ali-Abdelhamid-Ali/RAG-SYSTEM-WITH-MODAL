"""Fake-model priority, bounded admission and suspend-aware watchdog regressions."""
import asyncio
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from infrastructure.retrieval import scheduler as scheduling
from infrastructure.retrieval.benchmark import AdmissionExhausted, AdmissionHTTPError, admitted
from infrastructure.retrieval.scheduler import Busy, ProcessLane, Scheduler


class Lane:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.paused = False
        self.calls = 0
    async def infer(self, *_args):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return [{'index': 0}]
    def pause(self):
        self.paused = True
    def resume(self):
        self.paused = False
    def close(self):
        pass


def test_all_interactive_slots_run_and_preempt_batch_without_starvation():
    async def scenario():
        lanes, batch = [Lane(), Lane(), Lane()], Lane()
        scheduler = Scheduler(lanes, batch, quantum=.01)
        await scheduler.start()
        background = asyncio.create_task(scheduler.submit('batch', 'embedding', ['synthetic']))
        try:
            await asyncio.wait_for(batch.started.wait(), .2)
            queries = [asyncio.create_task(scheduler.submit('interactive', 'embedding', ['synthetic'])) for _ in lanes]
            await asyncio.wait_for(asyncio.gather(*(lane.started.wait() for lane in lanes)), .2)
            assert batch.paused
            assert all(lane.calls == 1 for lane in lanes)
            for lane in lanes:
                lane.release.set()
            await asyncio.gather(*queries)
            await asyncio.sleep(.02)
            assert not batch.paused
            batch.release.set()
            await asyncio.wait_for(background, .2)
        finally:
            await scheduler.close()
    asyncio.run(scenario())


def test_bounded_queue_timeout_and_cancelled_waiter_release_admission():
    async def scenario():
        lane, batch = Lane(), Lane()
        scheduler = Scheduler(lane, batch, limit=1, queue_timeout=.03)
        await scheduler.start()
        running = asyncio.create_task(scheduler.submit('interactive', 'embedding', ['synthetic']))
        try:
            await lane.started.wait()
            queued = asyncio.create_task(scheduler.submit('interactive', 'embedding', ['synthetic']))
            await asyncio.sleep(.001)
            with pytest.raises(Busy):
                await scheduler.submit('interactive', 'embedding', ['full'])
            queued.cancel()
            await asyncio.gather(queued, return_exceptions=True)
            with pytest.raises(Busy):
                await scheduler.submit('interactive', 'embedding', ['queue-timeout'])
            assert scheduler.stats['queue_full'] == scheduler.stats['queue_timeout'] == 1
            lane.release.set()
            await running
        finally:
            await scheduler.close()
    asyncio.run(scenario())


def test_process_watchdog_excludes_suspended_time_and_still_expires_active_time(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(scheduling, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(scheduling.os, 'kill', lambda *_args: None)
    lane = ProcessLane.__new__(ProcessLane)
    lane.process = SimpleNamespace(is_alive=lambda: True, pid=1)
    lane.paused = False
    clock[0] = 1
    lane.pause()
    clock[0] = 181
    assert lane.runnable_time() == 1
    lane.resume()
    assert lane.runnable_time() == 1
    clock[0] = 182
    assert lane.runnable_time() == 2


def test_paused_worker_does_not_expire_during_real_receive():
    async def scenario():
        lane = ProcessLane.__new__(ProcessLane)
        lane.paused = True
        lane._paused_at = time.monotonic()
        lane.process = SimpleNamespace(is_alive=lambda: True)
        lane.pipe = SimpleNamespace(poll=lambda: False)
        closed = []
        lane.close = lambda: closed.append(True)
        task = asyncio.create_task(lane.receive(timeout=.015))
        await asyncio.sleep(.04)
        assert not task.done() and not closed
        lane._paused_seconds = time.monotonic() - lane._paused_at
        lane.paused = False
        with pytest.raises(RuntimeError, match='unavailable'):
            await asyncio.wait_for(task, .1)
        assert closed == [True]
    asyncio.run(scenario())


def test_cpu_concurrency_defaults_to_one_and_is_configurable(monkeypatch):
    monkeypatch.setattr(scheduling, 'cpu_cores', lambda: 6)
    monkeypatch.delenv('RETRIEVAL_INTERACTIVE_CONCURRENCY', raising=False)
    assert scheduling.interactive_concurrency() == 1
    monkeypatch.setenv('RETRIEVAL_INTERACTIVE_CONCURRENCY', '1')
    assert scheduling.interactive_concurrency() == 1
    monkeypatch.setenv('RETRIEVAL_INTERACTIVE_CONCURRENCY', '0')
    with pytest.raises(ValueError):
        scheduling.interactive_concurrency()


def test_benchmark_backs_off_on_429_and_503_and_reports_exhaustion():
    async def scenario():
        outcomes, waits, stats = [429, 503, 200], [], Counter()
        async def submit(*_args):
            status = outcomes.pop(0)
            if status != 200:
                raise AdmissionHTTPError(status, '2')
            return ['ok']
        async def sleep(delay):
            waits.append(delay)
        assert await admitted(submit, 'interactive', 'embedding', ['synthetic'], '', stats=stats, sleep=sleep) == ['ok']
        assert waits == [2, 2]
        assert stats == {'interactive_attempts': 3, 'interactive_completed': 1, 'interactive_429': 1,
                         'interactive_503': 1, 'interactive_retries': 2}
        outcomes[:] = [503, 503]
        with pytest.raises(AdmissionExhausted):
            await admitted(submit, 'batch', 'embedding', ['synthetic'], '', stats=stats, sleep=sleep, max_retries=1)
        assert stats['batch_exhausted'] == 1
    asyncio.run(scenario())


def test_benchmark_emits_latency_and_admission_counts_after_transient_refusals(monkeypatch, tmp_path):
    import importlib
    import sys

    bench = importlib.import_module('infrastructure.retrieval.benchmark')
    class Tokenizer:
        @classmethod
        def from_pretrained(cls, *_args, **_kwargs):
            return cls()
        def encode(self, *_args, **_kwargs):
            return [1] * 512
        def decode(self, *_args, **_kwargs):
            return 'synthetic'
    class ModelLane:
        def __init__(self, *_args):
            pass
        async def receive(self, **_kwargs):
            pass
        async def infer(self, *_args):
            return [{'index': 0}]
        def pause(self):
            pass
        def resume(self):
            pass
        def close(self):
            pass
    class AdmissionScheduler(Scheduler):
        attempts = 0
        async def submit(self, *args):
            self.attempts += 1
            if self.attempts == 1:
                raise Busy()
            if self.attempts == 2:
                raise RuntimeError('inference unavailable')
            return await super().submit(*args)
    async def no_wait(_delay):
        pass
    async def retry(*args, **kwargs):
        return await admitted(*args, **kwargs, sleep=no_wait)
    monkeypatch.setitem(sys.modules, 'transformers', SimpleNamespace(AutoTokenizer=Tokenizer))
    monkeypatch.setattr(bench, 'ProcessLane', ModelLane)
    monkeypatch.setattr(bench, 'Scheduler', AdmissionScheduler)
    monkeypatch.setattr(bench, 'admitted', retry)
    args = SimpleNamespace(models=tmp_path, manifest_sha256='a' * 64, dtype='int8', iterations=20,
                           with_batch=True, concurrency=3, max_retries=3)
    result = asyncio.run(bench.benchmark(args))
    assert result['complete'] and result['passed']
    assert result['completed_samples'] == {'query_ms': 20, 'rerank_ms': 20}
    assert result['admission']['interactive_429'] == result['admission']['interactive_503'] == 1
    assert result['admission']['interactive_retries'] == 2
    assert all(value >= 0 for value in result['p95'].values())
    assert result['latency_includes_admission_backoff'] is True
    assert result['rerank_pairs'] == 10
    assert result['rerank_max_length'] == 256
    assert result['worker_mode'] == 'shared'
    assert result['interactive_concurrency'] == 1
