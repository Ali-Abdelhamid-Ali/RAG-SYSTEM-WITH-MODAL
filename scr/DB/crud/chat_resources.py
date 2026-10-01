"""Read and title primitives shared by local and trusted S2S chat resources."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypeAlias
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from scr.stores.access.backend_client import StudentAccessContext

from ..models.base import normalize_utc
from ..models.chat import Chat
from ..models.messages import Message
from ..validation import (
    validate_access_user_id,
    validate_bool,
    validate_chat_title,
    validate_dev_session_digest,
    validate_uuid,
)
from .chat import ChatNotFound
from .dev_session import DevSessionOwner
from .messages import MessagePage, MessagePageCursor


ChatOwner: TypeAlias = StudentAccessContext | DevSessionOwner


@dataclass(frozen=True)
class OwnedChatHeader:
    chat_id: UUID
    title: str
    title_source: str


class OwnedChatResourceRepository:
    """Owner-safe resource reads for either an ERP user or local session digest."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_header(self, *, owner: ChatOwner, chat_id: UUID) -> OwnedChatHeader:
        chat = self._owned_chat(owner=owner, chat_id=chat_id)
        return OwnedChatHeader(chat_id=chat.id, title=chat.title, title_source=chat.title_source)

    def set_manual_title(self, *, owner: ChatOwner, chat_id: UUID, title: str) -> OwnedChatHeader:
        validate_uuid(chat_id, "chat_id")
        normalized_title = validate_chat_title(title)
        result = self._session.execute(
            update(Chat)
            .where(Chat.id == chat_id, self._owner_condition(owner))
            .values(title=normalized_title, title_source="manual")
            .execution_options(synchronize_session="fetch")
        )
        if not result.rowcount:
            raise ChatNotFound("chat is not accessible")
        return self.get_header(owner=owner, chat_id=chat_id)

    def set_generated_title_if_default(self, *, owner: ChatOwner, chat_id: UUID, title: str) -> bool:
        """Apply exactly one generated title without racing a manual rename."""

        validate_uuid(chat_id, "chat_id")
        normalized_title = validate_chat_title(title)
        result = self._session.execute(
            update(Chat)
            .where(
                Chat.id == chat_id,
                self._owner_condition(owner),
                Chat.title_source == "default",
            )
            .values(title=normalized_title, title_source="generated")
            .execution_options(synchronize_session="fetch")
        )
        return bool(result.rowcount)

    def has_default_title(self, *, owner: ChatOwner, chat_id: UUID) -> bool:
        """Return the owner-scoped preflight used before a title model call."""

        validate_uuid(chat_id, "chat_id")
        source = self._session.scalar(
            select(Chat.title_source).where(Chat.id == chat_id, self._owner_condition(owner))
        )
        if source is None:
            raise ChatNotFound("chat is not accessible")
        return source == "default"

    def set_user_message_error_flag(
        self, *, owner: ChatOwner, chat_id: UUID, message_id: UUID, error_flag: bool
    ) -> bool:
        """Record a confirmed source failure without exposing another owner's row."""

        validate_uuid(chat_id, "chat_id")
        validate_uuid(message_id, "message_id")
        validate_bool(error_flag, "error_flag")
        self._owned_chat(owner=owner, chat_id=chat_id)
        result = self._session.execute(
            update(Message)
            .where(
                Message.id == message_id,
                Message.chat_id == chat_id,
                Message.role == "user",
            )
            .values(error_flag=error_flag)
        )
        if not result.rowcount:
            raise ChatNotFound("user message is not accessible")
        return bool(result.rowcount)

    def list_messages(
        self,
        *,
        owner: ChatOwner,
        chat_id: UUID,
        before: MessagePageCursor | None,
        limit: int,
    ) -> MessagePage:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        self._owned_chat(owner=owner, chat_id=chat_id)
        conditions = [Message.chat_id == chat_id]
        if before is not None:
            if not isinstance(before, MessagePageCursor):
                raise ValueError("before must be a message page cursor")
            validate_uuid(before.message_id, "cursor.message_id")
            if not isinstance(before.timestamp, datetime):
                raise ValueError("cursor.timestamp must be a datetime")
            timestamp = normalize_utc(before.timestamp).astimezone(UTC).replace(tzinfo=None)
            target = self._session.get(Message, before.message_id)
            if target is None or target.chat_id != chat_id or target.timestamp != timestamp:
                raise ValueError("cursor is not valid for this chat")
            conditions.append(
                or_(
                    Message.timestamp < timestamp,
                    and_(Message.timestamp == timestamp, Message.id < before.message_id),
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

    def _owned_chat(self, *, owner: ChatOwner, chat_id: UUID) -> Chat:
        validate_uuid(chat_id, "chat_id")
        chat = self._session.scalar(select(Chat).where(Chat.id == chat_id, self._owner_condition(owner)))
        if chat is None:
            raise ChatNotFound("chat is not accessible")
        return chat

    @staticmethod
    def _owner_condition(owner: ChatOwner):
        return chat_owner_condition(owner)


def chat_owner_condition(owner: ChatOwner):
    """One owner predicate shared by resource and memory persistence."""

    if isinstance(owner, DevSessionOwner):
        return Chat.dev_session_id == validate_dev_session_digest(owner.digest)
    if isinstance(owner, StudentAccessContext):
        return Chat.user_id == validate_access_user_id(owner.user_id)
    raise ValueError("unsupported chat owner")


def validate_chat_owner(owner: ChatOwner) -> ChatOwner:
    """Validate an owner without exposing a cross-owner fallback path."""

    if isinstance(owner, DevSessionOwner):
        validate_dev_session_digest(owner.digest)
        return owner
    if isinstance(owner, StudentAccessContext):
        validate_access_user_id(owner.user_id)
        return owner
    raise ValueError("unsupported chat owner")
