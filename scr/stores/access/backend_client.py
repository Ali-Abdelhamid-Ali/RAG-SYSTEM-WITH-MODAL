"""Ports supplied by the authenticated parent FastAPI application.

This package deliberately does not implement authentication, relational storage,
or a durable queue.  The host application provides these ports through
``app.state`` and places trusted identity/chat context on ``request.state``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID


@dataclass(frozen=True)
class StudentAccessContext:
    """Identity and enrolments verified by the parent application's auth layer."""

    user_id: str
    role: str
    course_offering_ids: tuple[str, ...]

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@dataclass(frozen=True)
class ChatMessage:
    role: str
    content: str


@dataclass(frozen=True)
class ChatContext:
    """A bounded, ownership-checked chat context supplied by the parent app.

    ``question_message_id`` is optional because generic RAG hosts can operate
    without the chat persistence layer. When supplied, it must be the parent-
    verified UUID of the already-persisted user message that triggered this
    request; only then may retrieval telemetry link selected sources to it.
    """

    chat_id: str
    history: tuple[ChatMessage, ...] = ()
    summary: str | None = None
    preferences: dict[str, Any] = field(default_factory=dict)
    question_message_id: UUID | None = None


@dataclass(frozen=True)
class CatalogFile:
    file_id: str
    filename: str
    token_count: int
    storage_mode: str
    created_at: str
    status: str
    extracted_text: str | None = None
    extracted_text_reference: str | None = None
    source_size_bytes: int | None = None
    content_type: str | None = None
    origin_chat_id: str | None = None


@dataclass(frozen=True)
class CatalogResource:
    resource_id: str
    resource_type: str
    title: str
    course_offering_id: str
    published: bool
    status: str
    created_at: str
    exam_id: str | None = None


@dataclass(frozen=True)
class IngestionJob:
    job_id: str
    status: str
    subject_id: str
    subject_type: str
    error_code: str | None = None


class FileCatalog(Protocol):
    """Persistent private-file catalog implemented by the parent data layer."""

    def create_pending_private_file(
        self, *, access: StudentAccessContext, record: dict[str, Any]
    ) -> CatalogFile | dict[str, Any]: ...

    def store_private_source(
        self,
        *,
        access: StudentAccessContext,
        file_id: str,
        content: bytes | None = None,
        content_type: str | None = None,
        url: str | None = None,
    ) -> str | None: ...

    def load_private_source(
        self, *, access: StudentAccessContext, file_id: str
    ) -> dict[str, Any]: ...

    def store_private_extracted_text(
        self, *, access: StudentAccessContext, file_id: str, text: str
    ) -> str: ...

    def load_private_extracted_text(
        self, *, access: StudentAccessContext, file_id: str
    ) -> str: ...

    def list_my_files(
        self, *, access: StudentAccessContext, cursor: str | None, limit: int
    ) -> dict[str, Any]: ...

    def resolve_private_files(
        self, *, access: StudentAccessContext, file_ids: list[str]
    ) -> list[CatalogFile]: ...

    def delete_private_file(
        self, *, access: StudentAccessContext, file_id: str
    ) -> CatalogFile | dict[str, Any]: ...

    def set_private_file_status(
        self,
        *,
        access: StudentAccessContext,
        file_id: str,
        status: str,
        error_code: str | None = None,
        updates: dict[str, Any] | None = None,
    ) -> CatalogFile | dict[str, Any]: ...


class ResourceCatalog(Protocol):
    """Persistent catalog for admin-managed course resources and exams."""

    def create_pending_resource(
        self, *, access: StudentAccessContext, record: dict[str, Any]
    ) -> CatalogResource | dict[str, Any]: ...

    def store_resource_source(
        self,
        *,
        access: StudentAccessContext,
        resource_id: str,
        content: bytes,
        content_type: str | None,
    ) -> str | None: ...

    def load_resource_source(
        self, *, access: StudentAccessContext, resource_id: str
    ) -> dict[str, Any]: ...

    def set_resource_publication(
        self, *, access: StudentAccessContext, resource_id: str, published: bool
    ) -> CatalogResource | dict[str, Any]: ...

    def delete_resource(
        self, *, access: StudentAccessContext, resource_id: str
    ) -> CatalogResource | dict[str, Any]: ...

    def get_resource(
        self, *, access: StudentAccessContext, resource_id: str
    ) -> CatalogResource | dict[str, Any]: ...

    def set_resource_status(
        self,
        *,
        access: StudentAccessContext,
        resource_id: str,
        status: str,
        error_code: str | None = None,
        updates: dict[str, Any] | None = None,
    ) -> CatalogResource | dict[str, Any]: ...


class IngestionJobQueue(Protocol):
    """Durable queue owned by the parent application.

    Queue payloads contain only IDs and metadata. Source bytes/URLs are stored
    through the catalog ports and loaded by the worker, so a queue never becomes
    a second unbounded file store.
    """

    def submit(self, *, job_id: str, payload: dict[str, Any]) -> IngestionJob | dict[str, Any]: ...

    def get(self, *, job_id: str, access: StudentAccessContext) -> IngestionJob | dict[str, Any]: ...

    def retry(
        self, *, job_id: str, access: StudentAccessContext
    ) -> IngestionJob | dict[str, Any]: ...
