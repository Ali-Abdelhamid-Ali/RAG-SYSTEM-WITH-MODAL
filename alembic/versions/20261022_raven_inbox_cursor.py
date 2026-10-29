"""Raven inbox poller cursor and lease (WS2, 2026-10-29); additive, owned DB only.

One row per inbox consumer: the ``(modified, name)`` of the last Raven message
the REST poller handled, and the lease that lets exactly one poller advance
it.  No identity column, no student text, no foreign key.  The downgrade
refuses while a cursor row exists, because dropping it would make the next
poller start again from its initial lookback.
"""
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from alembic import op
from scr.DB.alembic_ownership import owned_table_name

revision = '20261022_raven_inbox_cursor'
down_revision = '20261021_native_feedback_cursor'
branch_labels = None
depends_on = None
TABLE = 'rag_raven_inbox_cursors'
DATETIME = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql', 'mariadb')


def upgrade():
    op.create_table(
        owned_table_name(TABLE),
        sa.Column('consumer', sa.String(64), primary_key=True),
        sa.Column('site', sa.String(255), nullable=False),
        sa.Column('cursor_modified', DATETIME, nullable=False),
        sa.Column('cursor_message_id', sa.String(255), nullable=True),
        sa.Column('lease_owner', sa.String(64), nullable=True),
        sa.Column('lease_expires_at', DATETIME, nullable=True),
        sa.Column('updated_at', DATETIME, nullable=False),
        mysql_engine='InnoDB', mysql_charset='utf8mb4', mysql_collate='utf8mb4_unicode_ci',
    )


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('raven_inbox_cursor_downgrade_requires_empty_table')
    table = sa.table(owned_table_name(TABLE))
    if op.get_bind().scalar(sa.select(sa.func.count()).select_from(table)):
        raise RuntimeError('raven_inbox_cursor_downgrade_refuses_cursor_loss')
    op.drop_table(TABLE)
