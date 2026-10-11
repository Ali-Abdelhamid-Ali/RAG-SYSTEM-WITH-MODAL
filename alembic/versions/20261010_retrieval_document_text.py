"""Converge recorded hybrid schemas to an off-page retrieval document ID."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from scr.DB.migration import owned_table_name


revision = "20261010_retrieval_doc_text"
down_revision = "20261009_hybrid_provenance"
branch_labels = None
depends_on = None


_TABLE_SUFFIX = "retrieval_results"
_COLUMN = "document_id"
_LEGACY_LIMIT = 255


def _column_type(bind, table: str, name: str) -> str | None:
    for item in sa.inspect(bind).get_columns(table):
        if str(item["name"]) == name:
            return str(item["type"]).upper()
    return None


def upgrade() -> None:
    """Move the nullable non-indexed ID off-page without changing its values.

    Revision 20261009 originally shipped before this physical-row safeguard.
    Keeping it in a forward revision converges already-upgraded isolated
    schemas; fresh upgrade paths may already be TEXT and are a no-op here.
    """
    bind = op.get_bind()
    table = owned_table_name(_TABLE_SUFFIX)
    column_type = _column_type(bind, table, _COLUMN)
    if column_type is None:
        raise RuntimeError(f"{table} is missing {_COLUMN}")
    if "TEXT" in column_type:
        return
    op.alter_column(
        table,
        _COLUMN,
        existing_type=sa.String(length=_LEGACY_LIMIT),
        type_=sa.Text(),
        existing_nullable=True,
    )


def downgrade() -> None:
    """Refuse a lossy rollback when an existing ID exceeds the legacy bound.

    Unlike its neighbours ``20261008``, ``20261009`` and ``20261011``, this
    downgrade needs no ``1118 ER_TOO_BIG_ROWSIZE`` recovery, and that was
    measured rather than assumed.  It performs no ``DROP COLUMN``: narrowing
    ``TEXT`` back to ``VARCHAR(255)`` is an ``ALGORITHM=COPY`` rebuild, which
    reclaims every accumulated dropped-column metadata slot as part of the
    operation it was already going to perform.  Driven to the exact brink on
    the pinned server -- 350 instant add/drop cycles consumed, where the 351st
    bare ``DROP COLUMN`` fails with ``1118`` -- this revision's ``alter_column``
    still succeeded.  Adding a conditional rebuild here would be unreachable
    code, so none is added.
    """
    bind = op.get_bind()
    table = owned_table_name(_TABLE_SUFFIX)
    column_type = _column_type(bind, table, _COLUMN)
    if column_type is None:
        raise RuntimeError(f"{table} is missing {_COLUMN}")
    if "TEXT" not in column_type:
        return
    if bind.execute(
        sa.text(f"SELECT 1 FROM {table} WHERE CHAR_LENGTH({_COLUMN}) > :limit LIMIT 1"),
        {"limit": _LEGACY_LIMIT},
    ).first() is not None:
        raise RuntimeError("cannot downgrade while retrieval document IDs exceed legacy bound")
    op.alter_column(
        table,
        _COLUMN,
        existing_type=sa.Text(),
        type_=sa.String(length=_LEGACY_LIMIT),
        existing_nullable=True,
    )
