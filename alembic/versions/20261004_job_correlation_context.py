"""Persist server-established native-job correlation context.

The fields are local assistant-ledger metadata.  They do not alter Raven,
ERP, or legacy projection tables, and remain nullable for rows accepted before
the observability contract existed.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from scr.DB.migration import owned_table_name


revision = "20261004_job_correlation"
down_revision = "20261003_pre_dispatch_retry"
branch_labels = None
depends_on = None


_COLUMNS = ("request_id", "trace_id", "traceparent")


def _columns(bind, table: str) -> set[str]:
    return {str(column["name"]) for column in sa.inspect(bind).get_columns(table)}


def _has_durable_correlation(bind, table: str, columns: set[str]) -> bool:
    """Refuse a downgrade that would discard persisted trace lineage."""

    predicates = [f"{column} IS NOT NULL" for column in _COLUMNS if column in columns]
    if not predicates:
        return False
    return bind.execute(
        sa.text(f"SELECT 1 FROM {table} WHERE {' OR '.join(predicates)} LIMIT 1")
    ).first() is not None


def upgrade() -> None:
    bind = op.get_bind()
    jobs = owned_table_name("rag_chat_jobs")
    columns = _columns(bind, jobs)
    definitions = {
        "request_id": sa.String(128),
        "trace_id": sa.String(64),
        "traceparent": sa.String(55),
    }
    for name, datatype in definitions.items():
        if name not in columns:
            op.add_column(jobs, sa.Column(name, datatype, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    jobs = owned_table_name("rag_chat_jobs")
    columns = _columns(bind, jobs)
    if _has_durable_correlation(bind, jobs, columns):
        raise RuntimeError("cannot downgrade while durable job correlation exists")
    for name in reversed(_COLUMNS):
        if name in columns:
            op.drop_column(jobs, name)
