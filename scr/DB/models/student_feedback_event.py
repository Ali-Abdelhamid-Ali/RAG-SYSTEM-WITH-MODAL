"""Owned durable delivery intents for enum-only student feedback revisions."""
from datetime import datetime
from uuid import UUID
from sqlalchemy import DateTime,Integer,String,UniqueConstraint,Index,Text,Uuid,ForeignKey
from sqlalchemy.orm import Mapped,mapped_column
from .base import Base,utc_now,UTC_DATETIME

class StudentFeedbackEvent(Base):
    __tablename__='rag_student_feedback_events'
    id:Mapped[str]=mapped_column(String(36),primary_key=True)
    job_id:Mapped[UUID]=mapped_column(Uuid(as_uuid=True),ForeignKey("rag_chat_jobs.id",ondelete="CASCADE"),nullable=False)
    revision:Mapped[int]=mapped_column(Integer,nullable=False)
    rating:Mapped[str|None]=mapped_column(String(8),nullable=True)
    event_state:Mapped[str]=mapped_column(String(8),nullable=False)
    supersedes:Mapped[str|None]=mapped_column(String(36),nullable=True)
    accepted_at:Mapped[datetime]=mapped_column(UTC_DATETIME,nullable=False)
    traceparent:Mapped[str|None]=mapped_column(String(255),nullable=True)
    created_at:Mapped[datetime]=mapped_column(UTC_DATETIME,nullable=False,default=utc_now)
    status:Mapped[str]=mapped_column(String(16),nullable=False,default='pending')
    available_at:Mapped[datetime]=mapped_column(UTC_DATETIME,nullable=False,default=utc_now)
    lease_expires_at:Mapped[datetime|None]=mapped_column(UTC_DATETIME,nullable=True)
    fence:Mapped[int]=mapped_column(Integer,nullable=False,default=0)
    attempts:Mapped[int]=mapped_column(Integer,nullable=False,default=0)
    destination_scope:Mapped[str|None]=mapped_column(String(64),nullable=True)
    delivered_at:Mapped[datetime|None]=mapped_column(UTC_DATETIME,nullable=True)
    failure_code:Mapped[str|None]=mapped_column(String(32),nullable=True)
    __table_args__=(UniqueConstraint('job_id','revision',name='uq_rag_student_feedback_revision'),Index('ix_rag_student_feedback_due','status','available_at'),{'mysql_engine':'InnoDB','mysql_charset':'utf8mb4','mysql_collate':'utf8mb4_unicode_ci'})


class StudentFeedbackGate(Base):
    """One migration-seeded row serializes bounded enqueue admission."""
    __tablename__='rag_student_feedback_gate'
    id:Mapped[int]=mapped_column(Integer,primary_key=True)
    __table_args__={'mysql_engine':'InnoDB','mysql_charset':'utf8mb4','mysql_collate':'utf8mb4_unicode_ci'}
