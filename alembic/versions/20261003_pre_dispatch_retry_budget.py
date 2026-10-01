"""Persist bounded no-provider-send retry state for Raven job generation.

The ledger's existing ``attempts`` counter includes delivery leases, so it
cannot safely bound retries that might wake a model service.  These fields are
local assistant-job metadata only and do not alter Raven or ERP schema.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.migration import owned_table_name


revision = "20261003_pre_dispatch_retry"
down_revision = "20261002_retire_legacy_chat"
branch_labels = None
depends_on = None

UTC = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")


def _columns(bind, table: str) -> set[str]:
    return {str(column["name"]) for column in sa.inspect(bind).get_columns(table)}


def _has_used_retry_state(bind, table: str, columns: set[str]) -> bool:
    """Inspect every retry column that survived a partial prior upgrade."""

    predicates: list[str] = []
    if "pre_dispatch_retry_count" in columns:
        predicates.append("pre_dispatch_retry_count <> 0")
    if "first_pre_dispatch_at" in columns:
        predicates.append("first_pre_dispatch_at IS NOT NULL")
    if not predicates:
        return False
    return bind.execute(
        sa.text(f"SELECT 1 FROM {table} WHERE {' OR '.join(predicates)} LIMIT 1")
    ).first() is not None


def upgrade() -> None:
    bind = op.get_bind()
    jobs = owned_table_name("rag_chat_jobs")
    columns = _columns(bind, jobs)
    if "pre_dispatch_retry_count" not in columns:
        op.add_column(
            jobs,
            sa.Column("pre_dispatch_retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )
    if "first_pre_dispatch_at" not in columns:
        op.add_column(jobs, sa.Column("first_pre_dispatch_at", UTC, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    jobs = owned_table_name("rag_chat_jobs")
    columns = _columns(bind, jobs)
    # Removing an active budget would silently restore unbounded automatic
    # retries.  A clean, unused local ledger can still roll back safely.
    if _has_used_retry_state(bind, jobs, columns):
        raise RuntimeError("cannot downgrade while pre-dispatch retry state exists")
    if "first_pre_dispatch_at" in columns:
        op.drop_column(jobs, "first_pre_dispatch_at")
    if "pre_dispatch_retry_count" in columns:
        op.drop_column(jobs, "pre_dispatch_retry_count")
