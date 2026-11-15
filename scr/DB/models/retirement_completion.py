"""Minimal readiness/terminal evidence without a retained raw account identifier."""
from datetime import datetime
from sqlalchemy import CHAR, CheckConstraint, String
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base, UTC_DATETIME


class RetirementCompletion(Base):
    __tablename__ = 'rag_retirement_completions'
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    site: Mapped[str] = mapped_column(String(255), nullable=False)
    epoch_digest: Mapped[str] = mapped_column(CHAR(64), nullable=False, unique=True)
    binding_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    proofs_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    ready_digest: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    college_completion_digest: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    request_sha256: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    trace_scope_digest: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    ready_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    __table_args__ = (
        CheckConstraint("(state='ready' AND college_completion_digest IS NULL AND request_sha256 IS NULL "
                        "AND completed_at IS NULL AND trace_scope_digest IS NULL) OR "
                        "(state='finalizing' AND college_completion_digest IS NOT NULL AND request_sha256 IS NOT NULL "
                        "AND trace_scope_digest IS NOT NULL AND completed_at IS NULL) OR "
                        "(state='complete' AND college_completion_digest IS NOT NULL "
                        "AND request_sha256 IS NOT NULL AND completed_at IS NOT NULL AND trace_scope_digest IS NULL)",
                        name='ck_retirement_completion_phase'),
        {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_unicode_ci'},
    )
