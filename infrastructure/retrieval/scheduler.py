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
        deadline = time.monotonic() + timeout
        while not self.pipe.poll():
            if not self.process.is_alive() or time.monotonic() >= deadline:
                self.close()
                raise RuntimeError('inference worker unavailable')
            await asyncio.sleep(.005)
        # poll() can report a partial large frame; recv must never block
        # the event loop while a batch sender is SIGSTOPped.
        status, result = await asyncio.to_thread(self.pipe.recv)
        if status == 'error':
            raise RuntimeError('inference failed')
        return result

    def pause(self):
        if not self.process.is_alive():
            return
        if not self.paused:
            os.kill(self.process.pid, signal.SIGSTOP)
            self.paused = True

    def resume(self):
        if not self.process.is_alive():
            return
        if self.paused:
            os.kill(self.process.pid, signal.SIGCONT)
            self.paused = False

    async def infer(self, operation, inputs, query):
        self.pipe.send((operation, inputs, query))
        return await self.receive(timeout=120)

    def close(self):
        if self.process.is_alive():
            self.process.kill()
        self.process.join(timeout=3)
        self.pipe.close()


class Scheduler:
    def __init__(self, interactive, batch, *, limit=32, quantum=.05):
        if not 0 < quantum <= .1:
            raise ValueError('batch quantum must be <=100ms')
        self.interactive = interactive
        self.batch = batch
        self.limit = limit
        self.quantum = quantum
        self.queues = (deque(), deque())
        self.wake = asyncio.Event()
        self.task = None
        self.closed = False

    @property
    def healthy(self):
        return all(getattr(lane, 'process', None) is None or lane.process.is_alive() for lane in (self.interactive, self.batch))

    async def start(self):
        self.task = asyncio.create_task(self._run())

    async def submit(self, priority, operation, inputs, query=''):
        if self.closed or sum(map(len, self.queues)) >= self.limit:
            raise Busy()
        future = asyncio.get_running_loop().create_future()
        self.queues[priority == 'batch'].append((future, operation, inputs, query))
        self.wake.set()
        # Interactive arrivals suspend batch immediately, in addition to the
        # 50ms timer. SIGSTOP stops native BLAS threads too, unlike Future.cancel.
        if priority == 'interactive':
            self.batch.pause()
        return await future

    async def _serve(self, lane, job):
        future, operation, inputs, query = job
        if future.cancelled():
            return
        try:
            value = await lane.infer(operation, inputs, query)
            if not future.done():
                future.set_result(value)
        except Exception:  # noqa: BLE001 - only stable failures leave the scheduler
            if not future.done():
                future.set_exception(RuntimeError('inference unavailable'))

    async def _run(self):
        active = None
        try:
            while True:
                if self.queues[0]:
                    self.batch.pause()
                    await self._serve(self.interactive, self.queues[0].popleft())
                elif active is not None and active.done():
                    await active
                    active = None
                elif self.queues[1] or active is not None:
                    self.batch.resume()
                    if active is None:
                        active = asyncio.create_task(self._serve(self.batch, self.queues[1].popleft()))
                    # Each CPU residency interval is <=50ms before a priority check.
                    await asyncio.wait({active}, timeout=self.quantum)
                    self.batch.pause()
                else:
                    self.batch.pause()
                    self.wake.clear()
                    await self.wake.wait()
        finally:
            if active:
                active.cancel()
                await asyncio.gather(active, return_exceptions=True)

    async def close(self):
        self.closed = True
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        for queue in self.queues:
            for future, *_ in queue:
                if not future.done():
                    future.set_exception(RuntimeError('inference unavailable'))
        self.interactive.close()
        self.batch.close()
