"""Opaque receipt of a committed, bounded SQL retirement pass."""
from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base


class RetirementSQLReceipt(Base):
    __tablename__ = "rag_retirement_sql_receipts"
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    counts_json: Mapped[str] = mapped_column(Text(), nullable=False)
    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}


from sqlalchemy import event


@event.listens_for(RetirementSQLReceipt, "before_update")
@event.listens_for(RetirementSQLReceipt, "before_delete")
def _protect_receipt(_mapper, _connection, _target):
    raise ValueError("retirement SQL receipts are immutable")
