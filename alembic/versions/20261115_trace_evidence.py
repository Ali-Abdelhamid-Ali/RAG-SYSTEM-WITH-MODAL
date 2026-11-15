"""Persist scoped trace inventory and provider cleanup evidence."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import LONGTEXT
from scr.DB.migration import owned_table_name

revision = '20261115_trace_evidence'
down_revision = '20261115_raven_manifest'
branch_labels = None
depends_on = None


def upgrade():
    options = dict(mysql_engine='InnoDB', mysql_charset='utf8mb4', mysql_collate='utf8mb4_unicode_ci')
    op.create_table(owned_table_name('rag_retirement_trace_inventory'),
        sa.Column('reference', sa.String(64), primary_key=True),
        sa.Column('snapshot_sha256', sa.CHAR(64), nullable=False),
        sa.Column('snapshot_json', sa.Text().with_variant(LONGTEXT(), 'mysql'), nullable=False), **options)
    op.create_table(owned_table_name('rag_retirement_trace_provider_inventory'),
        sa.Column('reference', sa.String(64), primary_key=True), sa.Column('snapshot_sha256', sa.CHAR(64), nullable=False),
        sa.Column('project_id', sa.String(36), nullable=False), sa.Column('project_fingerprint', sa.CHAR(64), nullable=False),
        sa.Column('roots_sha256', sa.CHAR(64), nullable=False),
        sa.Column('roots_json', sa.Text().with_variant(LONGTEXT(), 'mysql'), nullable=False), **options)
    op.create_table(owned_table_name('rag_retirement_trace_receipts'),
        sa.Column('reference', sa.String(64), primary_key=True), sa.Column('root_id', sa.String(36), primary_key=True),
        sa.Column('project_fingerprint', sa.CHAR(64), nullable=False), sa.Column('snapshot_sha256', sa.CHAR(64), nullable=False),
        sa.Column('phase', sa.String(16), nullable=False), sa.Column('plan_sha256', sa.CHAR(64), nullable=False),
        sa.Column('plan_json', sa.Text().with_variant(LONGTEXT(), 'mysql'), nullable=False), **options)
    op.create_table(owned_table_name('rag_retirement_trace_scope_receipts'),
        sa.Column('reference', sa.String(64), primary_key=True), sa.Column('snapshot_sha256', sa.CHAR(64), nullable=False),
        sa.Column('project_fingerprint', sa.CHAR(64), nullable=False), sa.Column('roots_sha256', sa.CHAR(64), nullable=False), **options)


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('trace_evidence_downgrade_requires_empty_evidence')
    names = ('rag_retirement_trace_inventory', 'rag_retirement_trace_provider_inventory', 'rag_retirement_trace_receipts', 'rag_retirement_trace_scope_receipts')
    for name in names:
        if op.get_bind().execute(sa.text(f'SELECT 1 FROM {owned_table_name(name)} LIMIT 1')).first():
            raise RuntimeError('trace_evidence_downgrade_refuses_evidence_loss')
    for name in reversed(names):
        op.drop_table(owned_table_name(name))
