"""Durable ownership evidence for mobile question images."""
from uuid import UUID
from sqlalchemy import CHAR, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base
from scr.DB.external_user import ERP_USER_NAME


class QuestionImageReservation(Base):
    __tablename__ = 'rag_mobile_image_reservations'
    id: Mapped[UUID] = mapped_column(primary_key=True)
    site: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(ERP_USER_NAME, nullable=False)
    identity_epoch: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(255), nullable=False)
    message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    image_index: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    __table_args__ = {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_unicode_ci'}
