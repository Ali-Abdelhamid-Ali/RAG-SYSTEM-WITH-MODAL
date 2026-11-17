"""Temporary durable deadline for bounded positive-cache expiry."""
from datetime import datetime
from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base, UTC_DATETIME


class RetirementCacheDrain(Base):
    __tablename__ = "rag_retirement_cache_drains"
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    revoked_at: Mapped[datetime] = mapped_column(UTC_DATETIME, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    not_before: Mapped[datetime | None] = mapped_column(UTC_DATETIME, nullable=True)
    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}
