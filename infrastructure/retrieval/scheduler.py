"""Bounded interactive-first scheduling; batch process yields every <=100ms.

Separate spawned processes keep a suspended batch forward pass from holding
interactive model state or Python locks. SIGSTOP/SIGCONT are Linux-only.
No request or exception text ever travels to stderr.
"""
from __future__ import annotations

import asyncio
import multiprocessing as mp
import os
import signal
import time
from collections import deque
from pathlib import Path

from infrastructure.retrieval.models import Engine


class Busy(Exception):
    pass


def _worker(connection, root, digest, dtype, device):
    # Third-party model libraries may print progress or include inputs in errors.
    # Redirect native and Python output before importing either library.
    with open(os.devnull, 'w') as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    try:
        engine = Engine(Path(root), digest, dtype, device)
        connection.send(('ready', None))
        while True:
            message = connection.recv()
            if message is None:
                return
            operation, inputs, query = message
            try:
                connection.send(('ok', engine.infer(operation, inputs, query)))
            except Exception:  # noqa: BLE001 - model exceptions may contain student text
                connection.send(('error', None))
    except Exception:  # noqa: BLE001 - no library exception or traceback to logs
        try:
            connection.send(('error', None))
        except (OSError, EOFError):
            pass
    finally:
        connection.close()


class ProcessLane:
    def __init__(self, root, digest, dtype, device):
        context = mp.get_context('spawn')
        self.pipe, child = context.Pipe()
        self.process = context.Process(target=_worker, args=(child, str(root), digest, dtype, device), daemon=True)
        self.process.start()
        child.close()
        self.paused = False

    async def receive(self, timeout=60):
        # The watchdog measures runnable time, not time deliberately suspended
        # for interactive priority. A 45s rerank must not consume batch's budget.
        deadline = self.runnable_time() + timeout
        receiving = None
        try:
            while True:
                if receiving is None and self.pipe.poll():
                    # poll may expose only part of a large frame. recv must
                    # stay off the event loop even if its sender is SIGSTOPped.
                    receiving = asyncio.create_task(asyncio.to_thread(self.pipe.recv))
                if receiving is not None and receiving.done():
                    status, result = receiving.result()
                    if status == 'error':
                        raise RuntimeError('inference failed')
                    return result
                if self.runnable_time() >= deadline or (receiving is None and not self.process.is_alive()):
                    self.close()
                    raise RuntimeError('inference worker unavailable')
                await asyncio.sleep(.005)
        finally:
            if receiving is not None and not receiving.done():
                receiving.cancel()

    def runnable_time(self):
        now = time.monotonic()
        paused = now - getattr(self, '_paused_at', now) if self.paused else 0
        return now - getattr(self, '_paused_seconds', 0) - paused

    def pause(self):
        if not self.process.is_alive():
            return
        if not self.paused:
            os.kill(self.process.pid, signal.SIGSTOP)
            self._paused_at = time.monotonic()
            self.paused = True

    def resume(self):
        if not self.process.is_alive():
            return
        if self.paused:
            os.kill(self.process.pid, signal.SIGCONT)
            self._paused_seconds = getattr(self, '_paused_seconds', 0) + time.monotonic() - self._paused_at
            self.paused = False

    async def infer(self, operation, inputs, query):
        await asyncio.to_thread(self.pipe.send, (operation, inputs, query))
        return await self.receive(timeout=float(os.environ.get('RETRIEVAL_INFERENCE_TIMEOUT_SECONDS', '120')))

    def close(self):
        if self.process.is_alive():
            self.process.kill()
        self.process.join(timeout=3)
        self.pipe.close()


