"""Align the SQL permit ceiling with the signed, per-stage contract.

Revision ID: 20261023_permit_window
Revises: 20261022_assistant_v2
"""
import sqlalchemy as sa

from alembic import op
from scr.DB.models.permit_window import PERMIT_WINDOW_CHECK, elapsed_microseconds, permit_window_sql

revision = "20261023_permit_window"
down_revision = "20261022_assistant_v2"
branch_labels = None
depends_on = None


def _replace(*, legacy):
    dialect = op.get_bind().dialect.name
    clause = permit_window_sql(dialect, legacy=legacy)
    if dialect in {"mysql", "mariadb"}:
        # One atomic ALTER: a failed ADD must not leave the ledger unguarded.
        op.execute(sa.text(f"ALTER TABLE rag_stage_permits DROP CONSTRAINT {PERMIT_WINDOW_CHECK}, "
                           f"ADD CONSTRAINT {PERMIT_WINDOW_CHECK} CHECK ({clause})"))
    else:
        with op.batch_alter_table("rag_stage_permits") as batch:
            batch.drop_constraint(PERMIT_WINDOW_CHECK, type_="check")
            batch.create_check_constraint(PERMIT_WINDOW_CHECK, sa.text(clause))


def upgrade():
    _replace(legacy=False)


def downgrade():
    bind = op.get_bind()
    # Includes consumed/expired rows: ledger history must never be rewritten
    # or deleted to force rollback. Stop writers before either migration.
    if bind.execute(sa.text(
        f"SELECT COUNT(*) FROM rag_stage_permits WHERE {elapsed_microseconds(bind.dialect.name)} > 1000000"
    )).scalar_one():
        raise RuntimeError("permit_window_downgrade_blocked: retained permits exceed 1000ms; keep the expanded schema until normal retention removes them")
    _replace(legacy=True)
