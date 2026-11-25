"""RAG-owned durable academic and private-library records."""
from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CHAR, CheckConstraint, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import Mapped, mapped_column

from ..external_user import ERP_USER_NAME
from .base import Base, UTC_DATETIME, utc_now, utc_timestamp


# The LMS component a public resource carries (``20261017_library_lms_content``).
# One closed vocabulary, mirrored by the database CHECK and by
# ``scr.stores.library.contracts.LMS_RESOURCE_COMPONENTS``.
LMS_RESOURCE_COMPONENTS = ("notes", "slides", "document", "video_transcript")
# A library job targets one resource version, except the LMS sync job
# (``20261019_library_lms_sync_job``), which targets none and alone may carry
# a sync scope.  Mirrored verbatim by that revision's CHECK.
LMS_SYNC_JOB_TARGET_PREDICATE = (
    "(kind = 'lms_sync' AND resource_id IS NULL AND version_id IS NULL)"
    " OR (kind <> 'lms_sync' AND resource_id IS NOT NULL AND version_id IS NOT NULL"
    " AND lms_sync_targets IS NULL)"
)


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
    # LMS catalogue facts (``20261017_library_lms_content``).  ``lms_course_ref``
    # is the one stable key per LMS Course (decision ق7): content binds to it
    # once, whichever programmes list the course.  ``sort_order`` is the
    # node's position among its siblings in the LMS; ``source_modified`` and
    # ``source_digest`` let a sync tell a changed catalogue row from an
    # unchanged one without fetching its content.  All four are NULL for
    # nodes that were not imported from the LMS.
    sort_order: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    source_modified: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    source_digest: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    lms_course_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    imported_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())

    __table_args__ = (
        UniqueConstraint("source_system", "source_id", "source_context", name="uq_rag_library_nodes_source"),
        Index("ix_rag_library_nodes_course", "course_ref", "kind", "id"),
        Index("ix_rag_library_nodes_lms_course", "lms_course_ref", "kind", "id"),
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
    # LMS content (``20261017_library_lms_content``); NULL for uploaded files.
    # ``lms_source_key`` names the one LMS field the resource mirrors
    # (``Course Lesson:<name>:body`` or ``File:<name>``) and is UNIQUE, so a
    # re-sync lands on the same resource and stages a new version of it.
    component: Mapped[str | None] = mapped_column(String(24), nullable=True)
    lesson_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    lms_source_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_digest: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    source_modified: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    # B3 (``20261109_private_content_key``): a private file's content identity,
    # ``sha256(owner|course|original digest)``; UNIQUE, so the same file staged
    # again under another key resolves to this resource.  Cleared when the
    # resource is withdrawn, so a re-upload after a delete starts afresh.
    private_content_key: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    # B10 (``20261109_owner_epoch``): which account of ``owner_user_id`` owns a
    # private file (``contracts.identity_epoch_digest`` of its creation time);
    # every private read requires it to match.  NULL until backfilled.
    owner_identity_epoch: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    retitle_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_by_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())
    updated_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, onupdate=utc_now, server_default=utc_timestamp())

    __table_args__ = (
        UniqueConstraint("private_content_key", name="uq_rag_library_resources_private_content"),
        Index("ix_rag_library_resources_scope_course", "scope", "course_ref", "id"),
        Index("ix_rag_library_resources_owner", "owner_user_id", "created_at", "id"),
        UniqueConstraint("created_by_user_id", "scope", "idempotency_key", name="uq_rag_library_resources_idempotency"),
        UniqueConstraint("lms_source_key", name="uq_rag_library_resources_lms_source_key"),
        Index("ix_rag_library_resources_lesson", "lesson_ref", "id"),
        CheckConstraint(
            "component IS NULL OR component IN ('notes', 'slides', 'document', 'video_transcript')",
            name="ck_rag_library_resources_component",
        ),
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
    reindex_source_id: Mapped[UUID | None] = mapped_column(nullable=True)
    source_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_media_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="file", server_default=text("'file'"))
    source_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Replacement requests have their own durable idempotency scope.  The
    # resource request digest describes only the initial resource creation.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    extraction_manifest: Mapped[str | None] = mapped_column(Text().with_variant(LONGTEXT(), "mysql"), nullable=True)
    # A version is indexed against one server-owned physical profile, never a
    # browser collection name.  ``hybrid-v1`` is the only writable profile
    # since release track D1; ``dense-v1`` remains readable on historical rows
    # (and stays the database's server default, which only a migration moves).
    index_profile: Mapped[str] = mapped_column(String(16), nullable=False, default="hybrid-v1", server_default=text("'dense-v1'"))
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
        Index("ix_l4_library_original_path", "original_relative_path"),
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
    # NULL only for an ``lms_sync`` job (M13 T12, ``20261019_library_lms_sync_job``):
    # the LMS sync targets no resource version.  ``ck_rag_library_jobs_lms_sync_target``.
    resource_id: Mapped[UUID | None] = mapped_column(ForeignKey("rag_library_resources.id", ondelete="CASCADE"), nullable=True)
    version_id: Mapped[UUID | None] = mapped_column(ForeignKey("rag_library_versions.id", ondelete="CASCADE"), nullable=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default=text("'pending'"))
    # An ``lms_sync`` job's scope: NULL = the whole catalogue, otherwise one
    # canonical JSON object of LMS document names to re-read.  Never content.
    lms_sync_targets: Mapped[str | None] = mapped_column(Text(), nullable=True)
    # An ``lms_sync`` job's operator switches (``20261109_library_lms_sync_options``):
    # NULL = all off, otherwise canonical JSON of ``LmsSyncOptions`` (flags only).
    lms_sync_options: Mapped[str | None] = mapped_column(Text(), nullable=True)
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
        CheckConstraint(LMS_SYNC_JOB_TARGET_PREDICATE, name="ck_rag_library_jobs_lms_sync_target"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )


class RagLibraryResourceKeyAlias(Base):
    """Another idempotency key that staged a private resource's same content (B3).

    ``StudentFiles.state_by_key`` finds the resource through either key.  The
    owner is the resource's: an alias carries no identity of its own, and it
    goes with its resource (``ON DELETE CASCADE``).
    """

    __tablename__ = "rag_library_resource_key_aliases"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    resource_id: Mapped[UUID] = mapped_column(ForeignKey("rag_library_resources.id", ondelete="CASCADE"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False, default=utc_now, server_default=utc_timestamp())

    __table_args__ = (
        UniqueConstraint("resource_id", "idempotency_key", name="uq_rag_library_resource_key_aliases"),
        Index("ix_rag_library_resource_key_aliases_key", "idempotency_key", "resource_id"),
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
        # B1 (``20261109_lease_holder``): one request's leases
        # are released by holder in one statement.
        Index("ix_rag_library_search_leases_holder", "holder", "id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )
