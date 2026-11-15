"""Retained Raven references, pending proven channel classification and removal."""
from sqlalchemy import CHAR, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class RetirementRavenManifest(Base):
    __tablename__ = 'rag_retirement_raven_manifest'
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    site: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    identity_epoch: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(255), nullable=False)
    question_message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    raven_reply_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    __table_args__ = {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_unicode_ci'}


class RetirementRavenReceipt(Base):
    __tablename__ = 'rag_retirement_raven_receipts'
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    manifest_digest: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    signed_ack: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_unicode_ci'}
