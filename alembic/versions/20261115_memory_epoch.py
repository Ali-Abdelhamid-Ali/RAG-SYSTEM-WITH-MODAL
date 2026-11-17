"""Add a nullable memory owner epoch without assigning legacy rows."""
from alembic import op
import sqlalchemy as sa
from scr.DB.migration import owned_table_name

revision = '20261115_memory_epoch'
down_revision = '20261115_sql_receipt'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(owned_table_name('user_memory_facts'), sa.Column('owner_identity_epoch', sa.CHAR(64), nullable=True))


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('memory_epoch_downgrade_requires_empty_epoch_values')
    table = owned_table_name('user_memory_facts')
    if op.get_bind().execute(sa.text(f'SELECT 1 FROM {table} WHERE owner_identity_epoch IS NOT NULL LIMIT 1')).first():
        raise RuntimeError('memory_epoch_downgrade_refuses_evidence_loss')
    op.drop_column(table, 'owner_identity_epoch')
