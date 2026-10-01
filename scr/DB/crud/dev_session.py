"""Local-development chat persistence scoped to a non-reversible session digest."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models.base import utc_now
from ..models.chat import Chat
from ..models.messages import Message
from ..validation import (
    validate_bool,
    validate_dev_session_digest,
    validate_feedback,
    validate_message_role,
    validate_model_used,
    validate_non_negative_int,
    validate_text_content,
    validate_uuid,
)
from .chat import ChatNotFound
from .messages import IdempotencyConflict


@dataclass(frozen=True)
class DevSessionOwner:
    """A digest supplied by the local-only route after capability validation."""

    digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "digest", validate_dev_session_digest(self.digest))


class _DevSessionChatSession:
    """Session-bound primitives used only by the short-transaction facade."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def create_chat(self, session_digest: str) -> UUID:
        owner = DevSessionOwner(session_digest)
        chat = Chat(id=uuid4(), user_id=None, dev_session_id=owner.digest)
        self._session.add(chat)
        self._session.flush()
        return chat.id

    def persist_message(
        self,
        session_digest: str,
        chat_id: UUID,
        message_id: UUID,
        role: str,
        content: str,
        *,
        token_count: int | None = None,
        response_time_ms: int | None = None,
        model_used: str = "",
        error_flag: bool = False,
        feedback: str | None = None,
    ) -> Message:
        owner = DevSessionOwner(session_digest)
        self._validate_message_input(
            message_id=message_id,
            role=role,
            content=content,
            token_count=token_count,
            response_time_ms=response_time_ms,
            model_used=model_used,
            error_flag=error_flag,
            feedback=feedback,
        )
        self._owned_chat(owner=owner, chat_id=chat_id)
        existing = self._session.get(Message, message_id)
        if existing is not None:
            self._assert_same_message(existing, chat_id=chat_id, role=role, content=content)
            return existing
        message = Message(
            id=message_id,
            chat_id=chat_id,
            role=role,
            content=content,
            token_count=token_count,
            response_time_ms=response_time_ms,
            model_used=model_used,
            error_flag=error_flag,
            feedback=feedback,
        )
        try:
            with self._session.begin_nested():
                self._session.add(message)
                self._session.flush()
        except IntegrityError:
            existing = self._session.scalar(
                select(Message).where(Message.id == message_id).with_for_update()
            )
            if existing is None:
                raise
            self._assert_same_message(existing, chat_id=chat_id, role=role, content=content)
            self._owned_chat(owner=owner, chat_id=chat_id)
            return existing
        self._session.execute(
            update(Chat)
            .where(Chat.id == chat_id, Chat.dev_session_id == owner.digest)
            .values(last_message_at=utc_now())
        )
        return message

    def recent_messages(self, session_digest: str, chat_id: UUID, limit: int) -> list[Message]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        owner = DevSessionOwner(session_digest)
        self._owned_chat(owner=owner, chat_id=chat_id)
        newest_first = list(
            self._session.scalars(
                select(Message)
                .where(Message.chat_id == chat_id)
                .order_by(Message.timestamp.desc(), Message.id.desc())
                .limit(limit)
            )
        )
        return list(reversed(newest_first))

    def _owned_chat(self, *, owner: DevSessionOwner, chat_id: UUID) -> Chat:
        validate_uuid(chat_id, "chat_id")
        chat = self._session.scalar(
            select(Chat).where(Chat.id == chat_id, Chat.dev_session_id == owner.digest)
        )
        if chat is None:
            raise ChatNotFound("chat is not accessible to this development session")
        return chat

    @staticmethod
    def _assert_same_message(message: Message, *, chat_id: UUID, role: str, content: str) -> None:
        if message.chat_id != chat_id or message.role != role or message.content != content:
            raise IdempotencyConflict("message UUID is already bound to different data")

    @staticmethod
    def _validate_message_input(
        *, message_id: UUID, role: str, content: str, token_count: int | None,
        response_time_ms: int | None, model_used: str, error_flag: bool, feedback: str | None,
    ) -> None:
        validate_uuid(message_id, "message_id")
        validate_message_role(role)
        validate_text_content(content)
        validate_non_negative_int(token_count, "token_count", nullable=True)
        validate_non_negative_int(response_time_ms, "response_time_ms", nullable=True)
        validate_model_used(model_used)
        validate_bool(error_flag, "error_flag")
        validate_feedback(feedback)


class DevSessionChatRepository:
    """Anonymous persistence facade with fresh, short SQL transactions only.

    It accepts a SHA-256 digest after the local route validates its capability.
    Local memory/title helpers live in owner-scoped repositories so this
    message facade stays narrowly responsible for chat/message persistence.
    """

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def create_chat(self, session_digest: str) -> UUID:
        return self._in_transaction(
            lambda session: _DevSessionChatSession(session).create_chat(session_digest)
        )

    def persist_message(
        self,
        session_digest: str,
        chat_id: UUID,
        message_id: UUID,
        role: str,
        content: str,
        **metadata: Any,
    ) -> Message:
        return self._in_transaction(
            lambda session: _DevSessionChatSession(session).persist_message(
                session_digest,
                chat_id,
                message_id,
                role,
                content,
                **metadata,
            )
        )

    def existing_message(self, session_digest: str, chat_id: UUID, message_id: UUID) -> Message | None:
        def read(session: Session) -> Message | None:
            repository = _DevSessionChatSession(session)
            repository._owned_chat(owner=DevSessionOwner(session_digest), chat_id=chat_id)
            message = session.get(Message, message_id)
            if message is not None and message.chat_id != chat_id:
                raise IdempotencyConflict("message UUID is already bound to another chat")
            return message

        return self._in_transaction(read)

    def recent_messages(self, session_digest: str, chat_id: UUID, limit: int) -> list[Message]:
        return self._in_transaction(
            lambda session: _DevSessionChatSession(session).recent_messages(session_digest, chat_id, limit)
        )

    def set_user_message_error_flag(
        self, *, session_digest: str, chat_id: UUID, message_id: UUID, error_flag: bool
    ) -> bool:
        """Expose the local sender's source-failure operation on its active store.

        The owner-scoped update remains implemented once in
        ``OwnedChatResourceRepository`` through the metadata facade; this
        method only keeps the sender's persistence protocol complete.
        """

        return DevSessionChatMetadataRepository(self._session_factory).set_user_message_error_flag(
            session_digest=session_digest,
            chat_id=chat_id,
            message_id=message_id,
            error_flag=error_flag,
        )

    def _in_transaction(self, operation: Any):
        with self._session_factory() as session:
            with session.begin():
                return operation(session)


