"""Persist immutable native-Raven library selections and retrieval provenance.

These nullable fields affect only project-owned RAG tables.  Historical Raven
jobs and analytics remain valid without a selected course; no ERP/Frappe or
Raven table is altered.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from scr.DB.migration import owned_table_name


revision = "20261006_library_select"
down_revision = "20261005_rag_library_core"
branch_labels = None
depends_on = None

_JOB_COLUMNS = (
    ("rag_library_selection_json", sa.Text()),
    ("rag_library_selection_digest", sa.String(64)),
    ("rag_library_selection_version", sa.Integer()),
    ("answer_reason", sa.String(64)),
)
_STATE_COLUMNS = (
    ("rag_library_course_ref", sa.String(255)),
    ("rag_library_selection_version", sa.Integer()),
)
_RESULT_COLUMNS = (
    ("raven_source_revision", sa.Integer()),
    ("rag_library_resource_id", sa.Uuid(as_uuid=True)),
    ("rag_library_version_id", sa.Uuid(as_uuid=True)),
    ("rag_library_page", sa.Integer()),
    ("rag_library_scope", sa.String(16)),
)


def _columns(bind, table: str) -> set[str]:
    return {str(column["name"]) for column in sa.inspect(bind).get_columns(table)}


def _has_values(bind, table: str, names: tuple[str, ...]) -> bool:
    existing = _columns(bind, table)
    predicates = [f"{name} IS NOT NULL" for name in names if name in existing]
    return bool(predicates) and bind.execute(
        sa.text(f"SELECT 1 FROM {table} WHERE {' OR '.join(predicates)} LIMIT 1")
    ).first() is not None


def upgrade() -> None:
    bind = op.get_bind()
    for table_name, definitions in (
        (owned_table_name("rag_chat_jobs"), _JOB_COLUMNS),
        (owned_table_name("user_memory_facts"), _STATE_COLUMNS),
        (owned_table_name("retrieval_results"), _RESULT_COLUMNS),
    ):
        existing = _columns(bind, table_name)
        for name, datatype in definitions:
            if name not in existing:
                op.add_column(table_name, sa.Column(name, datatype, nullable=True))
    result_table = owned_table_name("retrieval_results")
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes(result_table)}
    if "ix_retrieval_results_library_version" not in indexes:
        op.create_index(
            "ix_retrieval_results_library_version",
            result_table,
            ["rag_library_version_id", "recorded_at", "id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    tables = (
        (owned_table_name("rag_chat_jobs"), tuple(name for name, _ in _JOB_COLUMNS)),
        (owned_table_name("user_memory_facts"), tuple(name for name, _ in _STATE_COLUMNS)),
        (owned_table_name("retrieval_results"), tuple(name for name, _ in _RESULT_COLUMNS)),
    )
    if any(_has_values(bind, table, names) for table, names in tables):
        raise RuntimeError("cannot downgrade while native library selection or provenance exists")
    result_table = owned_table_name("retrieval_results")
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes(result_table)}
    if "ix_retrieval_results_library_version" in indexes:
        op.drop_index("ix_retrieval_results_library_version", table_name=result_table)
    for table, names in tables:
        existing = _columns(bind, table)
        for name in reversed(names):
            if name in existing:
                op.drop_column(table, name)
