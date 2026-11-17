"""Durable owner attribution for new native checkpoint scopes."""
from sqlalchemy import CHAR, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from scr.DB.external_user import ERP_USER_NAME
from .base import Base


class CheckpointOwnership(Base):
    __tablename__ = "rag_checkpoint_ownership"

    # Prefix includes a hash of the verified owner, site, and channel. Its
    # stable primary key makes registering the same scope idempotent.
    prefix: Mapped[str] = mapped_column(String(78), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    identity_epoch: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    site: Mapped[str] = mapped_column(String(255), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(255), nullable=False)

    __table_args__ = (
        Index("ix_checkpoint_ownership_owner_epoch", "owner_user_id", "identity_epoch"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"},
    )
