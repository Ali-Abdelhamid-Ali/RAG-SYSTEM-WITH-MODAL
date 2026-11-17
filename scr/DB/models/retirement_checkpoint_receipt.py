"""Durable evidence that one owned checkpoint scope was swept."""
from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class RetirementCheckpointReceipt(Base):
    __tablename__ = "rag_retirement_checkpoint_receipts"
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    prefix: Mapped[str] = mapped_column(String(78), primary_key=True)
    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}
