"""Server-only Raven history port for the isolated native-read path.

The port deliberately consumes ``VerifiedRavenSource`` values.  A Raven bridge
implementation must use ``RavenNativeSourceAdapter`` while resolving its
native rows; routes never accept native text, owner, site, or channel claims
from a browser payload.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from scr.stores.access.backend_client import StudentAccessContext

from .raven_native_source import RavenNativeSourceDenied, VerifiedRavenSource


@dataclass(frozen=True)
class NativeHistoryCursor:
    """A private, verified native ordering key (UTC timestamp, Raven name)."""

    timestamp: datetime
    message_id: str


@dataclass(frozen=True)
class NativeHistoryPage:
    """Newest-first, already-authorized native message page."""

    messages: tuple[VerifiedRavenSource, ...]
    has_more: bool


class NativeRavenHistoryProvider(Protocol):
    """A server-side Raven reader that never derives rows from projection IDs.

    Implementations are site-bound.  Before returning a source they prove the
    caller's native membership, assigned-bot binding, root relationship and
    owner/channel scope using Raven's own data.  ``channel_name`` is never an
    AI display title.
    """

    def history_through_source(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        limit: int,
        expected_final_role: Literal["user", "assistant"] = "user",
    ) -> tuple[VerifiedRavenSource, ...]: ...

    def list_page(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        before: NativeHistoryCursor | None,
        limit: int,
    ) -> NativeHistoryPage: ...

    def resolve_verified_message(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        expected_role: Literal["user", "assistant"],
    ) -> VerifiedRavenSource: ...


class NativeRavenTrainingPairProvider(Protocol):
    """Admin-only server port for a native training pair.

    ``chat_locator`` is the canonical deterministic Raven channel locator, but
    this provider must prove it maps to one site-bound conversation before it
    returns any source.  It never accepts owner/site/content from the request.
    """

    def resolve_training_pair(
        self,
        *,
        chat_locator: object,
        question_message_id: str,
        answer_message_id: str,
    ) -> tuple[VerifiedRavenSource, VerifiedRavenSource]: ...


@dataclass(frozen=True)
class NativeConversationMetadata:
    """Verified native timestamps; title intentionally remains state-owned."""

    owner_user_id: str
    site: str
    conversation_channel_id: str
    assigned_bot_id: str
    created_at: datetime
    last_activity_at: datetime
    last_activity_is_creation_fallback: bool


class NativeRavenConversationProvider(Protocol):
    """Server-side conversation metadata reader with the same native checks."""

    def get_conversation(
        self, *, access: StudentAccessContext, channel_id: str
    ) -> NativeConversationMetadata: ...


@dataclass(frozen=True)
class NativeConversationState:
    """Assistant-owned display state, never inferred from Raven channel_name."""

    title: str | None
    title_source: str | None


class NativeConversationStateReader(Protocol):
    """Read the isolated conversation-state record through A's repository."""

    def get_state(
        self, *, access: StudentAccessContext, site: str, channel_id: str
    ) -> NativeConversationState | None: ...

    def set_manual_title(
        self, *, access: StudentAccessContext, site: str, channel_id: str, title: str
    ) -> NativeConversationState: ...


class SqlAlchemyNativeConversationStateReader:
    """Thin adapter over A's typed ``conversation_state`` repository record."""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    def get_state(
        self, *, access: StudentAccessContext, site: str, channel_id: str
    ) -> NativeConversationState | None:
        # Import here so this port remains importable in bridge-only fixtures.
        from scr.DB.crud.memory import ChatMemoryRepository

        with self._session_factory() as session:
            with session.begin():
                state = ChatMemoryRepository(session).get_native_conversation_state(
                    access=access, site=site, channel_id=channel_id
                )
                if state is None:
                    return None
                return NativeConversationState(
                    title=state.display_title,
                    title_source=state.title_source,
                )

    def set_manual_title(
        self, *, access: StudentAccessContext, site: str, channel_id: str, title: str
    ) -> NativeConversationState:
        from scr.DB.crud.memory import ChatMemoryRepository

        with self._session_factory() as session:
            with session.begin():
                # Manual→manual is allowed.  A's repository rejects only an
                # automatic writer trying to replace an existing manual title.
                ChatMemoryRepository(session).set_native_title_if_not_manual(
                    access=access,
                    site=site,
                    channel_id=channel_id,
                    title=title,
                    title_source="manual",
                )
                state = ChatMemoryRepository(session).get_native_conversation_state(
                    access=access, site=site, channel_id=channel_id
                )
                if state is None:
                    raise RavenNativeSourceDenied("native conversation state is unavailable")
                return NativeConversationState(title=state.display_title, title_source=state.title_source)


