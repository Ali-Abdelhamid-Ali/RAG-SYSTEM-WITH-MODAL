"""Trusted-server adapter for mirroring selected Raven transcript events.

This module deliberately has no FastAPI route, Raven hook registration, or
browser-facing API.  The Raven/Frappe server must construct this adapter with
site-bound settings and call it only after it has authenticated the ERP user.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from typing import Any, Protocol
from uuid import UUID, uuid5

from scr.stores.access.backend_client import StudentAccessContext


# This value is a durable schema identifier, not a secret.  Changing it would
# create a different ID space and sever existing Raven-to-chat mappings.
RAVEN_PERSISTENCE_NAMESPACE = UUID("6e0b4d40-0dfd-5a56-9760-1df29b4e380b")
ALLOWED_RAVEN_TRANSCRIPT_ROLES = frozenset({"user", "assistant"})
_REQUIRED_CHAT_SCHEMA: dict[str, set[str]] = {
    "chats": {
        "id", "user_id", "dev_session_id", "last_message_at",
        "summary_version", "summary_through_message_id", "summary_token_count",
        "total_tokens_used", "title", "title_source",
    },
    "messages": {"id", "chat_id", "role", "content", "timestamp", "token_count", "error_flag"},
    "user_memory_facts": {
        "id", "user_id", "source_chat_id", "source_message_id", "content",
        "record_type", "raven_site", "raven_channel_id", "raven_source_message_id",
        "raven_provenance_key", "display_title", "title_source", "summary",
        "summary_version", "summary_token_count", "summary_watermark_message_id", "state_updated_at",
    },
    "rag_chat_jobs": {
        "id", "job_key", "kind", "owner_user_id", "site", "channel_id",
        "question_message_id", "state", "lease_fence", "generation_started_at",
        "summary_coalesce_version", "raven_reply_message_id", "answer_content", "answer_content_digest",
    },
    "model_runs": {
        "id", "chat_id", "triggering_message_id", "answer_message_id",
        "invocation_kind", "outcome", "provider", "configured_model", "started_at",
        "prompt_messages", "request_parameters", "input_attachment", "raven_owner_user_id",
        "raven_site", "raven_channel_id", "raven_triggering_message_id",
        "raven_answer_message_id", "raven_provenance_key",
    },
    "chat_events": {
        "id", "chat_id", "ui_session_id", "event_type", "bucket_started_at", "received_at",
        "raven_owner_user_id", "raven_site", "raven_channel_id", "raven_provenance_key",
    },
    "message_feedback": {
        "id", "chat_id", "message_id", "feedback", "updated_at", "raven_owner_user_id",
        "raven_site", "raven_channel_id", "raven_message_id", "raven_provenance_key",
    },
    "retrieval_results": {
        "id", "chat_id", "retrieval_request_id", "model_run_id", "provider",
        "collection_name", "chunk_id", "selected_rank", "raven_owner_user_id", "raven_site",
        "raven_channel_id", "raven_query_message_id", "raven_provenance_key",
    },
    "training_examples": {
        "id", "chat_id", "question_message_id", "answer_message_id",
        "dataset_version", "eligible", "review_state", "review_version", "raven_owner_user_id",
        "raven_site", "raven_channel_id", "raven_question_message_id",
        "raven_answer_message_id", "raven_provenance_key",
    },
}
_REQUIRED_CHAT_SCHEMA_REVISION = "20260930_raven_native_refs"

# The legacy Raven projection used ``chats`` and ``messages`` as an internal
# mirror.  The isolated native cutover intentionally removes those two tables
# after every retained native row has been checked for a NULL legacy reference.
# Keep the legacy readiness contract above intact for the main/legacy runtime;
# only the explicitly enabled native composition uses this post-cutover shape.
_REQUIRED_NATIVE_SCHEMA: dict[str, set[str]] = {
    table: set(columns)
    for table, columns in _REQUIRED_CHAT_SCHEMA.items()
    if table not in {"chats", "messages"}
}
_REQUIRED_NATIVE_SCHEMA["rag_chat_jobs"].add("source_revision")
_REQUIRED_NATIVE_SCHEMA["rag_chat_jobs"].update({"request_id", "trace_id", "traceparent"})
_REQUIRED_NATIVE_SCHEMA["model_runs"].add("raven_source_revision")
_REQUIRED_NATIVE_SCHEMA_REVISION = "20261004_job_correlation"


def _native_persistence_enabled() -> bool:
    """Return the isolated native-cutover switch without importing app wiring."""

    value = os.getenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


class RavenPersistenceError(RuntimeError):
    """Base error for a trusted Raven persistence call."""


class RavenOwnershipDenied(RavenPersistenceError):
    """The Raven channel was not positively verified for the ERP user."""


class InvalidRavenTranscript(RavenPersistenceError):
    """The trusted server provided an invalid Raven event."""


@dataclass(frozen=True)
class RavenPersistenceSettings:
    """Server-owned, immutable binding for one Raven site.

    Construct this only from the Raven/Frappe site's trusted configuration.
    Neither ``site`` nor ``namespace`` may be selected by browser input.
    """

    site: str
    namespace: UUID = RAVEN_PERSISTENCE_NAMESPACE

    def __post_init__(self) -> None:
        if not isinstance(self.site, str) or not self.site.strip():
            raise ValueError("Raven persistence settings require a non-empty site")
        if not isinstance(self.namespace, UUID):
            raise TypeError("Raven persistence namespace must be a UUID")


class RavenChannelOwnershipVerifier(Protocol):
    """Trusted Raven-server callback which proves ERP ownership of a channel."""

    def __call__(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
    ) -> bool: ...


class RavenChatCrud(Protocol):
    """Transactional CRUD port implemented by the SQLAlchemy data layer.

    ``persist_message`` must owner-check ``access`` and atomically create the
    derived chat if needed and insert the message.  Replaying the same message
    UUID with the same role/content is a no-op; a different chat, role, or
    content for that UUID must raise the data layer's conflict error.
    ``recent_messages`` must owner-check ``access`` and return the newest
    ``limit`` records in chronological order.
    """

    def persist_message(
        self,
        *,
        access: StudentAccessContext,
        chat_id: UUID,
        message_id: UUID,
        role: str,
        content: str,
    ) -> Any: ...

    def recent_messages(
        self,
        *,
        access: StudentAccessContext,
        chat_id: UUID,
        limit: int,
    ) -> list[Any]: ...


class SQLAlchemyRavenChatCrud:
    """Concrete two-table facade over the project's ownership-safe repositories.

    A request creates a fresh synchronous SQLAlchemy session for each short
    operation.  It never keeps a DB connection while a model request runs.
    """

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def persist_message(
        self,
        *,
        access: StudentAccessContext,
        chat_id: UUID,
        message_id: UUID,
        role: str,
        content: str,
        **metadata: Any,
    ) -> Any:
        return self._in_transaction(
            lambda session: self._persist_in_session(
                session,
                access=access,
                chat_id=chat_id,
                message_id=message_id,
                role=role,
                content=content,
                **metadata,
            )
        )

    def history_through_message(
        self,
        *,
        access: StudentAccessContext,
        chat_id: UUID,
        message_id: UUID,
        limit: int,
    ) -> list[Any]:
        """Return the latest ordered history ending exactly at ``message_id``."""

        def read(session: Any) -> list[Any]:
            from sqlalchemy import and_, or_, select
            from scr.DB.models.messages import Message

            chat_repository, _ = self._repositories(session)
            chat_repository.get_owned_chat(access=access, chat_id=chat_id)
            target = session.get(Message, message_id)
            if target is None or target.chat_id != chat_id:
                raise RavenPersistenceError("question message is not available in this chat")
            before_or_target = or_(
                Message.timestamp < target.timestamp,
                and_(Message.timestamp == target.timestamp, Message.id <= target.id),
            )
            newest_first = list(
                session.scalars(
                    select(Message)
                    .where(Message.chat_id == chat_id, before_or_target)
                    .order_by(Message.timestamp.desc(), Message.id.desc())
                    .limit(limit)
                )
            )
            return list(reversed(newest_first))

        return self._in_transaction(read)

    def recent_messages(
        self, *, access: StudentAccessContext, chat_id: UUID, limit: int
    ) -> list[Any]:
        return self._in_transaction(
            lambda session: self._repositories(session)[1].recent_messages(
                access=access, chat_id=chat_id, limit=limit
            )
        )

    def existing_message(
        self, *, access: StudentAccessContext, chat_id: UUID, message_id: UUID
    ) -> Any | None:
        def read(session: Any) -> Any | None:
            chat_repository, _ = self._repositories(session)
            chat_repository.get_owned_chat(access=access, chat_id=chat_id)
            from scr.DB.models.messages import Message

            message = session.get(Message, message_id)
            if message is not None and message.chat_id != chat_id:
                # A deterministic ID can never belong to another chat.
                raise RavenPersistenceError("message identifier belongs to another chat")
            return message

        return self._in_transaction(read)

    def ping(self) -> None:
        from sqlalchemy import text

        with self._session_factory() as session:
            session.execute(text("SELECT 1"))

    def verify_schema(self) -> None:
        """Read schema metadata only; readiness never creates or migrates tables."""

        from sqlalchemy import bindparam, inspect, text

        native = _native_persistence_enabled()
        required_schema = _REQUIRED_NATIVE_SCHEMA if native else _REQUIRED_CHAT_SCHEMA
        required_revision = (
            _REQUIRED_NATIVE_SCHEMA_REVISION if native else _REQUIRED_CHAT_SCHEMA_REVISION
        )
        schema_label = "persistence" if native else "chat"

        with self._session_factory() as session:
            # Acquire exactly one connection for this probe.  In particular,
            # inspecting an Engine separately from the Session would check out
            # another connection and add a pool-pre-ping across an SSH tunnel.
            connection = session.connection()
            if connection.dialect.name in {"mysql", "mariadb"}:
                # MariaDB's inspector issues a query for each has_table() and
                # get_columns() invocation.  Read all allowlisted columns at
                # once instead: this is two read-only SQL statements total
                # (metadata plus migration revision) on the same connection.
                column_query = text(
                    "SELECT table_name, column_name "
                    "FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name IN :table_names"
                ).bindparams(bindparam("table_names", expanding=True))
                actual_by_table: dict[str, set[str]] = {
                    table: set() for table in required_schema
                }
                for table_name, column_name in session.execute(
                    column_query, {"table_names": tuple(required_schema)}
                ):
                    if table_name in actual_by_table:
                        actual_by_table[table_name].add(column_name)
                for table, columns in required_schema.items():
                    actual = actual_by_table[table]
                    if not actual:
                        raise RuntimeError(f"required {schema_label} table {table} is missing")
                    if not columns.issubset(actual):
                        raise RuntimeError(f"required {schema_label} columns are missing from {table}")
                revision = session.execute(
                    text("SELECT version_num FROM rag_alembic_version")
                ).scalar_one_or_none()
                if revision != required_revision:
                    raise RuntimeError(f"{schema_label} schema is not at the required migration head")
                return

            # SQLite is used by isolated tests.  Keep its dialect-neutral
            # inspection path, but bind it to this Session's connection so it
            # never opens an additional Engine checkout.
            inspector = inspect(connection)
            for table, columns in required_schema.items():
                if not inspector.has_table(table):
                    raise RuntimeError(f"required {schema_label} table {table} is missing")
                actual = {column["name"] for column in inspector.get_columns(table)}
                if not columns.issubset(actual):
                    raise RuntimeError(f"required {schema_label} columns are missing from {table}")

    def load_memory_context(
        self, *, access: StudentAccessContext, chat_id: UUID, recent_limit: int, through_message_id: UUID
    ):
        from scr.DB.crud.memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).get_context(
                access=access,
                chat_id=chat_id,
                recent_limit=recent_limit,
                through_message_id=through_message_id,
            )
        )

    def load_summary_work(
        self, *, access: StudentAccessContext, chat_id: UUID, recent_limit: int, source_limit: int
    ):
        from scr.DB.crud.memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).summary_work(
                access=access,
                chat_id=chat_id,
                recent_limit=recent_limit,
                source_limit=source_limit,
            )
        )

    def compare_and_set_summary(self, **kwargs: Any) -> bool:
        from scr.DB.crud.memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).compare_and_set_summary(**kwargs)
        )

    def add_approved_memory_fact(self, **kwargs: Any):
        from scr.DB.crud.memory import ChatMemoryRepository

        return self._in_transaction(
            lambda session: ChatMemoryRepository(session).add_approved_fact(**kwargs)
        )

    def delete_memory_fact(self, **kwargs: Any) -> None:
        from scr.DB.crud.memory import ChatMemoryRepository

        self._in_transaction(
            lambda session: ChatMemoryRepository(session).delete_fact(**kwargs)
        )

    def touch_memory_facts(self, **kwargs: Any) -> None:
        from scr.DB.crud.memory import ChatMemoryRepository

        self._in_transaction(
            lambda session: ChatMemoryRepository(session).touch_facts(**kwargs)
        )

    def _in_transaction(self, operation):
        with self._session_factory() as session:
            with session.begin():
                return operation(session)

    @staticmethod
    def _repositories(session: Any) -> tuple[Any, Any]:
        # Lazy imports keep the Raven mapping module importable in environments
        # that intentionally do not install the optional SQLAlchemy store.
        from scr.DB.crud.chat import ChatRepository
        from scr.DB.crud.messages import MessageRepository

        return ChatRepository(session), MessageRepository(session)

    def _persist_in_session(
        self,
        session: Any,
        *,
        access: StudentAccessContext,
        chat_id: UUID,
        message_id: UUID,
        role: str,
        content: str,
        **metadata: Any,
    ) -> Any:
        chat_repository, message_repository = self._repositories(session)
        # Both repositories check ownership.  The first call also creates a
        # deterministic chat within this same transaction when it is absent.
        chat_repository.get_or_create_chat(access=access, chat_id=chat_id)
        return message_repository.persist_message(
            access=access,
            chat_id=chat_id,
            message_id=message_id,
            role=role,
            content=content,
            **metadata,
        )


class RavenPersistenceAdapter:
    """Maps a verified Raven channel/message to the two-table chat store."""

    def __init__(
        self,
        *,
        settings: RavenPersistenceSettings,
        crud: RavenChatCrud,
        ownership_verifier: RavenChannelOwnershipVerifier,
    ) -> None:
        self._settings = settings
        self._crud = crud
        self._ownership_verifier = ownership_verifier

    @property
    def site(self) -> str:
        return self._settings.site

    def chat_id_for_channel(self, channel_id: str) -> UUID:
        """Return the stable chat UUID for a Raven channel in this site."""

        return uuid5(
            self._settings.namespace,
            _canonical_identifier("raven-chat-v1", self.site, _required_text(channel_id, "channel_id")),
        )

    def message_id_for_source(self, channel_id: str, source_message_id: str) -> UUID:
        """Return the stable message UUID for a Raven source message.

        The channel is part of the canonical payload so identical Raven source
        IDs in different channels cannot alias one another.
        """

        return uuid5(
            self._settings.namespace,
            _canonical_identifier(
                "raven-message-v1",
                self.site,
                _required_text(channel_id, "channel_id"),
                _required_text(source_message_id, "source_message_id"),
            ),
        )

    def persist_question(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        source_message_id: str,
        content: str,
    ) -> Any:
        """Persist a Raven user question with a role fixed by this callable."""

        return self.persist_message(
            access=access,
            channel_id=channel_id,
            source_message_id=source_message_id,
            role="user",
            content=content,
        )

    def persist_reply(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        source_message_id: str,
        content: str,
    ) -> Any:
        """Persist a Raven assistant reply with a role fixed by this callable."""

        return self.persist_message(
            access=access,
            channel_id=channel_id,
            source_message_id=source_message_id,
            role="assistant",
            content=content,
        )

    def persist_message(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        source_message_id: str,
        role: str,
        content: str,
    ) -> Any:
        """Persist a role-validated event supplied by trusted Raven server code."""

        channel_id = _required_text(channel_id, "channel_id")
        source_message_id = _required_text(source_message_id, "source_message_id")
        content = _required_text(content, "content")
        self._validate_access(access)
        if role not in ALLOWED_RAVEN_TRANSCRIPT_ROLES:
            raise InvalidRavenTranscript("Raven transcript role must be 'user' or 'assistant'")

        # This potentially external server callback completes before the CRUD
        # port starts its transaction.  It fails closed on false, exceptions,
        # and non-bool results.
        self._require_owned_channel(access=access, channel_id=channel_id)

        return self._crud.persist_message(
            access=access,
            chat_id=self.chat_id_for_channel(channel_id),
            message_id=self.message_id_for_source(channel_id, source_message_id),
            role=role,
            content=content,
        )

    def recent_history(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        limit: int,
    ) -> list[Any]:
        """Read the caller's latest transcript records in chronological order."""

        channel_id = _required_text(channel_id, "channel_id")
        self._validate_access(access)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise InvalidRavenTranscript("history limit must be a positive integer")
        self._require_owned_channel(access=access, channel_id=channel_id)
        return self._crud.recent_messages(
            access=access,
            chat_id=self.chat_id_for_channel(channel_id),
            limit=limit,
        )

    def _require_owned_channel(self, *, access: StudentAccessContext, channel_id: str) -> None:
        try:
            verified = self._ownership_verifier(
                access=access,
                site=self.site,
                channel_id=channel_id,
            )
        except Exception as exc:
            raise RavenOwnershipDenied("Raven channel ownership could not be verified") from exc
        if verified is not True:
            raise RavenOwnershipDenied("Raven channel is not owned by this ERP user")

    @staticmethod
    def _validate_access(access: StudentAccessContext) -> None:
        if not isinstance(access, StudentAccessContext) or not access.user_id.strip():
            raise RavenOwnershipDenied("A trusted ERP student access context is required")


def _canonical_identifier(*parts: str) -> str:
    """Encode UUID5 inputs without delimiter ambiguity or field reordering."""

    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def _required_text(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidRavenTranscript(f"{field} must be a non-empty string")
    return value
