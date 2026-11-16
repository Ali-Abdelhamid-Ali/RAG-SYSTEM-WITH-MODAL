"""Account-level coordination bounds files and queues concurrent admissions."""
import asyncio
import threading
from uuid import uuid4

import pytest

from scr.integrations.assistant_mobile.question_request_scope import question_request_scope
from scr.integrations.assistant_mobile.service import MobileRefusal
from test.scr.integrations.assistant_mobile.test_service import USER, Selections, _body
from ._request_integrity_fixture import EPOCH, build, insert_job


@pytest.mark.anyio
async def test_denied_and_empty_requests_share_one_account_lock_file(tmp_path):
    service, store, _, engine = build(tmp_path)
    try:
        store.count_since = lambda **_: service.settings.rate_limit_per_window
        for _ in range(20):
            with pytest.raises(MobileRefusal) as refusal:
                await service.ask(USER, _body(uuid4()), selections=Selections(), identity_epoch=EPOCH)
            assert refusal.value.status_code == 429
        store.count_since = lambda **_: 0
        for _ in range(20):
            result = await service.ask(USER, _body(uuid4(), material='course'), selections=Selections(result=None), identity_epoch=EPOCH)
            assert result['message']['data']['status'] == 'no_sources'
        assert len(list((tmp_path / '.locks').glob('*.lock'))) == 1
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_two_distinct_requests_eventually_accept_without_busy_response(tmp_path):
    service, store, factory, engine = build(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = store.insert
    count = 0

    def blocked(record):
        nonlocal count
        count += 1
        if count == 1:
            entered.set()
            assert release.wait(3)
        return original(record)

    async def accept(record, *_args, **_kwargs):
        await asyncio.to_thread(insert_job, factory, record)

    store.insert = blocked
    service._accept = accept
    async def ask():
        return await service.ask(USER, _body(uuid4()), selections=Selections(), identity_epoch=EPOCH)

    first, second = asyncio.create_task(ask()), None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        second = asyncio.create_task(ask())
        await asyncio.sleep(0.1)
        assert not second.done()
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), 3)
        assert len(results) == 2 and count == 2
        assert len(list((tmp_path / '.locks').glob('*.lock'))) == 1
    finally:
        release.set()
        await asyncio.gather(*(task for task in (first, second) if task), return_exceptions=True)
        engine.dispose()


@pytest.mark.anyio
async def test_other_site_and_owner_are_not_serialized(tmp_path):
    async with question_request_scope(str(tmp_path), site='one', owner='a', request_id=uuid4()):
        async with asyncio.timeout(1):
            async with question_request_scope(str(tmp_path), site='one', owner='b', request_id=uuid4()):
                async with question_request_scope(str(tmp_path), site='two', owner='a', request_id=uuid4()):
                    assert len(list((tmp_path / '.locks').glob('*.lock'))) == 3
