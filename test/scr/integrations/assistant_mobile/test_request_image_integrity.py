"""Request content binding and cleanup against real temporary stores."""
import asyncio
import threading
from uuid import uuid4

import pytest
from sqlalchemy import update

from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.integrations.assistant_mobile.service import MobileRefusal, MobileUnavailable, _turn_digest
from test.scr.integrations.assistant_mobile.test_service import USER, Selections, _body
from ._request_integrity_fixture import EPOCH, build, image_paths, insert_job, png


@pytest.fixture
def runtime(tmp_path):
    service, store, factory, engine = build(tmp_path)
    yield service, store, factory
    engine.dispose()


async def ask(service, body, images=()):
    return await service.ask(USER, body, selections=Selections(), images=images, identity_epoch=EPOCH)


@pytest.mark.anyio
async def test_before_insert_competitor_cannot_touch_winner_file(runtime, tmp_path):
    service, store, _ = runtime
    entered, release = threading.Event(), threading.Event()
    original_insert = store.insert

    def blocked_insert(record):
        entered.set()
        assert release.wait(3)
        return original_insert(record)

    store.insert = blocked_insert
    async def interrupted(*_args, **_kwargs):
        raise RuntimeError('synthetic interruption')
    service._accept = interrupted
    body = _body(uuid4())
    first = asyncio.create_task(ask(service, body, (png('red'),)))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        [path] = image_paths(tmp_path)
        before = path.read_bytes()
        rivals = [asyncio.create_task(ask(service, competing, (image,))) for competing, image in (
            (body, png('red')), (body, png('blue')),
            (_body(service._parse(body).request_id, course='another-course'), png('blue')),
        )]
        await asyncio.sleep(0.1)
        assert all(not task.done() for task in rivals)
        assert path.read_bytes() == before
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
    results = await asyncio.gather(*rivals, return_exceptions=True)
    assert isinstance(results[0], RuntimeError)  # Same bytes resumed the interrupted acceptance.
    assert all(isinstance(result, MobileRefusal) and result.status_code == 417 for result in results[1:])
    assert path.read_bytes() == before



@pytest.mark.anyio
async def test_changed_added_removed_and_reordered_images_conflict_before_write(runtime, tmp_path):
    service, store, _ = runtime
    async def interrupted(*_args, **_kwargs):
        raise RuntimeError('synthetic interruption')
    service._accept = interrupted
    body = _body(uuid4())
    red, blue, green = png('red'), png('blue'), png('green')
    with pytest.raises(RuntimeError):
        await ask(service, body, (red, blue))
    before = [path.read_bytes() for path in image_paths(tmp_path)]
    for images in ((blue, red), (red,), (red, blue, green), (red, green)):
        with pytest.raises(MobileRefusal) as error:
            await ask(service, body, images)
        assert error.value.status_code == 417
        assert [path.read_bytes() for path in image_paths(tmp_path)] == before
    with pytest.raises(RuntimeError):
        await ask(service, body, (red, blue))
    assert [path.read_bytes() for path in image_paths(tmp_path)] == before


@pytest.mark.anyio
async def test_commit_then_accept_error_keeps_turn_and_image(runtime, tmp_path):
    service, store, factory = runtime
    class Acceptor:
        async def accept(self, source, *, library_selection):
            record = store.find(owner_user_id=USER, request_id=request_id)
            insert_job(factory, record)
            raise MobileUnavailable('synthetic unknown outcome')
    request_id = uuid4()
    service.acceptor = Acceptor()
    with pytest.raises(MobileUnavailable):
        await ask(service, _body(request_id), (png('red'),))
    assert store.find(owner_user_id=USER, request_id=request_id) is not None
    assert len(image_paths(tmp_path)) == 1


@pytest.mark.anyio
async def test_legacy_without_job_waits_without_staging(runtime, tmp_path):
    service, store, factory = runtime
    async def interrupted(*_args, **_kwargs):
        raise RuntimeError('synthetic interruption')
    service._accept = interrupted
    request_id = uuid4()
    body = _body(request_id)
    with pytest.raises(RuntimeError):
        await ask(service, body, (png('red'),))
    request = service._parse(body)
    with factory.begin() as session:
        session.execute(update(MobileAssistantTurn).where(MobileAssistantTurn.request_id == str(request_id))
                        .values(question_digest=_turn_digest(request)))
    before = [path.read_bytes() for path in image_paths(tmp_path)]
    for images in ((png('blue'),), ()):
        result = await ask(service, body, images)
        assert result['message']['data']['status'] == 'request_in_progress'
        assert [path.read_bytes() for path in image_paths(tmp_path)] == before


@pytest.mark.anyio
async def test_turn_exists_replay_keeps_original_image_arguments(runtime, tmp_path):
    from scr.integrations.assistant_mobile.store import TurnExists
    service, store, _ = runtime
    original_insert = store.insert
    def competing_insert(record):
        original_insert(record)
        raise TurnExists('synthetic concurrent insertion')
    store.insert = competing_insert
    captured = []
    async def accept(_record, _question, selection, *, images, identity_epoch):
        captured.extend(images)
    service._accept = accept
    result = await ask(service, _body(uuid4()), (png('red'),))
    assert result['message']['data']['status'] == 'request_in_progress'
    assert len(captured) == 1 and len(image_paths(tmp_path)) == 1
