"""Capture Raven message references without asserting private-channel ownership."""
from alembic import op
import sqlalchemy as sa
from scr.DB.migration import owned_table_name

revision = '20261115_raven_manifest'
down_revision = '20261115_memory_epoch'
branch_labels = None
depends_on = None


def upgrade():
    options = dict(mysql_engine='InnoDB', mysql_charset='utf8mb4', mysql_collate='utf8mb4_unicode_ci')
    op.create_table(owned_table_name('rag_retirement_raven_manifest'),
        sa.Column('reference', sa.String(64), primary_key=True), sa.Column('job_id', sa.String(36), primary_key=True),
        sa.Column('site', sa.String(255), nullable=False), sa.Column('owner_user_id', sa.String(255), nullable=False),
        sa.Column('identity_epoch', sa.CHAR(64), nullable=False), sa.Column('channel_id', sa.String(255), nullable=False),
        sa.Column('question_message_id', sa.String(255), nullable=False),
        sa.Column('raven_reply_message_id', sa.String(255)), sa.Column('source_kind', sa.String(16), nullable=False), **options)
    op.create_table(owned_table_name('rag_retirement_raven_receipts'),
        sa.Column('reference', sa.String(64), primary_key=True),
        sa.Column('manifest_digest', sa.CHAR(64), nullable=False), sa.Column('signed_ack', sa.Text(), nullable=False), **options)


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('raven_manifest_downgrade_requires_empty_evidence')
    for name in ('rag_retirement_raven_manifest', 'rag_retirement_raven_receipts'):
        table = owned_table_name(name)
        if op.get_bind().execute(sa.text(f'SELECT 1 FROM {table} LIMIT 1')).first():
            raise RuntimeError('raven_manifest_downgrade_refuses_evidence_loss')
    op.drop_table(owned_table_name('rag_retirement_raven_receipts'))
    op.drop_table(owned_table_name('rag_retirement_raven_manifest'))
