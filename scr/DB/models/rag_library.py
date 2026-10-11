"""RAG-owned durable academic and private-library records."""
from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import Mapped, mapped_column

from ..external_user import ERP_USER_NAME
from .base import Base, UTC_DATETIME, utc_now, utc_timestamp


class RagLibraryNode(Base):
    __tablename__ = "rag_library_nodes"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_system: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str] = mapped_column(String(255), nullable=False)
    source_context: Mapped[str] = mapped_column(String(255), nullable=False, default="", server_default=text("''"))
    local_alias: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    display_title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    parent_id: Mapped[UUID | None] = mapped_column(ForeignKey("rag_library_nodes.id", ondelete="RESTRICT"), nullable=True)
    course_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    course_source_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    study_level: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    semester_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    imported_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())

    __table_args__ = (
        UniqueConstraint("source_system", "source_id", "source_context", name="uq_rag_library_nodes_source"),
        Index("ix_rag_library_nodes_course", "course_ref", "kind", "id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )


class RagLibraryResource(Base):
    __tablename__ = "rag_library_resources"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_user_id: Mapped[str | None] = mapped_column(ERP_USER_NAME, nullable=True)
    course_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    chapter_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    active_version_id: Mapped[UUID | None] = mapped_column(nullable=True)
    publication_state: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", server_default=text("'draft'"))
    created_by_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())
    updated_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, onupdate=utc_now, server_default=utc_timestamp())

    __table_args__ = (
        Index("ix_rag_library_resources_scope_course", "scope", "course_ref", "id"),
        Index("ix_rag_library_resources_owner", "owner_user_id", "created_at", "id"),
        UniqueConstraint("created_by_user_id", "scope", "idempotency_key", name="uq_rag_library_resources_idempotency"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )


class RagLibraryVersion(Base):
    __tablename__ = "rag_library_versions"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    resource_id: Mapped[UUID] = mapped_column(ForeignKey("rag_library_resources.id", ondelete="CASCADE"), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer(), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="staged", server_default=text("'staged'"))
    extracted_text: Mapped[str | None] = mapped_column(Text().with_variant(LONGTEXT(), "mysql"), nullable=True)
    text_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    original_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    original_relative_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_media_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="file", server_default=text("'file'"))
    source_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Replacement requests have their own durable idempotency scope.  The
    # resource request digest describes only the initial resource creation.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    extraction_manifest: Mapped[str | None] = mapped_column(Text().with_variant(LONGTEXT(), "mysql"), nullable=True)
    # A version is indexed against one server-owned physical profile.  This
    # is never a browser collection name and lets a hybrid reindex coexist
    # with the active dense version until it is independently verified.
    index_profile: Mapped[str] = mapped_column(String(16), nullable=False, default="dense-v1", server_default=text("'dense-v1'"))
    original_retention: Mapped[str] = mapped_column(String(24), nullable=False)
    indexed_text_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    index_verified_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    original_deleted_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    created_by_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    approved_by_user_id: Mapped[str | None] = mapped_column(ERP_USER_NAME, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())

    __table_args__ = (
        UniqueConstraint("resource_id", "version_number", name="uq_rag_library_versions_resource_number"),
        UniqueConstraint("resource_id", "idempotency_key", name="uq_rag_library_versions_idempotency"),
        Index("ix_rag_library_versions_resource_digest", "resource_id", "text_digest"),
        Index("ix_rag_library_versions_resource_state", "resource_id", "state", "version_number"),
        # Replaces the index MariaDB created implicitly for the dropped
        # ``tabUser`` foreign key. The identity retention sweep
        # (``scr.DB.migration.purge_retired_identity``) scans by this
        # column, so losing the index would turn it into a table scan.
        Index("ix_rag_library_versions_created_by", "created_by_user_id"),
        Index("ix_rag_library_versions_approved_by", "approved_by_user_id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )


class RagLibraryJob(Base):
    __tablename__ = "rag_library_jobs"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    job_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    resource_id: Mapped[UUID] = mapped_column(ForeignKey("rag_library_resources.id", ondelete="CASCADE"), nullable=False)
    version_id: Mapped[UUID] = mapped_column(ForeignKey("rag_library_versions.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default=text("'pending'"))
    attempts: Mapped[int] = mapped_column(Integer(), nullable=False, default=0, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer(), nullable=False, default=3, server_default=text("3"))
    lease_fence: Mapped[int] = mapped_column(Integer(), nullable=False, default=0, server_default=text("0"))
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    available_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())
    failure_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    traceparent: Mapped[str | None] = mapped_column(String(55), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())
    completed_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)

    __table_args__ = (
        Index("ix_rag_library_jobs_claim", "state", "available_at", "created_at", "id"),
        Index("ix_rag_library_jobs_version", "version_id", "kind", "state"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )


class RagLibraryAudit(Base):
    __tablename__ = "rag_library_audit"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    resource_id: Mapped[UUID | None] = mapped_column(ForeignKey("rag_library_resources.id", ondelete="SET NULL"), nullable=True)
    version_id: Mapped[UUID | None] = mapped_column(ForeignKey("rag_library_versions.id", ondelete="SET NULL"), nullable=True)
    node_id: Mapped[UUID | None] = mapped_column(ForeignKey("rag_library_nodes.id", ondelete="SET NULL"), nullable=True)
    actor_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    action: Mapped[str] = mapped_column(String(48), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())

    __table_args__ = (
        Index("ix_rag_library_audit_resource", "resource_id", "occurred_at", "id"),
        # Replaces the index MariaDB created implicitly for the dropped
        # ``tabUser`` foreign key. The identity retention sweep
        # (``scr.DB.migration.purge_retired_identity``) scans by this
        # column, so losing the index would turn it into a table scan.
        Index("ix_rag_library_audit_actor", "actor_user_id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )


class RagLibrarySearchLease(Base):
    __tablename__ = "rag_library_search_leases"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    resource_id: Mapped[UUID] = mapped_column(ForeignKey("rag_library_resources.id", ondelete="CASCADE"), nullable=False)
    version_id: Mapped[UUID] = mapped_column(ForeignKey("rag_library_versions.id", ondelete="CASCADE"), nullable=False)
    holder: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())

    __table_args__ = (
        UniqueConstraint("version_id", "holder", name="uq_rag_library_search_leases_version_holder"),
        Index("ix_rag_library_search_leases_expiry", "version_id", "expires_at", "id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )
