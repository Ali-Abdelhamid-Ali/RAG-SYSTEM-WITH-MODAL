"""Owner-scoped short-summary and explicit long-memory persistence."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, delete, or_, select, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scr.stores.access.backend_client import StudentAccessContext

from ..models.base import normalize_utc, utc_now
from ..models.chat import Chat
from ..models.messages import Message
from ..models.user_memory_fact import UserMemoryFact
from ..validation import (
    validate_access_user_id,
    validate_memory_fact_content,
    validate_memory_fact_kind,
    validate_non_negative_int,
    validate_uuid,
)
from .chat import ChatNotFound
from .chat_resources import ChatOwner, chat_owner_condition, validate_chat_owner
from .dev_session import DevSessionOwner
from .raven_provenance import canonical_raven_provenance_key
from ..schemas.raven_provenance import RavenConversationRef, RavenMessageRef


class MemoryFactNotFound(PermissionError):
    pass


MAX_ACTIVE_MEMORY_FACTS = 24


@dataclass(frozen=True)
class LoadedChatMemory:
    summary: str | None
    recent_messages: tuple[Message, ...]
    facts: tuple[UserMemoryFact, ...]


@dataclass(frozen=True)
class NativeConversationMemory:
    """Assistant-owned state plus only approved facts for one Raven channel."""

    summary: str | None
    summary_watermark_message_id: str | None
    summary_version: int
    facts: tuple[UserMemoryFact, ...]


class ChatMemoryRepository:
    """Transactional persistence for bounded chat summaries and approved facts."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_context(
        self,
        *,
        access: ChatOwner,
        chat_id: UUID,
        recent_limit: int,
        through_message_id: UUID,
    ) -> LoadedChatMemory:
        if not 1 <= recent_limit <= 100:
            raise ValueError("recent_limit must be between 1 and 100")
        chat = self._owned_chat(access=access, chat_id=chat_id)
        target = self._session.get(Message, through_message_id)
        if target is None or target.chat_id != chat_id:
            raise ValueError("memory context target does not belong to chat")
        through_target = or_(
            Message.timestamp < target.timestamp,
            and_(Message.timestamp == target.timestamp, Message.id <= target.id),
        )
        recent = list(
            self._session.scalars(
                select(Message)
                .where(Message.chat_id == chat_id, through_target)
                .order_by(Message.timestamp.desc(), Message.id.desc())
                .limit(recent_limit)
            )
        )
        facts = list(
            self._session.scalars(
                select(UserMemoryFact)
                .where(
                    self._fact_owner_condition(access),
                    UserMemoryFact.record_type == "approved_fact",
                    or_(UserMemoryFact.expires_at.is_(None), UserMemoryFact.expires_at > utc_now()),
                )
                .order_by(UserMemoryFact.approved_at.desc(), UserMemoryFact.id.desc())
                .limit(24)
            )
        )
        summary = None
        if chat.summary and chat.summary_through_message_id:
            watermark = self._session.get(Message, chat.summary_through_message_id)
            if (
                watermark is not None
                and watermark.chat_id == chat_id
                and (watermark.timestamp, watermark.id) <= (target.timestamp, target.id)
            ):
                summary = chat.summary
        return LoadedChatMemory(
            summary=summary,
            recent_messages=tuple(reversed(recent)),
            facts=tuple(facts),
        )

    def list_active_facts(
        self, *, access: ChatOwner, limit: int = MAX_ACTIVE_MEMORY_FACTS
    ) -> tuple[UserMemoryFact, ...]:
        """List only the caller's currently active approved memory facts."""

        validate_chat_owner(access)
        if not 1 <= limit <= MAX_ACTIVE_MEMORY_FACTS:
            raise ValueError(f"limit must be between 1 and {MAX_ACTIVE_MEMORY_FACTS}")
        return tuple(
            self._session.scalars(
                select(UserMemoryFact)
                .where(
                    self._fact_owner_condition(access),
                    UserMemoryFact.record_type == "approved_fact",
                    or_(UserMemoryFact.expires_at.is_(None), UserMemoryFact.expires_at > utc_now()),
                )
                .order_by(UserMemoryFact.approved_at.desc(), UserMemoryFact.id.desc())
                .limit(limit)
            )
        )

    def summary_work(
        self,
        *,
        access: ChatOwner,
        chat_id: UUID,
        recent_limit: int,
        source_limit: int,
    ) -> tuple[Chat, list[Message], str | None] | None:
        """Return one bounded, not-yet-covered transcript slice for summarizing."""
        chat = self._owned_chat(access=access, chat_id=chat_id)
        newest = list(
            self._session.scalars(
                select(Message)
                .where(Message.chat_id == chat_id)
                .order_by(Message.timestamp.desc(), Message.id.desc())
                .limit(recent_limit)
            )
        )
        if not newest:
            return None
        cutoff = newest[-1]
        before_cutoff = or_(
            Message.timestamp < cutoff.timestamp,
            and_(Message.timestamp == cutoff.timestamp, Message.id < cutoff.id),
        )
        watermark = None
        if chat.summary and chat.summary_through_message_id:
            candidate = self._session.get(Message, chat.summary_through_message_id)
            if candidate is not None and candidate.chat_id == chat_id:
                watermark = candidate
        conditions = [Message.chat_id == chat_id, before_cutoff]
        if watermark is not None:
            conditions.append(
                or_(
                    Message.timestamp > watermark.timestamp,
                    and_(Message.timestamp == watermark.timestamp, Message.id > watermark.id),
                )
            )
        records = list(
            self._session.scalars(
                select(Message)
                .where(*conditions)
                .order_by(Message.timestamp.asc(), Message.id.asc())
                .limit(source_limit)
            )
        )
        return (chat, records, chat.summary if watermark is not None else None) if records else None

    def compare_and_set_summary(
        self,
        *,
        access: ChatOwner,
        chat_id: UUID,
        expected_version: int,
        expected_through_message_id: UUID | None,
        summary: str,
        summary_token_count: int | None,
        through_message_id: UUID,
    ) -> bool:
        self._owned_chat(access=access, chat_id=chat_id)
        validate_non_negative_int(expected_version, "expected_version")
        validate_uuid(through_message_id, "through_message_id")
        validate_memory_fact_content(summary, name="summary", maximum_bytes=12_000)
        validate_non_negative_int(summary_token_count, "summary_token_count", nullable=True)
        through = self._session.get(Message, through_message_id)
        if through is None or through.chat_id != chat_id:
            raise ValueError("summary watermark does not belong to chat")
        statement = (
            update(Chat)
            .where(
                Chat.id == chat_id,
                chat_owner_condition(access),
                Chat.summary_version == expected_version,
                Chat.summary_through_message_id.is_(expected_through_message_id)
                if expected_through_message_id is None
                else Chat.summary_through_message_id == expected_through_message_id,
            )
            .values(
                summary=summary,
                summary_token_count=summary_token_count,
                summary_through_message_id=through_message_id,
                summary_version=Chat.summary_version + 1,
                summary_updated_at=utc_now(),
            )
        )
        return bool(self._session.execute(statement).rowcount)

    def add_approved_fact(
        self,
        *,
        access: ChatOwner,
        fact_id: UUID,
        source_chat_id: UUID,
        source_message_id: UUID,
        approved_by_user_id: str | None = None,
        content: str,
        kind: str = "preference",
        expires_at: datetime | None = None,
    ) -> UserMemoryFact:
        validate_chat_owner(access)
        validate_uuid(fact_id, "fact_id")
        validate_uuid(source_chat_id, "source_chat_id")
        validate_uuid(source_message_id, "source_message_id")
        self._validate_approval_owner(access=access, approved_by_user_id=approved_by_user_id)
        validate_memory_fact_content(content)
        validate_memory_fact_kind(kind)
        normalized_expiry = self._normalize_expiry(expires_at)
        chat = self._owned_chat(access=access, chat_id=source_chat_id)
        source = self._session.get(Message, source_message_id)
        if source is None or source.chat_id != chat.id or source.role != "user":
            raise ValueError("memory fact source must be a user message in the owned chat")
        existing = self._session.get(UserMemoryFact, fact_id)
        if existing is not None:
            if (
                not self._fact_has_owner(existing, access)
                or existing.source_chat_id != source_chat_id
                or existing.source_message_id != source_message_id
                or existing.content != content
                or existing.kind != kind
                or existing.expires_at != normalized_expiry
            ):
                raise ValueError("memory fact identifier is already bound to different data")
            return existing
        # The per-student cap bounds both prompt size and durable profile
        # growth. Lock existing rows while counting so normal concurrent
        # approvals cannot both pass a stale count.
        active = list(
            self._session.scalars(
                select(UserMemoryFact.id)
                .where(
                    self._fact_owner_condition(access),
                    UserMemoryFact.record_type == "approved_fact",
                    or_(UserMemoryFact.expires_at.is_(None), UserMemoryFact.expires_at > utc_now()),
                )
                .with_for_update()
            )
        )
        if len(active) >= MAX_ACTIVE_MEMORY_FACTS:
            raise ValueError("memory fact limit reached")
        fact = UserMemoryFact(
            id=fact_id,
            **self._fact_owner_values(access),
            record_type="approved_fact",
            source_chat_id=source_chat_id,
            source_message_id=source_message_id,
            content=content,
            kind=kind,
            approved_at=utc_now(),
            expires_at=normalized_expiry,
        )
        try:
            with self._session.begin_nested():
                self._session.add(fact)
                self._session.flush()
            return fact
        except IntegrityError:
            # An identical retry can race after the first existence check.
            # Recover only its committed winner; other integrity errors remain
            # visible to the caller.
            winner = self._session.scalar(
                select(UserMemoryFact).where(UserMemoryFact.id == fact_id).with_for_update()
            )
            if winner is None:
                raise
            if (
                not self._fact_has_owner(winner, access)
                or winner.source_chat_id != source_chat_id
                or winner.source_message_id != source_message_id
                or winner.content != content
                or winner.kind != kind
                or winner.expires_at != normalized_expiry
            ):
                raise ValueError("memory fact identifier is already bound to different data")
            return winner

    def source_user_message_content(
        self, *, access: ChatOwner, source_chat_id: UUID, source_message_id: UUID
    ) -> str:
        """Read an approval source only after both owner and role checks."""

        chat = self._owned_chat(access=access, chat_id=source_chat_id)
        validate_uuid(source_message_id, "source_message_id")
        source = self._session.scalar(
            select(Message).where(
                Message.id == source_message_id,
                Message.chat_id == chat.id,
                Message.role == "user",
            )
        )
        if source is None:
            raise ValueError("memory fact source must be a user message in the owned chat")
        return source.content

    def add_approved_fact_from_source(
        self,
        *,
        access: ChatOwner,
        fact_id: UUID,
        source_chat_id: UUID,
        source_message_id: UUID,
        approved_by_user_id: str | None = None,
        kind: str = "preference",
        expires_at: datetime | None = None,
    ) -> UserMemoryFact:
        """Create an approved fact from server-stored source text only.

        Browser clients never choose the durable fact content; they identify an
        owned user message and explicitly approve that exact text.
        """

        content = self.source_user_message_content(
            access=access,
            source_chat_id=source_chat_id,
            source_message_id=source_message_id,
        )
        return self.add_approved_fact(
            access=access,
            fact_id=fact_id,
            source_chat_id=source_chat_id,
            source_message_id=source_message_id,
            approved_by_user_id=approved_by_user_id,
            content=content,
            kind=kind,
            expires_at=expires_at,
        )

    def set_fact_expiry(
        self, *, access: ChatOwner, fact_id: UUID, expires_at: datetime | None
    ) -> UserMemoryFact:
        """Set a future UTC expiry, or explicitly clear it with ``None``."""

        validate_chat_owner(access)
        validate_uuid(fact_id, "fact_id")
        fact = self._session.scalar(
            select(UserMemoryFact)
            .where(UserMemoryFact.id == fact_id, self._fact_owner_condition(access), UserMemoryFact.record_type == "approved_fact")
            .with_for_update()
        )
        if fact is None:
            raise MemoryFactNotFound("memory fact is not accessible to this owner")
        fact.expires_at = self._normalize_expiry(expires_at)
        return fact

    def delete_fact(self, *, access: ChatOwner, fact_id: UUID) -> None:
        validate_uuid(fact_id, "fact_id")
        result = self._session.execute(
            delete(UserMemoryFact).where(
                UserMemoryFact.id == fact_id, self._fact_owner_condition(access), UserMemoryFact.record_type == "approved_fact"
            )
        )
        if not result.rowcount:
            raise MemoryFactNotFound("memory fact is not accessible to this user")

    def touch_facts_used_in_prompt(
        self, *, access: ChatOwner, fact_ids: Iterable[UUID]
    ) -> None:
        """Touch only fact IDs the caller actually rendered into a prompt."""

        validate_chat_owner(access)
        ids = list(dict.fromkeys(fact_ids))
        for fact_id in ids:
            validate_uuid(fact_id, "fact_id")
        if ids:
            self._session.execute(
                update(UserMemoryFact)
                .where(self._fact_owner_condition(access), UserMemoryFact.record_type == "approved_fact", UserMemoryFact.id.in_(ids))
                .values(last_used_at=utc_now())
            )

    def touch_facts(self, *, access: ChatOwner, fact_ids: Iterable[UUID]) -> None:
        """Compatibility alias; callers must pass only prompt-rendered facts."""

        self.touch_facts_used_in_prompt(access=access, fact_ids=fact_ids)

    def add_native_approved_fact(
        self,
        *,
        access: StudentAccessContext,
        fact_id: UUID,
        source: RavenMessageRef,
        content: str,
        kind: str = "preference",
        expires_at: datetime | None = None,
    ) -> UserMemoryFact:
        """Store one explicitly approved fact from a bridge-verified Raven user source.

        The native adapter must construct ``source`` only after role and owner
        verification. This repository accepts no browser-selected owner/channel
        fields and never creates a legacy Chat/Message projection.
        """
        user_id = validate_access_user_id(access.user_id)
        validate_uuid(fact_id, "fact_id")
        if source.owner_user_id != user_id:
            raise MemoryFactNotFound("native fact source is not accessible")
        validate_memory_fact_content(content)
        validate_memory_fact_kind(kind)
        normalized_expiry = self._normalize_expiry(expires_at)
        key = canonical_raven_provenance_key(
            record_type="approved_fact",
            values=(source.owner_user_id, source.site, source.channel_id, source.message_id, str(fact_id)),
        )
        existing = self._session.get(UserMemoryFact, fact_id)
        if existing is not None:
            if (
                existing.record_type != "approved_fact"
                or existing.user_id != user_id
                or existing.raven_site != source.site
                or existing.raven_channel_id != source.channel_id
                or existing.raven_source_message_id != source.message_id
                or existing.raven_provenance_key != key
                or existing.content != content
                or existing.kind != kind
                or existing.expires_at != normalized_expiry
            ):
                raise ValueError("native memory fact identifier is already bound to different data")
            return existing
        active = list(self._session.scalars(
            select(UserMemoryFact.id)
            .where(
                UserMemoryFact.user_id == user_id,
                UserMemoryFact.raven_site == source.site,
                UserMemoryFact.record_type == "approved_fact",
                or_(UserMemoryFact.expires_at.is_(None), UserMemoryFact.expires_at > utc_now()),
            ).with_for_update()
        ))
        if len(active) >= MAX_ACTIVE_MEMORY_FACTS:
            raise ValueError("memory fact limit reached")
        fact = UserMemoryFact(
            id=fact_id,
            user_id=user_id,
            approved_by_user_id=user_id,
            dev_session_id=None,
            source_chat_id=None,
            source_message_id=None,
            record_type="approved_fact",
            raven_site=source.site,
            raven_channel_id=source.channel_id,
            raven_source_message_id=source.message_id,
            raven_provenance_key=key,
            kind=kind,
            content=content,
            approved_at=utc_now(),
            expires_at=normalized_expiry,
        )
        try:
            with self._session.begin_nested():
                self._session.add(fact)
                self._session.flush()
            return fact
        except IntegrityError:
            winner = self._session.get(UserMemoryFact, fact_id)
            if winner is None:
                raise
            if (
                winner.raven_provenance_key != key or winner.content != content
                or winner.kind != kind or winner.expires_at != normalized_expiry
            ):
                raise ValueError("native memory fact identifier is already bound to different data")
            return winner

    def ensure_native_conversation_state(
        self,
        *,
        access: StudentAccessContext,
        state_id: UUID,
        site: str,
        channel_id: str,
        enable_default_title: bool,
    ) -> UserMemoryFact:
        """Idempotently initialize state without interpreting a Raven title."""
        if not isinstance(enable_default_title, bool):
            raise ValueError("enable_default_title must be boolean")
        validate_uuid(state_id, "state_id")
        current = self.get_native_conversation_state(
            access=access, site=site, channel_id=channel_id
        )
        if current is not None:
            if current.id != state_id:
                raise ValueError("native conversation state identifier is already bound to different data")
            # Ensuring state is deliberately non-destructive.  A later event
            # or job acceptance must not reset a manual title or summary. The
            # sole bootstrap promotion is a neutral AI-thread state to
            # ``default`` title ownership.
            if enable_default_title and self._is_neutral_native_state(current):
                self._session.execute(
                    update(UserMemoryFact)
                    .where(
                        UserMemoryFact.id == current.id,
                        UserMemoryFact.record_type == "conversation_state",
                        UserMemoryFact.display_title.is_(None),
                        UserMemoryFact.title_source.is_(None),
                        UserMemoryFact.summary.is_(None),
                        UserMemoryFact.summary_version == 0,
                        UserMemoryFact.summary_token_count.is_(None),
                        UserMemoryFact.summary_watermark_message_id.is_(None),
                    )
                    .values(title_source="default", state_updated_at=utc_now())
                )
                self._session.refresh(current)
            return current
        return self.upsert_native_conversation_state(
            access=access, state_id=state_id, site=site, channel_id=channel_id,
            display_title=None,
            title_source="default" if enable_default_title else None,
            summary=None, summary_version=0, summary_token_count=None,
            summary_watermark_message_id=None,
        )

    def ensure_native_conversation_state_locked(
        self,
        *,
        access: StudentAccessContext,
        state_id: UUID,
        site: str,
        channel_id: str,
    ) -> UserMemoryFact:
        """Create a neutral state if absent, then hold its row lock briefly.

        Activity/event writers use this only for a short server-side bucket
        count. It never fabricates a Raven title or an approval. Lifecycle
        initialization may later set a default/generated title through its
        own explicit CAS path.
        """
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        key = canonical_raven_provenance_key(
            record_type="conversation_state", values=(reference.owner_user_id, reference.site, reference.channel_id, "state")
        )
        state = self._session.scalar(
            select(UserMemoryFact)
            .where(UserMemoryFact.record_type == "conversation_state", UserMemoryFact.raven_provenance_key == key)
            .with_for_update()
        )
        if state is None:
            self.ensure_native_conversation_state(
                access=access, state_id=state_id, site=site, channel_id=channel_id,
                enable_default_title=False,
            )
            state = self._session.scalar(
                select(UserMemoryFact)
                .where(
                    UserMemoryFact.record_type == "conversation_state",
                    UserMemoryFact.raven_provenance_key == key,
                )
                .with_for_update()
            )
        if state is None:
            raise ChatNotFound("native conversation state does not exist")
        return state

    def get_native_conversation_state(
        self, *, access: StudentAccessContext, site: str, channel_id: str
    ) -> UserMemoryFact | None:
        """Return assistant-owned state for one verified native conversation.

        This does not read a Raven title. A true native display title is read
        by the Raven adapter; AI-thread generated/manual display state lives
        here because Raven has no corresponding title field.
        """

        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        key = canonical_raven_provenance_key(
            record_type="conversation_state", values=(reference.owner_user_id, reference.site, reference.channel_id, "state")
        )
        state = self._session.scalar(
            select(UserMemoryFact).where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_provenance_key == key,
            )
        )
        if state is not None and (
            state.user_id != user_id or state.raven_site != reference.site or state.raven_channel_id != reference.channel_id
        ):
            raise ValueError("native conversation state provenance conflicts")
        return state

    def list_active_native_facts(
        self, *, access: StudentAccessContext, site: str, channel_id: str, limit: int = MAX_ACTIVE_MEMORY_FACTS
    ) -> tuple[UserMemoryFact, ...]:
        """Return unexpired approved facts for one owner+site across Raven channels."""
        if not 1 <= limit <= MAX_ACTIVE_MEMORY_FACTS:
            raise ValueError(f"limit must be between 1 and {MAX_ACTIVE_MEMORY_FACTS}")
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        return tuple(self._session.scalars(
            select(UserMemoryFact)
            .where(
                UserMemoryFact.record_type == "approved_fact",
                UserMemoryFact.user_id == reference.owner_user_id,
                UserMemoryFact.raven_site == reference.site,
                or_(UserMemoryFact.expires_at.is_(None), UserMemoryFact.expires_at > utc_now()),
            )
            .order_by(UserMemoryFact.approved_at.desc(), UserMemoryFact.id.desc())
            .limit(limit)
        ))

    def set_native_fact_expiry(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        fact_id: UUID,
        expires_at: datetime | None,
    ) -> UserMemoryFact:
        """Change expiry for one approved fact in the verified Raven site only."""
        user_id = validate_access_user_id(access.user_id)
        validate_uuid(fact_id, "fact_id")
        # RavenConversationRef validates the site identifier without allowing
        # a route caller to select another student's identity.
        RavenConversationRef(owner_user_id=user_id, site=site, channel_id="fact-scope")
        fact = self._session.scalar(
            select(UserMemoryFact)
            .where(
                UserMemoryFact.id == fact_id,
                UserMemoryFact.record_type == "approved_fact",
                UserMemoryFact.user_id == user_id,
                UserMemoryFact.raven_site == site,
            )
            .with_for_update()
        )
        if fact is None:
            raise MemoryFactNotFound("native memory fact is not accessible")
        fact.expires_at = self._normalize_expiry(expires_at)
        return fact

    def delete_native_fact(
        self, *, access: StudentAccessContext, site: str, fact_id: UUID
    ) -> None:
        """Delete only a native approved fact in the caller's verified site."""
        user_id = validate_access_user_id(access.user_id)
        validate_uuid(fact_id, "fact_id")
        RavenConversationRef(owner_user_id=user_id, site=site, channel_id="fact-scope")
        result = self._session.execute(
            delete(UserMemoryFact).where(
                UserMemoryFact.id == fact_id,
                UserMemoryFact.record_type == "approved_fact",
                UserMemoryFact.user_id == user_id,
                UserMemoryFact.raven_site == site,
            )
        )
        if not result.rowcount:
            raise MemoryFactNotFound("native memory fact is not accessible")

    def touch_native_facts_used_in_prompt(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        fact_ids: Iterable[UUID],
    ) -> None:
        """Touch only same-owner, same-site facts actually rendered to a prompt."""
        user_id = validate_access_user_id(access.user_id)
        RavenConversationRef(owner_user_id=user_id, site=site, channel_id="fact-scope")
        ids = list(dict.fromkeys(fact_ids))
        for fact_id in ids:
            validate_uuid(fact_id, "fact_id")
        if ids:
            self._session.execute(
                update(UserMemoryFact)
                .where(
                    UserMemoryFact.id.in_(ids),
                    UserMemoryFact.record_type == "approved_fact",
                    UserMemoryFact.user_id == user_id,
                    UserMemoryFact.raven_site == site,
                )
                .values(last_used_at=utc_now())
            )

    def load_native_conversation_memory(
        self, *, access: StudentAccessContext, site: str, channel_id: str, fact_limit: int = MAX_ACTIVE_MEMORY_FACTS
    ) -> NativeConversationMemory:
        """Return summary/watermark verbatim; the adapter owns Raven history ordering."""
        state = self.get_native_conversation_state(access=access, site=site, channel_id=channel_id)
        return NativeConversationMemory(
            summary=state.summary if state is not None else None,
            summary_watermark_message_id=state.summary_watermark_message_id if state is not None else None,
            summary_version=state.summary_version if state is not None and state.summary_version is not None else 0,
            facts=self.list_active_native_facts(access=access, site=site, channel_id=channel_id, limit=fact_limit),
        )

    def upsert_native_conversation_state(
        self,
        *,
        access: StudentAccessContext,
        state_id: UUID,
        site: str,
        channel_id: str,
        display_title: str | None,
        title_source: str | None,
        summary: str | None,
        summary_version: int | None,
        summary_token_count: int | None,
        summary_watermark_message_id: str | None,
    ) -> UserMemoryFact:
        """Create or compare one typed state row without fabricating approval."""

        user_id = validate_access_user_id(access.user_id)
        validate_uuid(state_id, "state_id")
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        if display_title is not None and (not isinstance(display_title, str) or len(display_title) > 255):
            raise ValueError("display_title must be at most 255 characters or None")
        if title_source not in {None, "default", "generated", "manual"}:
            raise ValueError("title_source is invalid")
        if summary is not None:
            validate_memory_fact_content(summary, name="summary", maximum_bytes=12_000)
        validate_non_negative_int(summary_version, "summary_version", nullable=True)
        validate_non_negative_int(summary_token_count, "summary_token_count", nullable=True)
        if summary_watermark_message_id is not None:
            RavenMessageRef(
                owner_user_id=user_id, site=site, channel_id=channel_id,
                message_id=summary_watermark_message_id,
            )
        key = canonical_raven_provenance_key(
            record_type="conversation_state", values=(reference.owner_user_id, reference.site, reference.channel_id, "state")
        )
        current = self.get_native_conversation_state(access=access, site=site, channel_id=channel_id)
        if current is not None:
            if current.id != state_id:
                raise ValueError("native conversation state identifier is already bound to different data")
            comparable = (
                current.display_title == display_title
                and current.title_source == title_source
                and current.summary == summary
                and current.summary_version == summary_version
                and current.summary_token_count == summary_token_count
                and current.summary_watermark_message_id == summary_watermark_message_id
            )
            if comparable:
                return current
            # Activity collection may initialize a neutral, locked state before
            # the verified source reaches lifecycle initialization. The sole
            # permitted promotion is AI-thread `None -> default`; it cannot
            # overwrite a title, summary, watermark, or manual decision.
            neutral = self._is_neutral_native_state(current)
            if (
                neutral and title_source == "default" and display_title is None
                and summary is None and summary_version == 0
                and summary_token_count is None and summary_watermark_message_id is None
            ):
                current.title_source = "default"
                current.state_updated_at = utc_now()
                return current
            raise ValueError("native conversation state identifier is already bound to different data")
        state = UserMemoryFact(
            id=state_id,
            user_id=user_id,
            approved_by_user_id=None,
            dev_session_id=None,
            source_chat_id=None,
            source_message_id=None,
            record_type="conversation_state",
            raven_site=reference.site,
            raven_channel_id=reference.channel_id,
            raven_provenance_key=key,
            content=None,
            kind="conversation_state",
            approved_at=None,
            display_title=display_title,
            title_source=title_source,
            summary=summary,
            summary_version=summary_version,
            summary_token_count=summary_token_count,
            summary_watermark_message_id=summary_watermark_message_id,
            state_updated_at=utc_now(),
        )
        try:
            with self._session.begin_nested():
                self._session.add(state)
                self._session.flush()
            return state
        except IntegrityError:
            winner = self.get_native_conversation_state(access=access, site=site, channel_id=channel_id)
            if winner is None:
                raise
            return winner

    @staticmethod
    def _is_neutral_native_state(state: UserMemoryFact) -> bool:
        return (
            state.display_title is None
            and state.title_source is None
            and state.summary is None
            and state.summary_version == 0
            and state.summary_token_count is None
            and state.summary_watermark_message_id is None
        )

    def set_native_title_if_not_manual(
        self, *, access: StudentAccessContext, site: str, channel_id: str, title: str, title_source: str
    ) -> bool:
        """Atomically update display title unless a different manual title won.

        ``manual`` may replace an earlier manual title. Automatic writers
        cannot overwrite any manual title, including a concurrent rename.
        """
        if title_source not in {"default", "generated", "manual"}:
            raise ValueError("title_source is invalid")
        if not isinstance(title, str) or not title or len(title) > 255:
            raise ValueError("native display title must contain at most 255 characters")
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        key = canonical_raven_provenance_key(
            record_type="conversation_state", values=(reference.owner_user_id, reference.site, reference.channel_id, "state")
        )
        writable = true() if title_source == "manual" else UserMemoryFact.title_source.is_distinct_from("manual")
        result = self._session.execute(
            update(UserMemoryFact)
            .where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_provenance_key == key,
                writable,
            )
            .values(display_title=title, title_source=title_source, state_updated_at=utc_now())
        )
        if result.rowcount:
            return True
        if self.get_native_conversation_state(access=access, site=site, channel_id=channel_id) is None:
            raise ChatNotFound("native conversation state does not exist")
        return title_source == "manual"

    def compare_and_set_native_summary(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        expected_version: int,
        expected_watermark_message_id: str | None,
        summary: str,
        summary_token_count: int | None,
        watermark_message_id: str,
    ) -> bool:
        """Atomically advance native summary version and watermark."""
        validate_non_negative_int(expected_version, "expected_version")
        validate_non_negative_int(summary_token_count, "summary_token_count", nullable=True)
        validate_memory_fact_content(summary, name="summary", maximum_bytes=12_000)
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        RavenMessageRef(owner_user_id=user_id, site=site, channel_id=channel_id, message_id=watermark_message_id)
        if expected_watermark_message_id is not None:
            RavenMessageRef(owner_user_id=user_id, site=site, channel_id=channel_id, message_id=expected_watermark_message_id)
        key = canonical_raven_provenance_key(
            record_type="conversation_state", values=(reference.owner_user_id, reference.site, reference.channel_id, "state")
        )
        watermark_guard = (
            UserMemoryFact.summary_watermark_message_id.is_(None)
            if expected_watermark_message_id is None
            else UserMemoryFact.summary_watermark_message_id == expected_watermark_message_id
        )
        result = self._session.execute(
            update(UserMemoryFact)
            .where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_provenance_key == key,
                UserMemoryFact.summary_version == expected_version,
                watermark_guard,
            )
            .values(
                summary=summary,
                summary_token_count=summary_token_count,
                summary_watermark_message_id=watermark_message_id,
                summary_version=expected_version + 1,
                state_updated_at=utc_now(),
            )
        )
        if result.rowcount:
            return True
        if self.get_native_conversation_state(access=access, site=site, channel_id=channel_id) is None:
            raise ChatNotFound("native conversation state does not exist")
        return False

    def invalidate_native_summary_if_fenced(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        expected_version: int,
        expected_watermark_message_id: str | None,
    ) -> bool:
        """Clear a derived summary only when its current CAS fence still matches.

        A verified Raven source edit invalidates derived context, never the
        immutable native history, approved facts, or manual/generated title.
        The caller is responsible for holding the trusted channel lease while
        it verifies the edited source; this compare-and-set prevents an older
        worker from erasing a newer summary afterward.
        """

        validate_non_negative_int(expected_version, "expected_version")
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        if expected_watermark_message_id is not None:
            RavenMessageRef(
                owner_user_id=user_id,
                site=site,
                channel_id=channel_id,
                message_id=expected_watermark_message_id,
            )
        key = canonical_raven_provenance_key(
            record_type="conversation_state",
            values=(reference.owner_user_id, reference.site, reference.channel_id, "state"),
        )
        watermark_guard = (
            UserMemoryFact.summary_watermark_message_id.is_(None)
            if expected_watermark_message_id is None
            else UserMemoryFact.summary_watermark_message_id == expected_watermark_message_id
        )
        result = self._session.execute(
            update(UserMemoryFact)
            .where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_provenance_key == key,
                UserMemoryFact.summary_version == expected_version,
                watermark_guard,
            )
            .values(
                summary=None,
                summary_token_count=None,
                summary_watermark_message_id=None,
                summary_version=expected_version + 1,
                state_updated_at=utc_now(),
            )
        )
        if result.rowcount:
            return True
        if self.get_native_conversation_state(access=access, site=site, channel_id=channel_id) is None:
            raise ChatNotFound("native conversation state does not exist")
        return False

    def _owned_chat(self, *, access: ChatOwner, chat_id: UUID) -> Chat:
        validate_chat_owner(access)
        validate_uuid(chat_id, "chat_id")
        chat = self._session.scalar(
            select(Chat).where(Chat.id == chat_id, chat_owner_condition(access))
        )
        if chat is None:
            raise ChatNotFound("chat is not accessible to this user")
        return chat

    @staticmethod
    def _fact_owner_condition(access: ChatOwner):
        validate_chat_owner(access)
        if isinstance(access, DevSessionOwner):
            return UserMemoryFact.dev_session_id == access.digest
        return UserMemoryFact.user_id == validate_access_user_id(access.user_id)

    @staticmethod
    def _fact_owner_values(access: ChatOwner) -> dict[str, str | None]:
        validate_chat_owner(access)
        if isinstance(access, DevSessionOwner):
            return {"user_id": None, "approved_by_user_id": None, "dev_session_id": access.digest}
        user_id = validate_access_user_id(access.user_id)
        return {"user_id": user_id, "approved_by_user_id": user_id, "dev_session_id": None}

    @staticmethod
    def _fact_has_owner(fact: UserMemoryFact, access: ChatOwner) -> bool:
        values = ChatMemoryRepository._fact_owner_values(access)
        return (
            fact.user_id == values["user_id"]
            and fact.approved_by_user_id == values["approved_by_user_id"]
            and fact.dev_session_id == values["dev_session_id"]
        )

    @staticmethod
    def _validate_approval_owner(*, access: ChatOwner, approved_by_user_id: str | None) -> None:
        if isinstance(access, DevSessionOwner):
            if approved_by_user_id is not None:
                raise PermissionError("development memory approval has no ERP approver")
            return
        if approved_by_user_id != validate_access_user_id(access.user_id):
            raise PermissionError("only the owning student may approve a memory fact")

    @staticmethod
    def _normalize_expiry(expires_at: datetime | None) -> datetime | None:
        if expires_at is None:
            return None
        if not isinstance(expires_at, datetime):
            raise ValueError("expires_at must be a UTC datetime or None")
        normalized = normalize_utc(expires_at).astimezone(UTC).replace(tzinfo=None)
        if normalized <= utc_now():
            raise ValueError("expires_at must be in the future or None")
        return normalized
