from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scr.integrations.raven_native_history import (
    NativeConversationMetadata,
    NativeConversationState,
    NativeHistoryCursor,
    NativeHistoryPage,
    NativeRavenReadFacade,
)
from scr.integrations.raven_native_source import RavenNativeSourceDenied, VerifiedRavenSource
from scr.stores.access.backend_client import StudentAccessContext


_NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
_ACCESS = StudentAccessContext(user_id="student-a", role="student", course_offering_ids=())


def _source(*, message_id: str, role: str, seconds: int, owner: str = "student-a", bot: str = "bot-a") -> VerifiedRavenSource:
    return VerifiedRavenSource(
        owner_user_id=owner,
        assigned_bot_id=bot,
        site="raven.localhost",
        conversation_channel_id="thread-a",
        message_channel_id="parent-a" if message_id == "root" else "thread-a",
        source_title=None,
        channel_created_at=_NOW - timedelta(minutes=5),
        channel_last_activity_at=_NOW,
        last_activity_is_creation_fallback=False,
        message_id=message_id,
        content=f"content-{message_id}",
        message_created_at=_NOW + timedelta(seconds=seconds),
        role=role,
        source_key="a" * 64,
        source_revision=1 if role == "user" else 0,
    )


class _Conversation:
    def __init__(self, *, owner: str = "student-a", bot: str = "bot-a") -> None:
        self.owner = owner
        self.bot = bot

    def get_conversation(self, *, access, channel_id: str) -> NativeConversationMetadata:
        return NativeConversationMetadata(
            owner_user_id=self.owner,
            site="raven.localhost",
            conversation_channel_id=channel_id,
            assigned_bot_id=self.bot,
            created_at=_NOW - timedelta(minutes=5),
            last_activity_at=_NOW,
            last_activity_is_creation_fallback=False,
        )


class _History:
    def __init__(self, page: NativeHistoryPage, *, transcript: tuple[VerifiedRavenSource, ...] | None = None) -> None:
        self.page = page
        self.transcript = transcript or ()
        self.before = None

    def list_page(self, *, before, **_kwargs) -> NativeHistoryPage:
        self.before = before
        return self.page

    def history_through_source(self, **_kwargs):
        return self.transcript

    def resolve_verified_message(self, *, message_id, **_kwargs):
        return next(source for source in self.transcript if source.message_id == message_id)


class _State:
    def __init__(self) -> None:
        self.value = NativeConversationState(title="Manual title", title_source="manual")

    def get_state(self, **_kwargs):
        return self.value

    def set_manual_title(self, *, title, **_kwargs):
        self.value = NativeConversationState(title=title, title_source="manual")
        return self.value


def _facade(*, page: NativeHistoryPage, transcript: tuple[VerifiedRavenSource, ...] = (), owner: str = "student-a", bot: str = "bot-a") -> NativeRavenReadFacade:
    return NativeRavenReadFacade(
        site="raven.localhost",
        conversation_provider=_Conversation(owner=owner, bot=bot),
        history_provider=_History(page, transcript=transcript),
        state_reader=_State(),
    )


def test_native_facade_preserves_root_parent_reference_and_newest_page_cursor() -> None:
    newest = _source(message_id="assistant", role="assistant", seconds=2)
    older_root = _source(message_id="root", role="user", seconds=1)
    history = _History(NativeHistoryPage(messages=(newest, older_root), has_more=True))
    facade = NativeRavenReadFacade(
        site="raven.localhost", conversation_provider=_Conversation(), history_provider=history, state_reader=_State()
    )

    header = facade.get_header(access=_ACCESS, channel_id="thread-a")
    page = facade.list_messages(access=_ACCESS, channel_id="thread-a", before=None, limit=2)

    assert header.title == "Manual title" and header.title_source == "manual"
    assert page.messages[1].message_channel_id == "parent-a"
    assert page.next_cursor == NativeHistoryCursor(timestamp=older_root.message_created_at, message_id="root")
    assert history.before is None


def test_native_facade_rejects_cross_owner_bot_mismatch_and_bad_cursor_order() -> None:
    source = _source(message_id="assistant", role="assistant", seconds=1)
    with pytest.raises(RavenNativeSourceDenied):
        _facade(page=NativeHistoryPage(messages=(source,), has_more=False), owner="student-b").get_header(
            access=_ACCESS, channel_id="thread-a"
        )
    with pytest.raises(RavenNativeSourceDenied):
        _facade(page=NativeHistoryPage(messages=(_source(message_id="assistant", role="assistant", seconds=1, bot="other"),), has_more=False)).list_messages(
            access=_ACCESS, channel_id="thread-a", before=None, limit=1
        )
    # A provider must return strictly newest-first and strictly below `before`.
    old = _source(message_id="old", role="user", seconds=1)
    newer = _source(message_id="new", role="assistant", seconds=2)
    facade = _facade(page=NativeHistoryPage(messages=(old, newer), has_more=False))
    with pytest.raises(RavenNativeSourceDenied):
        facade.list_messages(access=_ACCESS, channel_id="thread-a", before=None, limit=2)
    facade = _facade(page=NativeHistoryPage(messages=(newer,), has_more=False))
    with pytest.raises(RavenNativeSourceDenied):
        facade.list_messages(
            access=_ACCESS,
            channel_id="thread-a",
            before=NativeHistoryCursor(timestamp=newer.message_created_at, message_id="new"),
            limit=1,
        )


def test_history_through_source_requires_current_verified_final_role_and_chronology() -> None:
    root = _source(message_id="root", role="user", seconds=1)
    answer = _source(message_id="assistant", role="assistant", seconds=2)
    facade = _facade(page=NativeHistoryPage(messages=(), has_more=False), transcript=(root, answer))
    assert facade.history_through_source(
        access=_ACCESS, channel_id="thread-a", message_id="assistant", limit=2, expected_final_role="assistant"
    ) == (root, answer)

    with pytest.raises(RavenNativeSourceDenied):
        facade.history_through_source(
            access=_ACCESS, channel_id="thread-a", message_id="assistant", limit=2, expected_final_role="user"
        )
    reversed_facade = _facade(page=NativeHistoryPage(messages=(), has_more=False), transcript=(answer, root))
    with pytest.raises(RavenNativeSourceDenied):
        reversed_facade.history_through_source(
            access=_ACCESS, channel_id="thread-a", message_id="root", limit=2, expected_final_role="user"
        )
