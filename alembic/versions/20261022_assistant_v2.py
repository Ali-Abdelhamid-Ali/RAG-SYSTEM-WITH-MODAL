"""One-way assistant v2 gates, encrypted derivatives, reversible v1 retirement."""

import sqlalchemy as sa
from sqlalchemy import JSON, BigInteger, CheckConstraint, ForeignKeyConstraint, Index, Integer, LargeBinary, PrimaryKeyConstraint, String, UniqueConstraint
from sqlalchemy.dialects.mysql import BINARY, DATETIME, LONGBLOB, VARCHAR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from alembic import op

revision = "20261022_assistant_v2"
down_revision = "20261021_native_feedback_cursor"
branch_labels = None
depends_on = None

class Base(DeclarativeBase):
    pass

UTC_DATETIME = sa.DateTime().with_variant(DATETIME(fsp=6), "mysql", "mariadb")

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



class EncryptedChunkRow(Base):
    __tablename__ = "rag_encrypted_chunks"
    tenant: Mapped[str] = mapped_column(opaque(255), primary_key=True)
    chunk_id: Mapped[str] = mapped_column(opaque(), primary_key=True)
    tuple_tag: Mapped[str] = mapped_column(String(64))
    chunk_index: Mapped[int] = mapped_column(Integer)
    chunk_digest: Mapped[str] = mapped_column(String(64))
    key_id: Mapped[str] = mapped_column(opaque())
    nonce: Mapped[bytes] = mapped_column(LargeBinary(12).with_variant(BINARY(12), "mysql", "mariadb"))
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary().with_variant(LONGBLOB, "mysql", "mariadb"))
    created_at_ms: Mapped[int] = mapped_column(BigInteger)
    expires_at_ms: Mapped[int] = mapped_column(BigInteger)
    __table_args__ = (UniqueConstraint("tenant", "key_id", "nonce"), Index("chunk_tuple", "tenant", "tuple_tag"),
        Index("chunk_expiry", "expires_at_ms"), CheckConstraint("chunk_index >= 0", name="chunk_index_nonnegative"),
        CheckConstraint("expires_at_ms > created_at_ms AND expires_at_ms-created_at_ms <= 2592000000", name="chunk_retention"))


class TupleCatalogRow(Base):
    """Immutable tuple plus monotonic generation; serializes producers and pause."""
    __tablename__ = "rag_tuple_catalog"
    site: Mapped[str] = mapped_column(opaque(255), primary_key=True)
    tuple_tag: Mapped[str] = mapped_column(String(64), primary_key=True)
    resource_json: Mapped[dict] = mapped_column(JSON)
    generation: Mapped[int] = mapped_column(BigInteger)
    catalog_version: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(24))
    fence: Mapped[str | None] = mapped_column(opaque())


class WriterSlotRow(Base):
    __tablename__ = "rag_writer_slots"
    token: Mapped[str] = mapped_column(opaque(), primary_key=True)
    site: Mapped[str] = mapped_column(opaque(255))
    scope_json: Mapped[dict] = mapped_column(JSON)
    generation: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[object] = mapped_column(UTC_DATETIME)
    __table_args__ = (Index("writer_drain", "site", "state"),)


JOB_COLUMNS = (
    ("record_kind", sa.String(16)), ("v2_site", opaque(255)), ("v2_owner", opaque()), ("v2_channel", opaque()),
    ("wire_job_id", opaque()), ("purpose", sa.String(24)), ("event_id", sa.String(128)), ("idempotency_key", sa.String(64)),
    ("payload_digest", sa.String(64)), ("ack_json", sa.JSON()), ("envelope_json", sa.JSON()),
    ("stream_sequence", sa.BigInteger()), ("stream_generation", sa.String(64)), ("deadline_at", UTC_DATETIME), ("expires_at", UTC_DATETIME),
)
LIBRARY_COLUMNS = (
    ("v2_site", opaque(255)), ("v2_upload_id", opaque(128)), ("v2_resource_id", opaque(128)),
    ("v2_catalog_json", sa.JSON()), ("v2_part_no", sa.Integer()), ("v2_catalog_version", sa.BigInteger()),
    ("v2_generation", sa.BigInteger()), ("v2_digest", sa.String(64)), ("v2_bytes", sa.LargeBinary().with_variant(LONGBLOB, "mysql", "mariadb")),
    ("v2_key_id", opaque(128)), ("v2_nonce", sa.LargeBinary(12).with_variant(BINARY(12), "mysql", "mariadb")), ("v2_expires_at", UTC_DATETIME),
)
RETIRED = ("message_feedback", "retrieval_results", "rag_student_feedback_events", "rag_student_feedback_gate", "user_memory_facts",
           "rag_browser_auth_access", "rag_browser_auth_refresh", "rag_browser_auth_families", "rag_browser_auth_identities",
           "rag_browser_auth_transactions", "rag_browser_auth_gate")
NEW_TABLES = ("rag_checkpoint_requests", "rag_stage_permits", "rag_result_outbox", "rag_prompt_dependencies", "rag_derivative_texts", "rag_library_tombstones", "rag_encrypted_chunks", "rag_tuple_catalog", "rag_writer_slots")


