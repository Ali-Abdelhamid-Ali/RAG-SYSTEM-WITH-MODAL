"""Retirement trace snapshots and scoped provider-cleanup evidence."""
from sqlalchemy import CHAR, String, Text
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class RetirementTraceInventory(Base):
    __tablename__ = 'rag_retirement_trace_inventory'
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    snapshot_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    snapshot_json: Mapped[str] = mapped_column(Text().with_variant(LONGTEXT(), 'mysql'), nullable=False)
    __table_args__ = {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_unicode_ci'}


class RetirementTraceReceipt(Base):
    __tablename__ = 'rag_retirement_trace_receipts'
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    root_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_fingerprint: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    snapshot_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    phase: Mapped[str] = mapped_column(String(16), nullable=False)
    plan_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    plan_json: Mapped[str] = mapped_column(Text().with_variant(LONGTEXT(), 'mysql'), nullable=False)
    __table_args__ = {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_unicode_ci'}


class RetirementTraceScopeReceipt(Base):
    __tablename__ = 'rag_retirement_trace_scope_receipts'
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    snapshot_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    project_fingerprint: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    roots_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    __table_args__ = {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_unicode_ci'}


class RetirementTraceProviderInventory(Base):
    __tablename__ = 'rag_retirement_trace_provider_inventory'
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    snapshot_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project_fingerprint: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    roots_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    roots_json: Mapped[str] = mapped_column(Text().with_variant(LONGTEXT(), 'mysql'), nullable=False)
    __table_args__ = {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_unicode_ci'}
