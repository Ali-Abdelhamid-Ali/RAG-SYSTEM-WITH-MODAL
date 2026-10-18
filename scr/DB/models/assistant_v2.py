"""Assistant-v2 metadata-only gates and encrypted result outbox.

All binding columns use binary comparisons; a collation alias is never a grant.
"""
from __future__ import annotations

from sqlalchemy import JSON, BigInteger, CheckConstraint, ForeignKeyConstraint, Index, Integer, LargeBinary, PrimaryKeyConstraint, String, UniqueConstraint
from sqlalchemy.dialects.mysql import BINARY, LONGBLOB, VARCHAR
from sqlalchemy.orm import Mapped, mapped_column

from scr.DB.models.base import UTC_DATETIME, Base


def opaque(length=128):
    return String(length).with_variant(VARCHAR(length, charset="ascii", collation="ascii_bin"), "mysql", "mariadb")


class BindingColumns:
    site: Mapped[str] = mapped_column(opaque(255), primary_key=True)
    job_id: Mapped[str] = mapped_column(opaque())
    source_revision: Mapped[int] = mapped_column(BigInteger)
    owner_pseudonym: Mapped[str] = mapped_column(opaque())
    channel_id: Mapped[str] = mapped_column(opaque())


def binding_fk(name):
    return ForeignKeyConstraint(
        ["site", "job_id", "source_revision", "owner_pseudonym", "channel_id"],
        [f"rag_chat_jobs.{c}" for c in ("v2_site", "wire_job_id", "source_revision", "v2_owner", "v2_channel")], name=name,
    )


class Checkpoint(BindingColumns, Base):
    __tablename__ = "rag_checkpoint_requests"
    checkpoint_id: Mapped[str] = mapped_column(opaque(), primary_key=True)
    job_fence: Mapped[int] = mapped_column(BigInteger)
    stage: Mapped[str] = mapped_column(String(24))
    dependency_hash: Mapped[str] = mapped_column(String(64))
    dependencies_json: Mapped[list] = mapped_column(JSON)
    policy_version: Mapped[str] = mapped_column(opaque())
    state: Mapped[str] = mapped_column(String(24))
    event_id: Mapped[str] = mapped_column(opaque())
    stream_sequence: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[object] = mapped_column(UTC_DATETIME)
    deadline_at: Mapped[object] = mapped_column(UTC_DATETIME)
    decided_at: Mapped[object | None] = mapped_column(UTC_DATETIME, nullable=True)
    refusal_code: Mapped[str | None] = mapped_column(String(40))
    __table_args__ = (
        PrimaryKeyConstraint("site", "checkpoint_id"),
        binding_fk("fk_v2_checkpoint_binding"),
        UniqueConstraint("site", "event_id"),
        UniqueConstraint("site", "owner_pseudonym", "channel_id", "stream_sequence"),
        Index("pending_checkpoint", "site", "state", "deadline_at"),
    )


class Permit(BindingColumns, Base):
    __tablename__ = "rag_stage_permits"
    permit_id: Mapped[str] = mapped_column(opaque(), primary_key=True)
    checkpoint_id: Mapped[str] = mapped_column(opaque())
    job_fence: Mapped[int] = mapped_column(BigInteger)
    stage: Mapped[str] = mapped_column(String(24))
    dependency_hash: Mapped[str] = mapped_column(String(64))
    policy_version: Mapped[str] = mapped_column(opaque())
    consumer: Mapped[str] = mapped_column(String(16))
    issued_at: Mapped[object] = mapped_column(UTC_DATETIME)
    start_before: Mapped[object] = mapped_column(UTC_DATETIME)
    consumed_at: Mapped[object | None] = mapped_column(UTC_DATETIME)
    consumption_id: Mapped[str | None] = mapped_column(opaque())
    __table_args__ = (
        PrimaryKeyConstraint("site", "permit_id"),
        binding_fk("fk_v2_permit_binding"),
        ForeignKeyConstraint(["site", "checkpoint_id"], ["rag_checkpoint_requests.site", "rag_checkpoint_requests.checkpoint_id"]),
        UniqueConstraint("site", "checkpoint_id"),
        CheckConstraint("start_before > issued_at", name="v2_permit_positive_window"),
        Index("permit_expiry", "start_before", "consumed_at"),
    )


