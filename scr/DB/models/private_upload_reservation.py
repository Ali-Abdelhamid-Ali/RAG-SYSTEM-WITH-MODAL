"""Crash-recoverable ownership of a planned private original path."""
from uuid import UUID
from sqlalchemy import CHAR, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from scr.DB.external_user import ERP_USER_NAME
from .base import Base


class PrivateUploadReservation(Base):
    __tablename__ = "rag_private_upload_reservations"
    version_id: Mapped[UUID] = mapped_column(Uuid(), primary_key=True)
    resource_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    site: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    identity_epoch: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(512), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}