class Scheduler:
    def __init__(self, interactive, batch, *, limit=32, quantum=.05, queue_timeout=30):
        if not 0 < quantum <= .1:
            raise ValueError('batch quantum must be <=100ms')
        if not 1 <= limit <= 1024 or not 0 < queue_timeout <= 300:
            raise ValueError('invalid bounded queue configuration')
        self.interactive = list(interactive) if isinstance(interactive, (list, tuple)) else [interactive]
        if not self.interactive:
            raise ValueError('interactive lane required')
        self.batch = batch
        self.limit, self.quantum, self.queue_timeout = limit, quantum, queue_timeout
        self.queues = (deque(), deque())
        self.wake = asyncio.Event()
        self.task = None
        self.closed = False
        self.stats = {'accepted': 0, 'queue_full': 0, 'queue_timeout': 0, 'unavailable': 0}

    @property
    def healthy(self):
        return (not self.closed and (self.task is None or not self.task.done())
                and all(getattr(lane, 'process', None) is None or lane.process.is_alive()
                        for lane in (*self.interactive, self.batch)))

    async def start(self):
        self.task = asyncio.create_task(self._run())

    async def submit(self, priority, operation, inputs, query=''):
        if priority not in {'interactive', 'batch'}:
            raise ValueError('invalid priority')
        if self.closed:
            raise Busy()
        if not self.healthy:
            self.stats['unavailable'] += 1
            raise RuntimeError('inference unavailable')
        # Cancelled callers relinquish pending admission immediately.
        for queue in self.queues:
            live = [job for job in queue if not job[0].cancelled()]
            queue.clear()
            queue.extend(live)
        if sum(map(len, self.queues)) >= self.limit:
            self.stats['queue_full'] += 1
            raise Busy()
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        started = asyncio.Event()
        job = (future, operation, inputs, query, started)
        self.queues[priority == 'batch'].append(job)
        self.stats['accepted'] += 1
        self.wake.set()
        if priority == 'interactive' and self.batch is not self.interactive[0]:
            self.batch.pause()
        try:
            # Bound waiting for a slot separately from active inference. Once
            # started, ProcessLane owns its runnable-time watchdog.
            try:
                await asyncio.wait_for(started.wait(), timeout=self.queue_timeout)
            except TimeoutError:
                if not started.is_set():
                    self.stats['queue_timeout'] += 1
                    raise Busy() from None
            return await future
        finally:
            if not future.done():
                future.cancel()
            self.wake.set()

    async def _serve(self, lane, job):
        future, operation, inputs, query, started = job
        started.set()
        if future.cancelled():
            return
        try:
            value = await lane.infer(operation, inputs, query)
            if not future.done():
                future.set_result(value)
        except Exception:  # noqa: BLE001 - only stable failures leave the scheduler
            self.stats['unavailable'] += 1
            if not future.done():
                future.set_exception(RuntimeError('inference unavailable'))
        finally:
            if not future.done():
                future.set_exception(RuntimeError('inference unavailable'))

    async def _run(self):
        if self.batch is self.interactive[0]:
            await self._run_shared()
            return
        active = {}
        batch_task = None
        waking = None
        try:
            while True:
                self.wake.clear()
                for lane, task in list(active.items()):
                    if task.done():
                        await task
                        del active[lane]
                if batch_task is not None and batch_task.done():
                    await batch_task
                    batch_task = None
                for lane in self.interactive:
                    if lane not in active and self.queues[0]:
                        active[lane] = asyncio.create_task(self._serve(lane, self.queues[0].popleft()))
                if active or self.queues[0]:
                    self.batch.pause()
                elif batch_task is not None or self.queues[1]:
                    self.batch.resume()
                    if batch_task is None:
                        batch_task = asyncio.create_task(self._serve(self.batch, self.queues[1].popleft()))
                else:
                    self.batch.pause()
                waking = asyncio.create_task(self.wake.wait())
                pending = {*active.values(), waking}
                if batch_task is not None:
                    pending.add(batch_task)
                # Interactive arrivals wake this wait immediately. Background
                # residency is additionally sliced at <=100ms for reevaluation.
                await asyncio.wait(pending, timeout=self.quantum if batch_task and not active else None,
                                   return_when=asyncio.FIRST_COMPLETED)
                waking.cancel()
                await asyncio.gather(waking, return_exceptions=True)
                if batch_task is not None:
                    self.batch.pause()
        finally:
            tasks = [*active.values(), *([batch_task] if batch_task else []), *([waking] if waking else [])]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_shared(self):
        """One model resident process, priority at bounded operation boundaries.

        Never SIGSTOP this lane: both classes share it. Batch HTTP requests
        already submit one document per operation, so interactive waits for at
        most the current document, rather than an entire indexing request.
        """
        while True:
            self.wake.clear()
            queue = self.queues[0] or self.queues[1]
            if queue:
                await self._serve(self.batch, queue.popleft())
            else:
                await self.wake.wait()

    async def close(self):
        self.closed = True
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        for queue in self.queues:
            for future, *_, started in queue:
                started.set()
                if not future.done():
                    future.set_exception(RuntimeError('inference unavailable'))
        for lane in dict.fromkeys((*self.interactive, self.batch)):
            lane.close()


def cpu_cores():
    """Respect affinity and Linux cgroup CPU quota, rather than host os.cpu_count."""
    cores = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else (os.cpu_count() or 1)
    try:
        quota, period = Path('/sys/fs/cgroup/cpu.max').read_text().split()
        if quota != 'max':
            cores = min(cores, max(1, int(quota) // int(period)))
    except (OSError, ValueError):
        try:
            quota = int(Path('/sys/fs/cgroup/cpu/cpu.cfs_quota_us').read_text())
            period = int(Path('/sys/fs/cgroup/cpu/cpu.cfs_period_us').read_text())
            if quota > 0:
                cores = min(cores, max(1, quota // period))
        except (OSError, ValueError):
            pass
    return cores


def interactive_concurrency():
    value = int(os.environ.get('RETRIEVAL_INTERACTIVE_CONCURRENCY') or 1)
    if not 1 <= value <= 32:
        raise ValueError('interactive concurrency must be 1..32')
    return value


def single_process():
    value = os.getenv('RETRIEVAL_SINGLE_PROCESS', '1' if os.getenv('RETRIEVAL_DEVICE', 'cpu') == 'cpu' else '0')
    if value not in {'0', '1'}:
        raise ValueError('RETRIEVAL_SINGLE_PROCESS must be 0 or 1')
    return value == '1'
