"""Cancellation cannot release the request lock while staging is still running."""
import asyncio
import threading
from uuid import uuid4

import pytest

from scr.integrations.assistant_mobile.service import MobileUnavailable
from test.scr.integrations.assistant_mobile.test_service import USER, Selections, _body
from ._request_integrity_fixture import EPOCH, build, image_paths, png


@pytest.mark.anyio
async def test_cancel_during_real_stage_keeps_scope_until_worker_finishes(tmp_path):
    service, _, _, engine = build(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = service.image_stager.stage

    def stage(**kwargs):
        result = original(**kwargs)
        entered.set()
        assert release.wait(3)
        return result

    service.image_stager.stage = stage
    async def interrupted(*_args, **_kwargs):
        raise RuntimeError('synthetic acceptance interruption')
    service._accept = interrupted
    body = _body(uuid4())
    async def ask(image):
        return await service.ask(USER, body, selections=Selections(), images=(image,), identity_epoch=EPOCH)

    first = asyncio.create_task(ask(png('red')))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        [path] = image_paths(tmp_path)
        before = path.read_bytes()
        first.cancel()
        await asyncio.sleep(0.05)
        first.cancel()
        rival = asyncio.create_task(ask(png('blue')))
        await asyncio.sleep(0.1)
        assert not rival.done()
        assert path.read_bytes() == before
    finally:
        release.set()
        result = await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 3)
        await asyncio.gather(rival, return_exceptions=True)
        engine.dispose()
    assert isinstance(result[0], asyncio.CancelledError)


@pytest.mark.anyio
async def test_anyio_cancellation_drains_owned_operation():
    import anyio
    from scr.shared.owned_async_task import run_owned

    started, release, finished = anyio.Event(), anyio.Event(), anyio.Event()

    async def operation():
        started.set()
        await release.wait()
        finished.set()

    async def caller():
        with anyio.CancelScope() as scope:
            async def cancel():
                await started.wait()
                with anyio.CancelScope(shield=True):
                    scope.cancel()
                    await anyio.sleep(0)
                    assert not finished.is_set()
                    release.set()
            async with anyio.create_task_group() as group:
                group.start_soon(cancel)
                await run_owned(operation())

    with anyio.fail_after(2):
        await caller()
    assert finished.is_set()


@pytest.mark.anyio
@pytest.mark.parametrize('phase', ['insert', 'cleanup'])
async def test_cancel_during_database_or_cleanup_keeps_real_lock(tmp_path, phase):
    from scr.integrations.assistant_mobile.service import MobileRefusal

    service, store, _, engine = build(tmp_path)
    entered, release = threading.Event(), threading.Event()
    target = store if phase == 'insert' else service.image_stager
    name = 'insert' if phase == 'insert' else 'forget'
    original = getattr(target, name)

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    setattr(target, name, blocked)
    if phase == 'cleanup':
        def reject(**_kwargs):
            raise MobileRefusal(417, 'synthetic refusal')
        service.source_factory = reject
    else:
        async def interrupted(*_args, **_kwargs):
            raise RuntimeError('synthetic interruption')
        service._accept = interrupted
    body = _body(uuid4())

    async def ask(image):
        return await service.ask(USER, body, selections=Selections(), images=(image,), identity_epoch=EPOCH)

    first = asyncio.create_task(ask(png('red')))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        rival = asyncio.create_task(ask(png('blue')))
        await asyncio.sleep(0.1)
        assert not rival.done()
    finally:
        release.set()
        result = await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 3)
        await asyncio.gather(rival, return_exceptions=True)
        engine.dispose()
    assert isinstance(result[0], asyncio.CancelledError)
