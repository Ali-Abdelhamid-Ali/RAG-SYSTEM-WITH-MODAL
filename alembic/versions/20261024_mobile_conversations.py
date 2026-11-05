"""Remember each mobile turn's conversation (M1, 2026-11-05); additive, owned DB only.

W6 gave the mobile app several conversations per course: a turn's
``channel_id`` is a SHA-256 over the student, the course and the app's
``conversation_id`` (``scr/shared/mobile_channel.py``), so the id itself
cannot be read back.  ``GET /v1/assistant/conversations`` lists a student's
conversations of one course, so the turn row now keeps the id:

* ``rag_mobile_assistant_turns.conversation_id`` -- nullable ``VARCHAR(36)``,
  the canonical UUIDv4; NULL is the course's default conversation (and every
  turn stored before this revision).

No index: the list reads one student's turns of one course through the
existing ``ix_rag_mobile_turn_owner_created``.  No foreign key.

The downgrade refuses while any turn carries a conversation id (dropping the
column would hide those conversations from the list), and refuses to render
offline (``--sql``), because a script cannot prove no such turn exists.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from scr.DB.migration import drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size
from scr.DB.migration import owned_table_name

revision = "20261024_mobile_conversations"
down_revision = "20261023_mobile_assistant_turns"
branch_labels = None
depends_on = None

TABLE = "rag_mobile_assistant_turns"
COLUMN = "conversation_id"


def _columns(bind) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(owned_table_name(TABLE))}


def upgrade() -> None:
    table = owned_table_name(TABLE)
    if op.get_context().as_sql or COLUMN not in _columns(op.get_bind()):
        op.add_column(table, sa.Column(COLUMN, sa.String(36), nullable=True))


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("mobile_conversations_downgrade_requires_proof_of_no_conversation")
    bind = op.get_bind()
    table = owned_table_name(TABLE)
    if COLUMN not in _columns(bind):
        return
    if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {COLUMN} IS NOT NULL LIMIT 1")).first() is not None:
        raise RuntimeError("mobile_conversations_downgrade_refuses_conversation_loss")
    _drop_column_reclaiming_row_size(bind, table, COLUMN)
