"""Native acceptance binds thread inheritance to its verified source and epoch."""
import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from scr.DB.schemas.course_selection import CourseSelectionState
from scr.integrations import raven_chat_service as service
from scr.integrations.raven_job_contract import RavenJobRequest
from scr.integrations.raven_native_source import VerifiedRavenSource


def _case(monkeypatch, *, message_channel="thread", epoch="a" * 64):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    source = VerifiedRavenSource(owner_user_id="student", assigned_bot_id="bot", site="site",
        conversation_channel_id="thread", message_channel_id=message_channel, source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="q1", content="hello", message_created_at=now, role="user", source_key="a" * 64)
    order = []
    def resolve(**_):
        order.append("proof")
        return source
    async def accept(*args, **kwargs):
        order.append("accept")
        return "accepted"
    def inherit(factory, **kwargs):
        order.append(("inherit", kwargs))
        return CourseSelectionState()
    lifecycle = SimpleNamespace(resolve_question=resolve, accept_verified_source=AsyncMock(side_effect=accept))
    app = SimpleNamespace(state=SimpleNamespace(retirement_http_configured=True,
        retirement_http_barrier=SimpleNamespace(acquire_worker=Mock()),
        account_epoch_evidence=SimpleNamespace(account_evidence=Mock()), raven_native_job_lifecycle=lifecycle,
        raven_chat_session_factory=lambda: None, raven_chat_settings=SimpleNamespace(site="site")))
    def current_epoch(*args, **kwargs):
        order.append("epoch")
        if isinstance(epoch, Exception):
            raise epoch
        return epoch
    monkeypatch.setattr(service, "message_account_epoch", current_epoch)
    monkeypatch.setattr(service, "_mounted_settings", lambda _: SimpleNamespace(site="site"))
    monkeypatch.setattr(service, "inherit_native_course_selection", inherit)
    monkeypatch.setattr(service, "load_native_course_selection", lambda *a, **k: CourseSelectionState())
    payload = RavenJobRequest(owner_user_id="student", channel_id="thread", question_message_id="q1", question="hello")
    return payload, SimpleNamespace(app=app), lifecycle, order


def test_thread_reply_inherits_once_after_source_and_epoch(monkeypatch):
    payload, request, lifecycle, order = _case(monkeypatch)
    assert asyncio.run(service.accept_native_job(payload, request, parent_channel_id="dm")) == "accepted"
    assert [item if isinstance(item, str) else item[0] for item in order] == ["proof", "epoch", "inherit", "accept"]
    assert order[2][1]["parent_channel_id"] == "dm" and order[2][1]["identity_epoch"] == "a" * 64


@pytest.mark.parametrize(("source_parent", "hint", "epoch", "status"), [
    ("dm", "other", "a" * 64, 409), ("thread", "dm", ValueError("old"), 409),
    ("thread", "dm", RuntimeError("offline"), 503),
])
def test_invalid_parent_or_epoch_never_inherits_or_accepts(monkeypatch, source_parent, hint, epoch, status):
    payload, request, lifecycle, order = _case(monkeypatch, message_channel=source_parent, epoch=epoch)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(service.accept_native_job(payload, request, parent_channel_id=hint))
    assert caught.value.status_code == status
    assert not any(isinstance(item, tuple) for item in order)
    lifecycle.accept_verified_source.assert_not_awaited()


def test_dm_does_not_inherit(monkeypatch):
    payload, request, lifecycle, order = _case(monkeypatch)
    assert asyncio.run(service.accept_native_job(payload, request)) == "accepted"
    assert not any(isinstance(item, tuple) for item in order)


def test_root_inherits_only_once(monkeypatch):
    payload, request, lifecycle, order = _case(monkeypatch, message_channel="dm")
    assert asyncio.run(service.accept_native_job(payload, request, parent_channel_id="dm")) == "accepted"
    assert sum(isinstance(item, tuple) for item in order) == 1


def test_explicit_selection_on_root_does_not_inherit(monkeypatch):
    payload, request, lifecycle, order = _case(monkeypatch, message_channel="dm")
    payload = payload.model_copy(update={"library_selection": SimpleNamespace(courses=(), course_ref="course/x",
        chapter_refs=(), lesson_refs=(), private_resource_ids=())})
    monkeypatch.setattr(service, "resolve_native_library_selection", AsyncMock(return_value=object()))
    assert asyncio.run(service.accept_native_job(payload, request)) == "accepted"
    assert not any(isinstance(item, tuple) for item in order)


def test_failed_inheritance_does_not_accept(monkeypatch):
    payload, request, lifecycle, order = _case(monkeypatch)
    def unavailable(*args, **kwargs):
        raise RuntimeError("database unavailable")
    monkeypatch.setattr(service, "inherit_native_course_selection", unavailable)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(service.accept_native_job(payload, request, parent_channel_id="dm"))
    assert (caught.value.status_code, caught.value.detail) == (503, "thread_seed_unavailable")
    lifecycle.accept_verified_source.assert_not_awaited()
