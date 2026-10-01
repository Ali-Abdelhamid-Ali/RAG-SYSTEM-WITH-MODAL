"""Add bridge-owned native source revisions without changing Raven records.

The isolated bridge increments revisions only for verified text edits. Existing
ledger and analytics rows remain revision zero and retain their v1 UUIDs.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from scr.DB.migration import owned_table_name


revision = "20261001_raven_source_revision"
down_revision = "20260930_raven_native_refs"
branch_labels = None
depends_on = None


def _has_column(bind, table: str, column: str) -> bool:
    return column in {item["name"] for item in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    jobs = owned_table_name("rag_chat_jobs")
    runs = owned_table_name("model_runs")
    if not _has_column(bind, jobs, "source_revision"):
        op.add_column(
            jobs,
            sa.Column("source_revision", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )
    if not _has_column(bind, runs, "raven_source_revision"):
        op.add_column(runs, sa.Column("raven_source_revision", sa.Integer(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    jobs = owned_table_name("rag_chat_jobs")
    runs = owned_table_name("model_runs")
    # Rolling back would merge distinct source edits back into one identity.
    # Refuse instead of silently losing durable revision lineage.
    if _has_column(bind, jobs, "source_revision"):
        if bind.execute(sa.text(f"SELECT 1 FROM {jobs} WHERE source_revision <> 0 LIMIT 1")).first() is not None:
            raise RuntimeError("cannot downgrade while revision-aware Raven jobs exist")
    if _has_column(bind, runs, "raven_source_revision"):
        if bind.execute(
            sa.text(f"SELECT 1 FROM {runs} WHERE raven_source_revision IS NOT NULL AND raven_source_revision <> 0 LIMIT 1")
        ).first() is not None:
            raise RuntimeError("cannot downgrade while revision-aware Raven model runs exist")
    if _has_column(bind, runs, "raven_source_revision"):
        op.drop_column(runs, "raven_source_revision")
    if _has_column(bind, jobs, "source_revision"):
        op.drop_column(jobs, "source_revision")

