"""Ownership-safe chat operations."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scr.stores.access.backend_client import StudentAccessContext

from ..models.chat import Chat
from ..validation import validate_access_user_id, validate_chat_title, validate_uuid


class ChatNotFound(PermissionError):
    pass


class ChatRepository:
    """Every read and write is scoped to ``StudentAccessContext.user_id``."""

    def __init__(self, session: Session):
        self._session = session

    def get_or_create_chat(self, *, access: StudentAccessContext, chat_id: UUID) -> Chat:
        self._validate_access(access)
        validate_uuid(chat_id, "chat_id")
        existing = self._session.get(Chat, chat_id)
        if existing is not None:
            if existing.user_id != access.user_id:
                raise ChatNotFound("chat is not accessible to this user")
            return existing
        chat = Chat(id=chat_id, user_id=access.user_id)
        try:
            # A duplicate key rolls back only this insert.  Other integrity
            # errors are re-raised unchanged below when no winner exists.
            with self._session.begin_nested():
                self._session.add(chat)
                self._session.flush()
            return chat
        except IntegrityError:
            # A locking query is a current read in MariaDB and safely ignored
            # by SQLite.  READ COMMITTED on the factory prevents stale
            # snapshots after the concurrent writer commits.
            winner = self._session.scalar(select(Chat).where(Chat.id == chat_id).with_for_update())
            if winner is None:
                raise
            if winner.user_id != access.user_id:
                raise ChatNotFound("chat is not accessible to this user")
            return winner

    def get_owned_chat(self, *, access: StudentAccessContext, chat_id: UUID) -> Chat:
        self._validate_access(access)
        validate_uuid(chat_id, "chat_id")
        chat = self._session.scalar(
            select(Chat).where(Chat.id == chat_id, Chat.user_id == access.user_id)
        )
        if chat is None:
            raise ChatNotFound("chat is not accessible to this user")
        return chat

    def list_owned_chats(self, *, access: StudentAccessContext, limit: int = 50) -> list[Chat]:
        self._validate_access(access)
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        return list(
            self._session.scalars(
                select(Chat)
                .where(Chat.user_id == access.user_id)
                .order_by(Chat.last_message_at.desc(), Chat.id.desc())
                .limit(limit)
            )
        )

    def set_manual_title(
        self, *, access: StudentAccessContext, chat_id: UUID, title: str
    ) -> Chat:
        """Set an owner-selected title that generation may never replace."""

        self._validate_access(access)
        validate_uuid(chat_id, "chat_id")
        normalized_title = validate_chat_title(title)
        result = self._session.execute(
            update(Chat)
            .where(Chat.id == chat_id, Chat.user_id == access.user_id)
            .values(title=normalized_title, title_source="manual")
            .execution_options(synchronize_session="fetch")
        )
        if not result.rowcount:
            raise ChatNotFound("chat is not accessible to this user")
        return self.get_owned_chat(access=access, chat_id=chat_id)

    def set_generated_title_if_default(
        self, *, access: StudentAccessContext, chat_id: UUID, title: str
    ) -> bool:
        """Write one generated title only while no manual/generated value exists."""

        self._validate_access(access)
        validate_uuid(chat_id, "chat_id")
        normalized_title = validate_chat_title(title)
        result = self._session.execute(
            update(Chat)
            .where(
                Chat.id == chat_id,
                Chat.user_id == access.user_id,
                Chat.title_source == "default",
            )
            .values(title=normalized_title, title_source="generated")
            .execution_options(synchronize_session="fetch")
        )
        return bool(result.rowcount)

    def has_default_title(self, *, access: StudentAccessContext, chat_id: UUID) -> bool:
        """Cheap owner-scoped preflight before scheduling title generation."""

        self._validate_access(access)
        validate_uuid(chat_id, "chat_id")
        source = self._session.scalar(
            select(Chat.title_source).where(
                Chat.id == chat_id, Chat.user_id == access.user_id
            )
        )
        if source is None:
            raise ChatNotFound("chat is not accessible to this user")
        return source == "default"

    @staticmethod
    def _validate_access(access: StudentAccessContext) -> None:
        validate_access_user_id(access.user_id)
