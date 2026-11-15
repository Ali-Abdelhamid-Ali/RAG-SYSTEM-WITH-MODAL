"""Durable proof of one targeted semantic checkpoint sweep."""
from uuid import UUID
from sqlalchemy import CHAR, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class RetirementSemanticReceipt(Base):
    __tablename__ = "rag_retirement_semantic_receipts"
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    version_id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True)
    root_fingerprint: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}
