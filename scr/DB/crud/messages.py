"""Ownership-safe, idempotent message persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scr.stores.access.backend_client import StudentAccessContext

from ..models.base import normalize_utc, utc_now
from ..models.chat import Chat
from ..models.messages import Message
from .chat import ChatNotFound
from ..validation import (
    validate_bool,
    validate_access_user_id,
    validate_feedback,
    validate_message_role,
    validate_model_used,
    validate_non_negative_int,
    validate_text_content,
    validate_uuid,
)


class IdempotencyConflict(ValueError):
    """A supplied message UUID was already used for different content."""


class MessageNotFound(PermissionError):
    """A requested message is not an assistant message in the owned chat."""


@dataclass(frozen=True)
class MessagePageCursor:
    timestamp: datetime
    message_id: UUID


@dataclass(frozen=True)
class MessagePage:
    messages: tuple[Message, ...]
    next_cursor: MessagePageCursor | None
    has_more: bool


class MessageRepository:
    """Message writes require a caller-provided UUID for retry idempotency."""

    def __init__(self, session: Session):
        self._session = session

    def persist_message(
        self,
        *,
        access: StudentAccessContext,
        chat_id: UUID,
        message_id: UUID,
        role: str,
        content: str,
        token_count: int | None = None,
        response_time_ms: int | None = None,
        model_used: str = "",
        error_flag: bool = False,
        feedback: str | None = None,
    ) -> Message:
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
        # Authorize the chat before looking up a message UUID.  This prevents a
        # caller from learning whether another user's idempotency UUID exists.
        self._assert_owned(access, chat_id)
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
            # Recover only a true duplicate by reading the winner as a current
            # locked row.  A failed FK/truncation/etc. has no winner and its
            # original IntegrityError is deliberately propagated.
            existing = self._session.scalar(
                select(Message).where(Message.id == message_id).with_for_update()
            )
            if existing is None:
                raise
            self._assert_same_message(existing, chat_id=chat_id, role=role, content=content)
            self._assert_owned(access, chat_id)
            return existing

        # Request-wide provider usage is accounted once through ModelRun, after
        # its reply is durably bound.  This legacy completion-only field must
        # never increment Chat.total_tokens_used or it double-counts.
        self._session.execute(
            update(Chat)
            .where(Chat.id == chat_id, Chat.user_id == access.user_id)
            .values(last_message_at=utc_now())
        )
        return message

    def recent_messages(
        self, *, access: StudentAccessContext, chat_id: UUID, limit: int
    ) -> list[Message]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        self._assert_owned(access, chat_id)
        newest_first = list(
            self._session.scalars(
                select(Message)
                .where(Message.chat_id == chat_id)
                .order_by(Message.timestamp.desc(), Message.id.desc())
                .limit(limit)
            )
        )
        return list(reversed(newest_first))

    def list_owned_page(
        self,
        *,
        access: StudentAccessContext,
        chat_id: UUID,
        before: MessagePageCursor | None = None,
        limit: int = 30,
    ) -> MessagePage:
        """Return one stable, owner-scoped history page without OFFSET."""

        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        self._assert_owned(access, chat_id)
        conditions = [Message.chat_id == chat_id]
        if before is not None:
            if not isinstance(before, MessagePageCursor):
                raise ValueError("before must be a message page cursor")
            validate_uuid(before.message_id, "cursor.message_id")
            if not isinstance(before.timestamp, datetime):
                raise ValueError("cursor.timestamp must be a datetime")
            target = self._session.get(Message, before.message_id)
            normalized = normalize_utc(before.timestamp).astimezone(UTC).replace(tzinfo=None)
            if target is None or target.chat_id != chat_id or target.timestamp != normalized:
                raise ValueError("cursor is not valid for this chat")
            conditions.append(
                or_(
                    Message.timestamp < normalized,
                    and_(Message.timestamp == normalized, Message.id < before.message_id),
                )
            )
        newest = list(
            self._session.scalars(
                select(Message)
                .where(*conditions)
                .order_by(Message.timestamp.desc(), Message.id.desc())
                .limit(limit + 1)
            )
        )
        has_more = len(newest) > limit
        page_descending = newest[:limit]
        next_cursor = None
        if has_more and page_descending:
            tail = page_descending[-1]
            next_cursor = MessagePageCursor(
                timestamp=normalize_utc(tail.timestamp), message_id=tail.id
            )
        return MessagePage(
            messages=tuple(reversed(page_descending)), next_cursor=next_cursor, has_more=has_more
        )

    def set_assistant_feedback(
        self,
        *, access: StudentAccessContext, chat_id: UUID, message_id: UUID, feedback: str | None
    ) -> Message:
        """Set or clear feedback only on an assistant reply in the owned chat."""

        self._assert_owned(access, chat_id)
        validate_uuid(message_id, "message_id")
        validate_feedback(feedback)
        message = self._session.scalar(
            select(Message).where(
                Message.id == message_id,
                Message.chat_id == chat_id,
                Message.role == "assistant",
            )
        )
        if message is None:
            raise MessageNotFound("assistant message is not accessible in this chat")
        message.feedback = feedback
        return message

    def _assert_owned(self, access: StudentAccessContext, chat_id: UUID) -> Chat:
        validate_access_user_id(access.user_id)
        validate_uuid(chat_id, "chat_id")
        chat = self._session.scalar(
            select(Chat).where(Chat.id == chat_id, Chat.user_id == access.user_id)
        )
        if chat is None:
            raise ChatNotFound("chat is not accessible to this user")
        return chat

    @staticmethod
    def _assert_same_message(message: Message, *, chat_id: UUID, role: str, content: str) -> None:
        if message.chat_id != chat_id or message.role != role or message.content != content:
            raise IdempotencyConflict("message UUID is already bound to different data")

    @staticmethod
    def _validate_message_input(
        *,
        message_id: UUID,
        role: str,
        content: str,
        token_count: int | None,
        response_time_ms: int | None,
        model_used: str,
        error_flag: bool,
        feedback: str | None,
    ) -> None:
        validate_uuid(message_id, "message_id")
        validate_message_role(role)
        validate_text_content(content)
        validate_non_negative_int(token_count, "token_count", nullable=True)
        validate_non_negative_int(response_time_ms, "response_time_ms", nullable=True)
        validate_model_used(model_used)
        validate_bool(error_flag, "error_flag")
        validate_feedback(feedback)
