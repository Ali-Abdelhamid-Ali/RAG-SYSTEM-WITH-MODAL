"""Cancellation must not leave a real cross-process request lock behind."""
import asyncio
from contextlib import contextmanager
import threading
from uuid import uuid4

import pytest

from scr.integrations.assistant_mobile import question_request_scope as scope_module


@pytest.mark.anyio
@pytest.mark.parametrize('phase', ['enter', 'exit'])
async def test_direct_repeated_cancel_waits_for_lock_cleanup(tmp_path, monkeypatch, phase):
    real_lock = scope_module.semantic_version_lock
    reached, resume = threading.Event(), threading.Event()
    request_id = uuid4()

    @contextmanager
    def gated(*args, **kwargs):
        with real_lock(*args, **kwargs):
            if phase == 'enter':
                reached.set()
                assert resume.wait(3)
            try:
                yield
            finally:
                if phase == 'exit':
                    reached.set()
                    assert resume.wait(3)

    monkeypatch.setattr(scope_module, 'semantic_version_lock', gated)

    async def run():
        async with scope_module.question_request_scope(
            str(tmp_path), site='site', owner='student', request_id=request_id
        ):
            pass

    task = asyncio.create_task(run())
    assert await asyncio.to_thread(reached.wait, 2)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    resume.set()
    result = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert isinstance(result[0], asyncio.CancelledError)
    monkeypatch.setattr(scope_module, 'semantic_version_lock', real_lock)
    async with scope_module.question_request_scope(
        str(tmp_path), site='site', owner='student', request_id=request_id
    ):
        pass


@pytest.mark.anyio
async def test_cancel_while_busy_worker_finishes_is_not_lost(tmp_path, monkeypatch):
    from scr.stores.library.semantic_scope_lock import SemanticLockBusy

    reached, resume = threading.Event(), threading.Event()
    attempts = []

    @contextmanager
    def busy(*_args, **_kwargs):
        attempts.append(1)
        reached.set()
        assert resume.wait(3)
        raise SemanticLockBusy
        yield

    monkeypatch.setattr(scope_module, 'semantic_version_lock', busy)

    async def run():
        async with scope_module.question_request_scope(
            str(tmp_path), site='site', owner='student', request_id=uuid4()
        ):
            pytest.fail('busy lock must never be acquired')

    task = asyncio.create_task(run())
    assert await asyncio.to_thread(reached.wait, 2)
    task.cancel()
    resume.set()
    result = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    assert isinstance(result[0], asyncio.CancelledError)
    assert len(attempts) == 1
