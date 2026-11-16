"""Legacy recovery and cross-process request-lock behavior."""
import asyncio
import multiprocessing
from uuid import uuid4

import pytest
from sqlalchemy import update

from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.integrations.assistant_mobile.question_request_scope import question_request_scope
from scr.integrations.assistant_mobile.service import MobileUnavailable, _turn_digest
from test.scr.integrations.assistant_mobile.test_service import USER, Selections, _body
from ._request_integrity_fixture import EPOCH, build, image_paths, insert_job, png


def _hold_scope(root, request_id, entered, release):
    from types import SimpleNamespace
    async def hold():
        async with question_request_scope(root, site='site', owner=USER, request_id=request_id):
            entered.set()
            await asyncio.to_thread(release.wait, 5)
    asyncio.run(hold())


@pytest.mark.anyio
async def test_scope_is_nonblocking_across_processes_and_released(tmp_path):
    from types import SimpleNamespace
    context = multiprocessing.get_context('spawn')
    entered, release = context.Event(), context.Event()
    request_id = uuid4()
    process = context.Process(target=_hold_scope, args=(str(tmp_path), request_id, entered, release))
    process.start()
    try:
        assert await asyncio.to_thread(entered.wait, 4)
        async def compete():
            async with question_request_scope(str(tmp_path), site='site', owner=USER, request_id=uuid4()):
                return True
        task = asyncio.create_task(compete())
        await asyncio.sleep(0.1)
        assert not task.done()
        release.set()
        assert await asyncio.wait_for(task, 4)
    finally:
        release.set()
        await asyncio.to_thread(process.join, 5)
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 2)
    assert process.exitcode == 0
    async with question_request_scope(str(tmp_path), site='site', owner=USER, request_id=request_id):
        pass


@pytest.mark.anyio
async def test_cancelled_scope_releases_lock(tmp_path):
    from types import SimpleNamespace
    stager = SimpleNamespace(_root=str(tmp_path))
    entered = asyncio.Event()
    request_id = uuid4()
    async def hold():
        async with question_request_scope(stager._root, site='site', owner=USER, request_id=request_id):
            entered.set()
            await asyncio.Event().wait()
    task = asyncio.create_task(hold())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    async with question_request_scope(stager._root, site='site', owner=USER, request_id=request_id):
        pass


@pytest.mark.anyio
async def test_legacy_job_replay_reads_without_touching_images(tmp_path):
    service, store, factory, engine = build(tmp_path)
    request_id, body = uuid4(), None
    body = _body(request_id)
    async def committed(record, *_args, **_kwargs):
        insert_job(factory, record)
    service._accept = committed
    try:
        await service.ask(USER, body, selections=Selections(), images=(png('red'),), identity_epoch=EPOCH)
        request = service._parse(body)
        with factory.begin() as session:
            session.execute(update(MobileAssistantTurn).where(MobileAssistantTurn.request_id == str(request_id))
                            .values(question_digest=_turn_digest(request)))
        before = [path.read_bytes() for path in image_paths(tmp_path)]
        result = await service.ask(USER, body, selections=Selections(), images=(png('blue'),), identity_epoch=EPOCH)
        assert result['message']['data']['status'] == 'request_in_progress'
        assert [path.read_bytes() for path in image_paths(tmp_path)] == before
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_db_cleanup_uncertain_preserves_image_and_turn(tmp_path):
    service, store, factory, engine = build(tmp_path)
    request_id = uuid4()
    class Acceptor:
        async def accept(self, *_args, **_kwargs):
            raise MobileUnavailable('unknown acceptance')
    service.acceptor = Acceptor()
    def unavailable(_record):
        raise RuntimeError('database unavailable')
    store.delete_unaccepted = unavailable
    try:
        with pytest.raises(RuntimeError, match='database unavailable'):
            await service.ask(USER, _body(request_id), selections=Selections(), images=(png('red'),), identity_epoch=EPOCH)
        assert store.find(owner_user_id=USER, request_id=request_id) is not None
        assert len(image_paths(tmp_path)) == 1
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_new_text_only_request_cannot_gain_images_on_retry(tmp_path):
    from scr.integrations.assistant_mobile.service import MobileRefusal
    service, store, factory, engine = build(tmp_path)
    async def interrupted(*_args, **_kwargs):
        raise RuntimeError('synthetic interruption')
    service._accept = interrupted
    body = _body(uuid4())
    try:
        with pytest.raises(RuntimeError):
            await service.ask(USER, body, selections=Selections(), identity_epoch=EPOCH)
        with pytest.raises(MobileRefusal) as error:
            await service.ask(USER, body, selections=Selections(), images=(png('red'),), identity_epoch=EPOCH)
        assert error.value.status_code == 417
        assert image_paths(tmp_path) == []
    finally:
        engine.dispose()