class DevSessionChatMetadataRepository:
    """Short-transaction title, summary, and explicit-memory facade for local chats.

    Every operation reconstructs ``DevSessionOwner`` from the already-validated
    digest and delegates to the same owner-scoped primitives used by trusted
    Raven requests.  It intentionally never fabricates an ERP user.
    """

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def get_header(self, *, session_digest: str, chat_id: UUID):
        from .chat_resources import OwnedChatResourceRepository

        return self._in_transaction(
            lambda session: OwnedChatResourceRepository(session).get_header(
                owner=DevSessionOwner(session_digest), chat_id=chat_id
            )
        )

    def set_manual_title(self, *, session_digest: str, chat_id: UUID, title: str):
        from .chat_resources import OwnedChatResourceRepository

        return self._in_transaction(
            lambda session: OwnedChatResourceRepository(session).set_manual_title(
                owner=DevSessionOwner(session_digest), chat_id=chat_id, title=title
            )
        )

    def set_generated_title_if_default(self, *, session_digest: str, chat_id: UUID, title: str) -> bool:
        from .chat_resources import OwnedChatResourceRepository

        return self._in_transaction(
            lambda session: OwnedChatResourceRepository(session).set_generated_title_if_default(
                owner=DevSessionOwner(session_digest), chat_id=chat_id, title=title
            )
        )

    def has_default_title(self, *, session_digest: str, chat_id: UUID) -> bool:
        from .chat_resources import OwnedChatResourceRepository

        return self._in_transaction(
            lambda session: OwnedChatResourceRepository(session).has_default_title(
                owner=DevSessionOwner(session_digest), chat_id=chat_id
            )
        )

    def set_user_message_error_flag(
        self, *, session_digest: str, chat_id: UUID, message_id: UUID, error_flag: bool
    ) -> bool:
        from .chat_resources import OwnedChatResourceRepository

        return self._in_transaction(
            lambda session: OwnedChatResourceRepository(session).set_user_message_error_flag(
                owner=DevSessionOwner(session_digest),
                chat_id=chat_id,
                message_id=message_id,
                error_flag=error_flag,
            )
        )

    def get_context(self, *, session_digest: str, chat_id: UUID, recent_limit: int, through_message_id: UUID):
        from .memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).get_context(
                access=DevSessionOwner(session_digest),
                chat_id=chat_id,
                recent_limit=recent_limit,
                through_message_id=through_message_id,
            )
        )

    def summary_work(self, *, session_digest: str, chat_id: UUID, recent_limit: int, source_limit: int):
        from .memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).summary_work(
                access=DevSessionOwner(session_digest),
                chat_id=chat_id,
                recent_limit=recent_limit,
                source_limit=source_limit,
            )
        )

    def compare_and_set_summary(self, *, session_digest: str, chat_id: UUID, expected_version: int,
                                expected_through_message_id: UUID | None, summary: str,
                                summary_token_count: int | None, through_message_id: UUID) -> bool:
        from .memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).compare_and_set_summary(
                access=DevSessionOwner(session_digest),
                chat_id=chat_id,
                expected_version=expected_version,
                expected_through_message_id=expected_through_message_id,
                summary=summary,
                summary_token_count=summary_token_count,
                through_message_id=through_message_id,
            )
        )

    def list_active_facts(self, *, session_digest: str, limit: int = 24):
        from .memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).list_active_facts(
                access=DevSessionOwner(session_digest), limit=limit
            )
        )

    def add_approved_fact_from_source(self, *, session_digest: str, fact_id: UUID,
                                      source_chat_id: UUID, source_message_id: UUID,
                                      kind: str = "preference", expires_at=None):
        from .memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).add_approved_fact_from_source(
                access=DevSessionOwner(session_digest),
                fact_id=fact_id,
                source_chat_id=source_chat_id,
                source_message_id=source_message_id,
                kind=kind,
                expires_at=expires_at,
            )
        )

    def set_fact_expiry(self, *, session_digest: str, fact_id: UUID, expires_at):
        from .memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).set_fact_expiry(
                access=DevSessionOwner(session_digest), fact_id=fact_id, expires_at=expires_at
            )
        )

    def delete_fact(self, *, session_digest: str, fact_id: UUID) -> None:
        from .memory import ChatMemoryRepository

        self._in_transaction(
            lambda session: ChatMemoryRepository(session).delete_fact(
                access=DevSessionOwner(session_digest), fact_id=fact_id
            )
        )

    def touch_facts_used_in_prompt(self, *, session_digest: str, fact_ids) -> None:
        from .memory import ChatMemoryRepository

        self._in_transaction(
            lambda session: ChatMemoryRepository(session).touch_facts_used_in_prompt(
                access=DevSessionOwner(session_digest), fact_ids=fact_ids
            )
        )

    def _in_transaction(self, operation: Any):
        with self._session_factory() as session:
            with session.begin():
                return operation(session)