@dataclass(frozen=True)
class NativeHeaderResource:
    site: str
    conversation_channel_id: str
    title: str | None
    title_source: str | None
    created_at: datetime
    last_activity_at: datetime
    last_activity_is_creation_fallback: bool


@dataclass(frozen=True)
class NativeMessageResource:
    site: str
    conversation_channel_id: str
    message_channel_id: str
    message_id: str
    role: str
    content: str
    timestamp: datetime


@dataclass(frozen=True)
class NativeMessagePageResource:
    messages: tuple[NativeMessageResource, ...]
    next_cursor: NativeHistoryCursor | None
    has_more: bool


class NativeRavenReadFacade:
    """Compose only verified Raven history with isolated conversation state."""

    def __init__(
        self,
        *,
        site: str,
        conversation_provider: NativeRavenConversationProvider,
        history_provider: NativeRavenHistoryProvider,
        state_reader: NativeConversationStateReader,
    ) -> None:
        if not isinstance(site, str) or not site or len(site) > 255:
            raise ValueError("native Raven site must be configured")
        self._site = site
        self._conversation_provider = conversation_provider
        self._history_provider = history_provider
        self._state_reader = state_reader

    @property
    def site(self) -> str:
        return self._site

    def get_header(self, *, access: StudentAccessContext, channel_id: str) -> NativeHeaderResource:
        conversation = self._conversation_provider.get_conversation(access=access, channel_id=channel_id)
        self._validate_conversation(access=access, channel_id=channel_id, conversation=conversation)
        state = self._state_reader.get_state(access=access, site=self._site, channel_id=channel_id)
        return NativeHeaderResource(
            site=self._site,
            conversation_channel_id=channel_id,
            title=state.title if state is not None else None,
            title_source=state.title_source if state is not None else None,
            created_at=_utc(conversation.created_at, "created_at"),
            last_activity_at=_utc(conversation.last_activity_at, "last_activity_at"),
            last_activity_is_creation_fallback=conversation.last_activity_is_creation_fallback,
        )

    def list_messages(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        before: NativeHistoryCursor | None,
        limit: int,
    ) -> NativeMessagePageResource:
        if not 1 <= limit <= 100:
            raise ValueError("native history limit must be between 1 and 100")
        conversation = self._conversation_provider.get_conversation(access=access, channel_id=channel_id)
        self._validate_conversation(access=access, channel_id=channel_id, conversation=conversation)
        page = self._history_provider.list_page(
            access=access, channel_id=channel_id, before=before, limit=limit
        )
        if not isinstance(page, NativeHistoryPage) or len(page.messages) > limit:
            raise RavenNativeSourceDenied("native history provider returned an invalid page")
        messages = tuple(
            self._resource_for_source(
                access=access,
                channel_id=channel_id,
                assigned_bot_id=conversation.assigned_bot_id,
                source=source,
            )
            for source in page.messages
        )
        _validate_newest_first(messages, before=before)
        next_cursor = None
        if page.has_more:
            if not messages:
                raise RavenNativeSourceDenied("native history page cannot have more without a cursor")
            last = messages[-1]
            next_cursor = NativeHistoryCursor(timestamp=last.timestamp, message_id=last.message_id)
        return NativeMessagePageResource(messages=messages, next_cursor=next_cursor, has_more=page.has_more)

    def rename(
        self, *, access: StudentAccessContext, channel_id: str, title: str
    ) -> NativeHeaderResource:
        conversation = self._conversation_provider.get_conversation(access=access, channel_id=channel_id)
        self._validate_conversation(access=access, channel_id=channel_id, conversation=conversation)
        state = self._state_reader.set_manual_title(
            access=access, site=self._site, channel_id=channel_id, title=title
        )
        return NativeHeaderResource(
            site=self._site,
            conversation_channel_id=channel_id,
            title=state.title,
            title_source=state.title_source,
            created_at=_utc(conversation.created_at, "created_at"),
            last_activity_at=_utc(conversation.last_activity_at, "last_activity_at"),
            last_activity_is_creation_fallback=conversation.last_activity_is_creation_fallback,
        )

    def history_through_source(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        limit: int,
        expected_final_role: Literal["user", "assistant"] = "user",
    ) -> tuple[VerifiedRavenSource, ...]:
        """Expose B's shared, verified context port without a projection lookup."""

        if not 1 <= limit <= 100:
            raise ValueError("native history limit must be between 1 and 100")
        conversation = self._conversation_provider.get_conversation(access=access, channel_id=channel_id)
        self._validate_conversation(access=access, channel_id=channel_id, conversation=conversation)
        sources = self._history_provider.history_through_source(
            access=access,
            channel_id=channel_id,
            message_id=message_id,
            limit=limit,
            expected_final_role=expected_final_role,
        )
        if not sources or len(sources) > limit:
            raise RavenNativeSourceDenied("native source history is unavailable")
        previous: tuple[datetime, str] | None = None
        for source in sources:
            resource = self._resource_for_source(
                access=access,
                channel_id=channel_id,
                assigned_bot_id=conversation.assigned_bot_id,
                source=source,
            )
            key = (resource.timestamp, resource.message_id)
            if previous is not None and key <= previous:
                raise RavenNativeSourceDenied("native source history is not chronological")
            previous = key
        final = sources[-1]
        if final.message_id != message_id or final.role != expected_final_role:
            raise RavenNativeSourceDenied("native source history final message has an unexpected verified role")
        return sources

    def resolve_verified_message(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        expected_role: Literal["user", "assistant"],
    ) -> VerifiedRavenSource:
        """Resolve one native message only through the configured Raven port."""

        conversation = self._conversation_provider.get_conversation(access=access, channel_id=channel_id)
        self._validate_conversation(access=access, channel_id=channel_id, conversation=conversation)
        source = self._history_provider.resolve_verified_message(
            access=access,
            channel_id=channel_id,
            message_id=message_id,
            expected_role=expected_role,
        )
        resource = self._resource_for_source(
            access=access,
            channel_id=channel_id,
            assigned_bot_id=conversation.assigned_bot_id,
            source=source,
        )
        if resource.message_id != message_id or resource.role != expected_role:
            raise RavenNativeSourceDenied("native message identity or role is not authorized")
        return source

    def resolve_message(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        expected_role: Literal["user", "assistant"],
    ) -> VerifiedRavenSource:
        """Compatibility spelling for C's in-place canonical feedback route."""
        return self.resolve_verified_message(
            access=access,
            channel_id=channel_id,
            message_id=message_id,
            expected_role=expected_role,
        )

    def conversation_reference(
        self, *, access: StudentAccessContext, channel_id: str
    ) -> NativeConversationMetadata:
        """Verify a conversation once for metadata-only native writes."""

        conversation = self._conversation_provider.get_conversation(access=access, channel_id=channel_id)
        self._validate_conversation(access=access, channel_id=channel_id, conversation=conversation)
        return conversation

    def _validate_conversation(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        conversation: NativeConversationMetadata,
    ) -> None:
        if (
            not isinstance(conversation, NativeConversationMetadata)
            or conversation.owner_user_id != access.user_id
            or conversation.site != self._site
            or conversation.conversation_channel_id != channel_id
            or not isinstance(conversation.assigned_bot_id, str)
            or not conversation.assigned_bot_id
        ):
            raise RavenNativeSourceDenied("native conversation is not authorized")
        created = _utc(conversation.created_at, "created_at")
        last_activity = _utc(conversation.last_activity_at, "last_activity_at")
        if conversation.last_activity_is_creation_fallback:
            if last_activity != created:
                raise RavenNativeSourceDenied("native creation fallback timestamp is inconsistent")
        elif last_activity < created:
            raise RavenNativeSourceDenied("native last activity predates conversation creation")

    def _resource_for_source(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        assigned_bot_id: str,
        source: VerifiedRavenSource,
    ) -> NativeMessageResource:
        if (
            not isinstance(source, VerifiedRavenSource)
            or source.owner_user_id != access.user_id
            or source.site != self._site
            or source.conversation_channel_id != channel_id
            or source.assigned_bot_id != assigned_bot_id
            or source.role not in {"user", "assistant"}
        ):
            raise RavenNativeSourceDenied("native history source is not authorized")
        return NativeMessageResource(
            site=source.site,
            conversation_channel_id=source.conversation_channel_id,
            message_channel_id=source.message_channel_id,
            message_id=source.message_id,
            role=source.role,
            content=source.content,
            timestamp=_utc(source.message_created_at, "message_created_at"),
        )


def _validate_newest_first(
    messages: tuple[NativeMessageResource, ...], *, before: NativeHistoryCursor | None
) -> None:
    prior: tuple[datetime, str] | None = None
    before_key = (_utc(before.timestamp, "cursor timestamp"), before.message_id) if before else None
    seen: set[str] = set()
    for message in messages:
        key = (message.timestamp, message.message_id)
        if message.message_id in seen or (prior is not None and key >= prior):
            raise RavenNativeSourceDenied("native history order is invalid")
        if before_key is not None and key >= before_key:
            raise RavenNativeSourceDenied("native history cursor boundary is invalid")
        seen.add(message.message_id)
        prior = key


def _utc(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise RavenNativeSourceDenied(f"native {field} must be UTC-aware")
    return value.astimezone(UTC)
