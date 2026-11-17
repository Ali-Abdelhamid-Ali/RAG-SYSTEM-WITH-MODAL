"""Durable retirement history and per-subject active-operation fence."""
from sqlalchemy import CHAR, Index, String
from sqlalchemy.orm import Mapped, mapped_column
from scr.DB.external_user import ERP_USER_NAME
from .base import Base


class IdentityRetirementOperation(Base):
    __tablename__ = "rag_identity_retirement_operations"
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    site: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    identity_epoch: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    __table_args__ = (Index('ix_retirement_operation_subject_epoch', 'site', 'owner_user_id', 'identity_epoch'),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"})


class IdentityRetirementSubject(Base):
    __tablename__ = "rag_identity_retirement_subjects"
    site: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, primary_key=True)
    active_reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}
