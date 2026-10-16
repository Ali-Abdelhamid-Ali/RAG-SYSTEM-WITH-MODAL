"""Immutable enum-only student feedback delivery intents, owned DB only."""
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from alembic import op
from scr.DB.alembic_ownership import owned_table_name
revision='20261020_student_feedback_events'
down_revision='20261019_browser_sessions'
branch_labels=None
depends_on=None
TABLE='rag_student_feedback_events'
DATETIME=sa.DateTime().with_variant(mysql.DATETIME(fsp=6),'mysql','mariadb')

def upgrade():
    owned_table_name(TABLE)
    gate=owned_table_name('rag_student_feedback_gate')
    op.create_table(gate,sa.Column('id',sa.Integer(),primary_key=True),mysql_engine='InnoDB')
    op.bulk_insert(sa.table(gate,sa.column('id',sa.Integer())),[{'id':1}])
    op.create_table(TABLE,
        sa.Column('id',sa.String(36),primary_key=True),sa.Column('job_id',sa.Uuid(),sa.ForeignKey('rag_chat_jobs.id',ondelete='CASCADE'),nullable=False),
        sa.Column('revision',sa.Integer(),nullable=False),sa.Column('rating',sa.String(8),nullable=True),
        sa.Column('event_state',sa.String(8),nullable=False),sa.Column('supersedes',sa.String(36),nullable=True),
        sa.Column('accepted_at',DATETIME,nullable=False),sa.Column('traceparent',sa.String(255),nullable=True),
        sa.Column('created_at',DATETIME,nullable=False),sa.Column('status',sa.String(16),nullable=False),
        sa.Column('available_at',DATETIME,nullable=False),sa.Column('lease_expires_at',DATETIME,nullable=True),
        sa.Column('fence',sa.Integer(),nullable=False),sa.Column('attempts',sa.Integer(),nullable=False),
        sa.Column('destination_scope',sa.String(64),nullable=True),sa.Column('delivered_at',DATETIME,nullable=True),
        sa.Column('failure_code',sa.String(32),nullable=True),
        sa.UniqueConstraint('job_id','revision',name='uq_rag_student_feedback_revision'),
        mysql_engine='InnoDB',mysql_charset='utf8mb4',mysql_collate='utf8mb4_unicode_ci')
    op.create_index('ix_rag_student_feedback_due',TABLE,['status','available_at'])

def downgrade():
    if op.get_context().as_sql:raise RuntimeError('student_feedback_downgrade_requires_empty_queue')
    table=sa.table(owned_table_name(TABLE))
    if op.get_bind().scalar(sa.select(sa.func.count()).select_from(table)):
        raise RuntimeError('student_feedback_downgrade_refuses_state_loss')
    op.drop_table(TABLE)
    op.drop_table(owned_table_name('rag_student_feedback_gate'))
