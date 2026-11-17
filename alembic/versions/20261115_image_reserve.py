"""Retain ownership evidence before mobile question image writes."""
from alembic import op
import sqlalchemy as sa
from scr.DB.external_user import ERP_USER_NAME
from scr.DB.migration import owned_table_name

revision = '20261115_image_reserve'
down_revision = '20261115_upload_reserve'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(owned_table_name('rag_mobile_image_reservations'),
        sa.Column('id', sa.Uuid(), primary_key=True), sa.Column('site', sa.String(255), nullable=False),
        sa.Column('owner_user_id', ERP_USER_NAME, nullable=False), sa.Column('identity_epoch', sa.CHAR(64), nullable=False),
        sa.Column('channel_id', sa.String(255), nullable=False), sa.Column('message_id', sa.String(255), nullable=False),
        sa.Column('image_index', sa.Integer(), nullable=False), sa.Column('state', sa.String(16), nullable=False),
        mysql_engine='InnoDB', mysql_charset='utf8mb4', mysql_collate='utf8mb4_unicode_ci')


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('image_reservation_downgrade_requires_empty_ledger')
    table = owned_table_name('rag_mobile_image_reservations')
    if op.get_bind().execute(sa.text(f'SELECT 1 FROM {table} LIMIT 1')).first():
        raise RuntimeError('image_reservation_downgrade_refuses_ownership_loss')
    op.drop_table(table)
