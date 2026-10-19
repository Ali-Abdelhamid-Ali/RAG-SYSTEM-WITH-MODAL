"""Owned native feedback source cursor; additive, no university tables."""
from alembic import op
import sqlalchemy as sa
from scr.DB.alembic_ownership import owned_table_name, drop_column_reclaiming_row_size
revision='20261021_native_feedback_cursor'
down_revision='20261020_student_feedback_events'
branch_labels=None
depends_on=None

def upgrade():
    table=owned_table_name('rag_chat_jobs')
    op.add_column(table,sa.Column('native_feedback_source_revision',sa.Integer(),nullable=True))
    op.add_column(table,sa.Column('native_feedback_source_digest',sa.String(64),nullable=True))

def downgrade():
    if op.get_context().as_sql:raise RuntimeError('native_feedback_downgrade_requires_empty_cursor')
    table=sa.table(owned_table_name('rag_chat_jobs'),sa.column('native_feedback_source_revision'),sa.column('native_feedback_source_digest'))
    if op.get_bind().scalar(sa.select(sa.func.count()).select_from(table).where(sa.or_(table.c.native_feedback_source_revision.is_not(None),table.c.native_feedback_source_digest.is_not(None)))):raise RuntimeError('native_feedback_downgrade_refuses_cursor_loss')
    # Preserve the cursor-loss refusal above before any destructive DDL.
    # Instant ADD/DROP history can exhaust MariaDB's row-size metadata budget;
    # the owned helper rebuilds once only on 1118, then retries the same DROP.
    bind=op.get_bind()
    drop_column_reclaiming_row_size(bind,owned_table_name('rag_chat_jobs'),'native_feedback_source_digest')
    drop_column_reclaiming_row_size(bind,owned_table_name('rag_chat_jobs'),'native_feedback_source_revision')