def upgrade():
    bind = op.get_bind()
    op.alter_column("rag_chat_jobs", "source_revision", existing_type=sa.Integer(), type_=sa.BigInteger(), existing_nullable=False)
    for name, type_ in JOB_COLUMNS:
        op.add_column("rag_chat_jobs", sa.Column(name, type_, nullable=True))
    op.create_unique_constraint("uq_v2_job_binding", "rag_chat_jobs", ["v2_site", "wire_job_id", "source_revision", "v2_owner", "v2_channel"])
    op.create_unique_constraint("uq_v2_wire_job", "rag_chat_jobs", ["v2_site", "wire_job_id"])
    op.create_unique_constraint("uq_v2_event_key", "rag_chat_jobs", ["v2_site", "purpose", "idempotency_key"])
    op.create_unique_constraint("uq_v2_event_id", "rag_chat_jobs", ["v2_site", "purpose", "event_id"])
    op.create_index("ix_v2_job_retention", "rag_chat_jobs", ["expires_at"])
    for name, type_ in LIBRARY_COLUMNS:
        op.add_column("rag_library_jobs", sa.Column(name, type_, nullable=True))
    op.drop_constraint("ck_rag_library_jobs_lms_sync_target", "rag_library_jobs", type_="check")
    op.create_check_constraint("ck_rag_library_jobs_lms_sync_target", "rag_library_jobs", "(kind IN ('v2-catalog','v2-part','lms_sync') AND resource_id IS NULL AND version_id IS NULL) OR (kind NOT IN ('v2-catalog','v2-part','lms_sync') AND resource_id IS NOT NULL AND version_id IS NOT NULL AND lms_sync_targets IS NULL)")
    op.create_unique_constraint("uq_v2_staging_nonce", "rag_library_jobs", ["v2_site", "v2_key_id", "v2_nonce"])
    # Only known binding columns are needed to resolve composite foreign keys.
    sa.Table("rag_chat_jobs", Base.metadata,
             sa.Column("v2_site", opaque(255)), sa.Column("wire_job_id", opaque()),
             sa.Column("source_revision", sa.BigInteger()), sa.Column("v2_owner", opaque()), sa.Column("v2_channel", opaque()),
             extend_existing=True)
    for name in NEW_TABLES:
        Base.metadata.tables[name].create(bind=bind)
    op.create_check_constraint("v2_permit_max_window", "rag_stage_permits", "TIMESTAMPDIFF(MICROSECOND, issued_at, start_before) <= 1000000")
    op.create_check_constraint("v2_result_max_ttl", "rag_result_outbox", "TIMESTAMPDIFF(MICROSECOND, created_at, expires_at) <= 2592000000000")
    tables = set(sa.inspect(bind).get_table_names())
    for name in RETIRED:
        if name in tables:
            op.rename_table(name, "retired_v1_" + name)
    # Existing work cannot be resumed with stale v1 authorization or callbacks.
    op.execute(sa.text("UPDATE rag_chat_jobs SET state='cancelled', lease_fence=lease_fence+1, expires_at=DATE_ADD(accepted_at, INTERVAL 30 DAY) WHERE record_kind IS NULL"))


def downgrade():
    bind = op.get_bind()
    # Operational cutover is explicit. Downgrade refuses while new jobs or
    # encrypted outbox deliveries remain, instead of discarding an answer.
    count = bind.execute(sa.text("SELECT COUNT(*) FROM rag_chat_jobs WHERE record_kind='job' AND state NOT IN ('delivered','failed','cancelled','expired')")).scalar_one()
    if count:
        raise RuntimeError("assistant_v2_work_remains")
    overflow = bind.execute(sa.text("SELECT COUNT(*) FROM rag_chat_jobs WHERE source_revision > 2147483647 OR source_revision < -2147483648")).scalar_one()
    if overflow:
        raise RuntimeError("assistant_v2_revision_overflow")
    tables = set(sa.inspect(bind).get_table_names())
    for name in reversed(RETIRED):
        if "retired_v1_" + name in tables:
            op.rename_table("retired_v1_" + name, name)
    for name in reversed(NEW_TABLES):
        op.drop_table(name)
    for constraint in ("uq_v2_event_id", "uq_v2_event_key", "uq_v2_wire_job", "uq_v2_job_binding"):
        op.drop_constraint(constraint, "rag_chat_jobs", type_="unique")
    op.drop_index("ix_v2_job_retention", table_name="rag_chat_jobs")
    bind.execute(sa.text("DELETE FROM rag_library_jobs WHERE kind IN ('v2-catalog','v2-part')"))
    op.drop_constraint("uq_v2_staging_nonce", "rag_library_jobs", type_="unique")
    op.drop_constraint("ck_rag_library_jobs_lms_sync_target", "rag_library_jobs", type_="check")
    op.create_check_constraint("ck_rag_library_jobs_lms_sync_target", "rag_library_jobs", "(kind = 'lms_sync' AND resource_id IS NULL AND version_id IS NULL) OR (kind <> 'lms_sync' AND resource_id IS NOT NULL AND version_id IS NOT NULL AND lms_sync_targets IS NULL)")
    for name, _ in reversed(LIBRARY_COLUMNS):
        op.drop_column("rag_library_jobs", name)
    op.alter_column("rag_chat_jobs", "source_revision", existing_type=sa.BigInteger(), type_=sa.Integer(), existing_nullable=False)
    for name, _ in reversed(JOB_COLUMNS):
        op.drop_column("rag_chat_jobs", name)