class Result(BindingColumns, Base):
    __tablename__ = "rag_result_outbox"
    result_id: Mapped[str] = mapped_column(opaque(), primary_key=True)
    event_id: Mapped[str] = mapped_column(opaque())
    dependency_hash: Mapped[str] = mapped_column(String(64))
    manifest_json: Mapped[dict] = mapped_column(JSON)
    algorithm: Mapped[str] = mapped_column(String(24))
    key_id: Mapped[str] = mapped_column(opaque())
    nonce: Mapped[bytes] = mapped_column(LargeBinary(12).with_variant(BINARY(12), "mysql", "mariadb"))
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary().with_variant(LONGBLOB, "mysql", "mariadb"))
    ciphertext_digest: Mapped[str] = mapped_column(String(64))
    aad_digest: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24))
    stream_sequence: Mapped[int] = mapped_column(BigInteger)
    receipt_event_id: Mapped[str | None] = mapped_column(opaque())
    vault_id: Mapped[str | None] = mapped_column(opaque())
    card_id: Mapped[str | None] = mapped_column(opaque())
    receipt_digest: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[object] = mapped_column(UTC_DATETIME)
    expires_at: Mapped[object] = mapped_column(UTC_DATETIME)
    receipted_at: Mapped[object | None] = mapped_column(UTC_DATETIME)
    next_attempt_at: Mapped[object] = mapped_column(UTC_DATETIME)
    __table_args__ = (
        PrimaryKeyConstraint("site", "result_id"),
        binding_fk("fk_v2_result_binding"),
        UniqueConstraint("site", "event_id"), UniqueConstraint("site", "job_id", "source_revision"),
        UniqueConstraint("site", "key_id", "nonce"),
        CheckConstraint("expires_at > created_at", name="v2_result_positive_ttl"),
        Index("result_poll", "site", "owner_pseudonym", "channel_id", "state", "next_attempt_at"),
        Index("result_expiry", "expires_at"),
    )


class Dependency(Base):
    __tablename__ = "rag_prompt_dependencies"
    site: Mapped[str] = mapped_column(opaque(255), primary_key=True)
    job_id: Mapped[str] = mapped_column(opaque(), primary_key=True)
    source_revision: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    dependency_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    dependency_id: Mapped[str] = mapped_column(opaque(), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))
    digest: Mapped[str] = mapped_column(String(64))
    dependency_version: Mapped[int] = mapped_column(BigInteger)
    resource_kind: Mapped[str | None] = mapped_column(String(16))
    resource_id: Mapped[str | None] = mapped_column(opaque())
    resource_version: Mapped[int | None] = mapped_column(BigInteger)
    owner_pseudonym: Mapped[str | None] = mapped_column(opaque())
    course_id: Mapped[str | None] = mapped_column(opaque())
    lesson_id: Mapped[str | None] = mapped_column(opaque())
    placement_id: Mapped[str | None] = mapped_column(opaque())
    semester_id: Mapped[str | None] = mapped_column(opaque())
    derived_from_json: Mapped[list] = mapped_column(JSON)
    expires_at: Mapped[object] = mapped_column(UTC_DATETIME)
    __table_args__ = (
        UniqueConstraint("site", "job_id", "source_revision", "dependency_hash", "ordinal"),
        CheckConstraint("resource_kind <> 'academic' OR (resource_id IS NOT NULL AND resource_version IS NOT NULL AND course_id IS NOT NULL AND lesson_id IS NOT NULL AND placement_id IS NOT NULL AND semester_id IS NOT NULL)", name="v2_dependency_academic_tuple"),
        CheckConstraint("resource_kind <> 'private' OR (resource_id IS NOT NULL AND resource_version IS NOT NULL AND owner_pseudonym IS NOT NULL)", name="v2_dependency_private_tuple"),
        Index("dependency_resource", "site", "resource_id", "resource_version"), Index("dependency_expiry", "expires_at"),
    )


class DerivativeText(Base):
    """WP4 encrypted text store; no chunk text in vector payloads."""
    __tablename__ = "rag_derivative_texts"
    site: Mapped[str] = mapped_column(opaque(255), primary_key=True)
    dependency_id: Mapped[str] = mapped_column(opaque(), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    resource_json: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    generation: Mapped[int] = mapped_column(BigInteger)
    key_id: Mapped[str] = mapped_column(opaque())
    nonce: Mapped[bytes] = mapped_column(LargeBinary(12).with_variant(BINARY(12), "mysql", "mariadb"))
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary().with_variant(LONGBLOB, "mysql", "mariadb"))
    created_at: Mapped[object] = mapped_column(UTC_DATETIME)
    expires_at: Mapped[object] = mapped_column(UTC_DATETIME)
    state: Mapped[str] = mapped_column(String(24))
    __table_args__ = (UniqueConstraint("site", "key_id", "nonce"), Index("text_expiry", "expires_at"))


class TombstoneRow(Base):
    """Monotonic authoritative deletion fence; never removed by derivative TTL."""
    __tablename__ = "rag_library_tombstones"
    site: Mapped[str] = mapped_column(opaque(255), primary_key=True)
    resource_id: Mapped[str] = mapped_column(opaque(), primary_key=True)
    resource_version: Mapped[int] = mapped_column(BigInteger)
    catalog_version: Mapped[int] = mapped_column(BigInteger)
    generation: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str] = mapped_column(String(24))
    occurred_at: Mapped[object] = mapped_column(UTC_DATETIME)
    drained_at: Mapped[object | None] = mapped_column(UTC_DATETIME)
    purged_at: Mapped[object | None] = mapped_column(UTC_DATETIME)
    journal_digest: Mapped[str] = mapped_column(String(64))
