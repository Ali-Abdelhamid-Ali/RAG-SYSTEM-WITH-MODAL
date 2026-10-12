"""Store the courses a student picked by chat command (M13, T15).

What the column is for
----------------------
A student chooses which enrolled courses a Raven conversation answers from
with chat commands (``/مواد``, ``/مادة 2``, ``/مادتي``, ``/الغاء``;
``scr/integrations/assistant_commands.py``).  The choice belongs to the
conversation, so it is kept on the conversation's existing
``conversation_state`` row of ``user_memory_facts`` -- no new table.

``user_memory_facts`` gains one nullable ``TEXT`` column,
``rag_library_course_selection``: one canonical JSON document holding the
menu snapshot the student's numbers refer to and the chosen opaque course
keys (``scr.DB.schemas.course_selection.CourseSelectionState``).  It holds no
question, answer or free text the student typed.  Only ``conversation_state``
rows are written; approved facts leave it NULL.

The column is nullable with no default, so ``ADD COLUMN`` is instant on
MariaDB and every existing conversation reads as "nothing chosen".  No row
trigger changes: the typed-owner triggers of ``20260930_raven_native_refs``
constrain owner and provenance columns only.

The downgrade refuses to discard a choice
-----------------------------------------
Like ``20261012_library_multicourse``, the downgrade raises before changing
anything while any row holds a value, because the earlier schema cannot
represent a student's choice.  It refuses to render offline (``--sql``) for
the same reason; the upgrade renders offline.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from scr.DB.migration import (
    drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size,
)
from scr.DB.migration import (
    owned_table_name,
)

revision = "20261018_course_selection"
down_revision = "20261017_library_lms_content"
branch_labels = None
depends_on = None

_TABLE = "user_memory_facts"
COLUMN = "rag_library_course_selection"


def _offline() -> bool:
    return op.get_context().as_sql


def _columns(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    """Add the nullable course-selection document to conversation state."""
    table = owned_table_name(_TABLE)
    if _offline():
        op.add_column(table, sa.Column(COLUMN, sa.Text(), nullable=True))
        return
    if COLUMN not in _columns(op.get_bind(), table):
        op.add_column(table, sa.Column(COLUMN, sa.Text(), nullable=True))


def downgrade() -> None:
    """Never discard a student's course choice during a rollback."""
    if _offline():
        raise RuntimeError("cannot render an offline downgrade that must prove no course selection exists")
    bind = op.get_bind()
    table = owned_table_name(_TABLE)
    if COLUMN not in _columns(bind, table):
        return
    if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {COLUMN} IS NOT NULL LIMIT 1")).first() is not None:
        raise RuntimeError("cannot downgrade while a conversation course selection exists")
    _drop_column_reclaiming_row_size(bind, table, COLUMN)
