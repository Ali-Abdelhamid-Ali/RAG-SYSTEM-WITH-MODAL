"""Assistant-v2 encrypted library metadata and durable writer fences.

All binding columns use binary comparisons; a collation alias is never a grant.
"""
from __future__ import annotations

from sqlalchemy import JSON, BigInteger, CheckConstraint, Index, Integer, LargeBinary, String, UniqueConstraint
from sqlalchemy.dialects.mysql import BINARY, LONGBLOB, VARCHAR
from sqlalchemy.orm import Mapped, mapped_column

from scr.DB.models.base import UTC_DATETIME, Base


def opaque(length=128):
    return String(length).with_variant(VARCHAR(length, charset="ascii", collation="ascii_bin"), "mysql", "mariadb")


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
