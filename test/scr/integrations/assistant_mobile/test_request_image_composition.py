"""Production image composition and acceptance-lock lifetime."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.integrations.assistant_mobile import composition
from scr.integrations.assistant_mobile.question_image_reservation import GuardedQuestionImageStager
from scr.integrations.assistant_mobile.service import MobileRefusal
from test.scr.integrations.assistant_mobile.test_service import USER, Selections, _body
from ._request_integrity_fixture import EPOCH, build, image_paths, insert_job, png


def composed(service, factory, monkeypatch):
    store = service.image_stager._stager._store
    integration = SimpleNamespace(mode='rest', mobile_image_store=lambda _url: store,
                                  rest_client=lambda: object())
    monkeypatch.setattr(composition, 'job_identity_epoch', lambda _client, _owner: EPOCH)
    writer = composition._image_stager(integration, SimpleNamespace(redis_url='redis://fixture', site=service.site),
                                       service.settings, factory)
    assert isinstance(writer, GuardedQuestionImageStager)
    service.image_stager = writer
    service.request_scope_factory = writer.request_scope


@pytest.mark.anyio
@pytest.mark.parametrize('images', [(), (png('red'),)], ids=['json', 'image'])
async def test_release_request_scope_before_wait(tmp_path, monkeypatch, images):
    service, store, factory, engine = build(tmp_path)
    composed(service, factory, monkeypatch)
    waiting, release = asyncio.Event(), asyncio.Event()
    async def accepted(record, *_args, **_kwargs):
        insert_job(factory, record)
    async def wait(record):
        waiting.set()
        await release.wait()
        return await service.view(record)
    service._accept, service._wait = accepted, wait
    body = _body(uuid4())
    first = asyncio.create_task(service.ask(USER, body, selections=Selections(), images=images, identity_epoch=EPOCH))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        changed = (png('blue'),) if images else (png('red'),)
        async with asyncio.timeout(2):
            with pytest.raises(MobileRefusal) as error:
                await service.ask(USER, body, selections=Selections(), images=changed, identity_epoch=EPOCH)
        assert error.value.status_code == 417
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        engine.dispose()


@pytest.mark.anyio
async def test_source_refusal_removes_only_proven_unaccepted_turn_and_image(tmp_path, monkeypatch):
    service, store, factory, engine = build(tmp_path)
    composed(service, factory, monkeypatch)
    request_id = uuid4()
    def refused(**_kwargs):
        raise MobileRefusal(417, 'synthetic refusal')
    service.source_factory = refused
    try:
        with pytest.raises(MobileRefusal):
            await service.ask(USER, _body(request_id), selections=Selections(), images=(png('red'),), identity_epoch=EPOCH)
        assert store.find(owner_user_id=USER, request_id=request_id) is None
        assert image_paths(tmp_path) == []
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_no_sources_cleans_unaccepted_text_turn(tmp_path, monkeypatch):
    service, store, factory, engine = build(tmp_path)
    composed(service, factory, monkeypatch)
    request_id = uuid4()
    class NoSources(Selections):
        async def resolve(self, **_kwargs):
            return None
    try:
        result = await service.ask(USER, _body(request_id, material='course'), selections=NoSources(), identity_epoch=EPOCH)
        assert result['message']['data']['status'] == 'no_sources'
        assert store.find(owner_user_id=USER, request_id=request_id) is None
        assert image_paths(tmp_path) == []
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_no_sources_on_replay_removes_only_unaccepted_images(tmp_path, monkeypatch):
    service, store, factory, engine = build(tmp_path)
    composed(service, factory, monkeypatch)
    request_id = uuid4()
    body = _body(request_id, material='course')
    async def interrupted(*_args, **_kwargs):
        raise RuntimeError('synthetic interruption')
    service._accept = interrupted
    class NoImagesSelection(Selections):
        def for_images(self, *, images):
            return None
    try:
        with pytest.raises(RuntimeError):
            await service.ask(USER, body, selections=Selections(), images=(png('red'),), identity_epoch=EPOCH)
        assert len(image_paths(tmp_path)) == 1
        result = await service.ask(USER, body, selections=NoImagesSelection(), images=(png('red'),), identity_epoch=EPOCH)
        assert result['message']['data']['status'] == 'no_sources'
        assert store.find(owner_user_id=USER, request_id=request_id) is None
        assert image_paths(tmp_path) == []
    finally:
        engine.dispose()


def test_production_builder_wires_scope_only_with_guarded_file_store(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
    from scr.integrations.assistant_mobile.question_images import FileMobileImageStore
    from scr.shared.bidi import BidiSettings
    from test.scr.integrations.assistant_mobile.test_composition import _FRAPPE_SOURCE, _REST_CLIENT

    image_store = FileMobileImageStore(tmp_path, min_free_bytes=0, sweep_seconds=60)
    integration = SimpleNamespace(mode='rest', identity_source=_FRAPPE_SOURCE, bidi_settings=BidiSettings(),
        rest_client=lambda: _REST_CLIENT, mobile_image_store=lambda _url: image_store)
    monkeypatch.setattr(composition, 'raven_integration_for', lambda _app: integration)
    app = FastAPI()
    app.state.raven_chat_settings = SimpleNamespace(site='college.test', redis_url='redis://fixture')
    app.state.raven_chat_session_factory = lambda: None
    app.state.raven_job_service = object()
    app.state.rag_library_runtime = object()
    settings = AssistantMobileSettings(enabled=True)
    service = composition.build_assistant_mobile_service(app, settings=settings)
    assert isinstance(service.image_stager, GuardedQuestionImageStager)
    assert service.request_scope_factory.__self__ is service.image_stager
    app.state.raven_chat_settings.redis_url = ''
    without_images = composition.build_assistant_mobile_service(app, settings=settings)
    assert without_images.image_stager is None and without_images.request_scope_factory is None


@pytest.mark.anyio
async def test_unreadable_root_is_not_reported_as_busy(tmp_path, monkeypatch):
    from scr.integrations.assistant_mobile.question_request_scope import question_request_scope
    from scr.stores.library import semantic_scope_lock
    def denied(*_args, **_kwargs):
        raise PermissionError(13, 'synthetic denied')
    monkeypatch.setattr(semantic_scope_lock.os, 'open', denied)
    with pytest.raises(PermissionError):
        async with question_request_scope(str(tmp_path), site='site', owner=USER, request_id=uuid4()):
            pass
