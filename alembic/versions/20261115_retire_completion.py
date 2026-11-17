"""Keep terminal denial/proof digests while pruning raw retirement evidence."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import DATETIME
from scr.DB.migration import owned_table_name

revision = '20261115_retire_completion'
down_revision = '20261115_trace_evidence'
branch_labels = None
depends_on = None


def upgrade():
    op.create_index('ix_retirement_operation_subject_epoch',
        owned_table_name('rag_identity_retirement_operations'), ['site', 'owner_user_id', 'identity_epoch'])
    op.create_table(owned_table_name('rag_retirement_completions'),
        sa.Column('reference', sa.String(64), primary_key=True),
        sa.Column('site', sa.String(255), nullable=False),
        sa.Column('epoch_digest', sa.CHAR(64), nullable=False, unique=True),
        sa.Column('binding_sha256', sa.CHAR(64), nullable=False),
        sa.Column('proofs_sha256', sa.CHAR(64), nullable=False),
        sa.Column('ready_digest', sa.CHAR(64), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('college_completion_digest', sa.CHAR(64), nullable=True),
        sa.Column('request_sha256', sa.CHAR(64), nullable=True),
        sa.Column('trace_scope_digest', sa.CHAR(64), nullable=True),
        sa.Column('ready_at', sa.DateTime().with_variant(DATETIME(fsp=6), 'mysql'), nullable=False),
        sa.Column('completed_at', sa.DateTime().with_variant(DATETIME(fsp=6), 'mysql'), nullable=True),
        sa.CheckConstraint("(state='ready' AND college_completion_digest IS NULL AND request_sha256 IS NULL "
                           "AND completed_at IS NULL AND trace_scope_digest IS NULL) OR "
                           "(state='finalizing' AND college_completion_digest IS NOT NULL AND request_sha256 IS NOT NULL "
                           "AND trace_scope_digest IS NOT NULL AND completed_at IS NULL) OR "
                           "(state='complete' AND college_completion_digest IS NOT NULL "
                           "AND request_sha256 IS NOT NULL AND completed_at IS NOT NULL AND trace_scope_digest IS NULL)",
                           name='ck_retirement_completion_phase'),
        mysql_engine='InnoDB', mysql_charset='utf8mb4', mysql_collate='utf8mb4_unicode_ci')


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('completion_downgrade_requires_empty_evidence')
    table = owned_table_name('rag_retirement_completions')
    if op.get_bind().execute(sa.text(f'SELECT 1 FROM {table} LIMIT 1')).first():
        raise RuntimeError('completion_downgrade_refuses_tombstone_loss')
    op.drop_table(table)
    op.drop_index('ix_retirement_operation_subject_epoch', table_name=owned_table_name('rag_identity_retirement_operations'))
