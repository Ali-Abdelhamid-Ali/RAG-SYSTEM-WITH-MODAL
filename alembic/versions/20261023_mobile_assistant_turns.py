"""Mobile assistant turns (WS3, 2026-10-29); additive, owned DB only.

One row per question asked through the mobile API: the student, the client's
``request_id`` (unique per student, the idempotency key), the LMS course and
lesson, the mode, the conversation channel and the deterministic answer job
id.  The question and the answer stay in ``rag_chat_jobs``; only the
question's SHA-256 is kept here, to refuse a replayed ``request_id`` that
carries another question.  No foreign key.  ``owner_user_id`` is an identity
column (``MOBILE_ASSISTANT_IDENTITY_COLUMNS``, purged with the identity).

The downgrade refuses while a turn exists: dropping the table would make
every stored answer unreachable by its ``request_id``.
"""
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from alembic import op
from scr.DB.alembic_ownership import owned_table_name

revision = '20261023_mobile_assistant_turns'
down_revision = '20261022_raven_inbox_cursor'
branch_labels = None
depends_on = None
TABLE = 'rag_mobile_assistant_turns'
DATETIME = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql', 'mariadb')
IDENTITY = sa.String(140).with_variant(mysql.VARCHAR(140, collation='utf8mb4_unicode_ci'), 'mysql', 'mariadb')


def upgrade():
    op.create_table(
        owned_table_name(TABLE),
        sa.Column('job_id', sa.Uuid(), primary_key=True),
        sa.Column('owner_user_id', IDENTITY, nullable=False),
        sa.Column('request_id', sa.String(36), nullable=False),
        sa.Column('site', sa.String(255), nullable=False),
        sa.Column('channel_id', sa.String(255), nullable=False),
        sa.Column('course', sa.String(140), nullable=False),
        sa.Column('lesson', sa.String(140), nullable=True),
        sa.Column('mode', sa.String(16), nullable=False),
        sa.Column('question_digest', sa.String(64), nullable=False),
        sa.Column('created_at', DATETIME, nullable=False),
        sa.UniqueConstraint('owner_user_id', 'request_id', name='uq_rag_mobile_turn_request'),
        mysql_engine='InnoDB', mysql_charset='utf8mb4', mysql_collate='utf8mb4_unicode_ci',
    )
    op.create_index('ix_rag_mobile_turn_owner_created', TABLE, ['owner_user_id', 'created_at', 'job_id'])


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('mobile_assistant_turns_downgrade_requires_empty_table')
    table = sa.table(owned_table_name(TABLE))
    if op.get_bind().scalar(sa.select(sa.func.count()).select_from(table)):
        raise RuntimeError('mobile_assistant_turns_downgrade_refuses_turn_loss')
    op.drop_table(TABLE)
