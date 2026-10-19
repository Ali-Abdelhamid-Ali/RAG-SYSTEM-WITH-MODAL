"""Create durable, isolated RAG-library records.

Only ``rag_library_*`` tables are owned here.  Raven, ERP/Frappe, and retired
chat projection tables remain outside this migration's authority.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.migration import owned_table_name

revision = "20261005_rag_library_core"
down_revision = "20261004_job_correlation"
branch_labels = None
depends_on = None

_NODE = owned_table_name("rag_library_nodes")
_RESOURCE = owned_table_name("rag_library_resources")
_VERSION = owned_table_name("rag_library_versions")
_JOB = owned_table_name("rag_library_jobs")
_AUDIT = owned_table_name("rag_library_audit")
_LEASE = owned_table_name("rag_library_search_leases")
_TABLES = (_NODE, _RESOURCE, _VERSION, _JOB, _AUDIT, _LEASE)

_UTC = sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql")
_UUID = sa.Uuid(as_uuid=True)
_LONGTEXT = sa.Text().with_variant(mysql.LONGTEXT(), "mysql")


def upgrade() -> None:
    op.create_table(
        _NODE,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("source_system", sa.String(32), nullable=False),
        sa.Column("source_id", sa.String(255), nullable=False),
        sa.Column("source_context", sa.String(255), nullable=False, server_default=sa.text("''")),
        sa.Column("local_alias", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("display_title", sa.String(512), nullable=True),
        sa.Column("parent_id", _UUID, nullable=True),
        sa.Column("course_ref", sa.String(255), nullable=True),
        sa.Column("course_source_id", sa.String(255), nullable=True),
        sa.Column("study_level", sa.Integer(), nullable=True),
        sa.Column("semester_ref", sa.String(128), nullable=True),
        sa.Column("imported_at", _UTC, nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.ForeignKeyConstraint(["parent_id"], [f"{_NODE}.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("source_system", "source_id", "source_context", name="uq_rag_library_nodes_source"),
        sa.UniqueConstraint("local_alias", name="uq_rag_library_nodes_alias"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_rag_library_nodes_course", _NODE, ["course_ref", "kind", "id"])
    op.create_table(
        _RESOURCE,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("owner_user_id", sa.String(140), nullable=True),
        sa.Column("course_ref", sa.String(255), nullable=False),
        sa.Column("chapter_ref", sa.String(255), nullable=True),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("request_digest", sa.String(64), nullable=True),
        sa.Column("active_version_id", _UUID, nullable=True),
        sa.Column("publication_state", sa.String(16), nullable=False, server_default=sa.text("'draft'")),
        sa.Column("created_by_user_id", sa.String(140), nullable=False),
        sa.Column("created_at", _UTC, nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", _UTC, nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.ForeignKeyConstraint(["owner_user_id"], ["tabUser.name"], ondelete="CASCADE", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["tabUser.name"], ondelete="RESTRICT", onupdate="CASCADE"),
        sa.UniqueConstraint("created_by_user_id", "scope", "idempotency_key", name="uq_rag_library_resources_idempotency"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_rag_library_resources_scope_course", _RESOURCE, ["scope", "course_ref", "id"])
    op.create_index("ix_rag_library_resources_owner", _RESOURCE, ["owner_user_id", "created_at", "id"])
    op.create_table(
        _VERSION,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("resource_id", _UUID, nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(24), nullable=False, server_default=sa.text("'staged'")),
        sa.Column("extracted_text", _LONGTEXT, nullable=True),
        sa.Column("text_digest", sa.String(64), nullable=True),
        sa.Column("original_digest", sa.String(64), nullable=True),
        sa.Column("original_relative_path", sa.String(512), nullable=True),
        sa.Column("source_name", sa.String(255), nullable=True),
        sa.Column("source_media_type", sa.String(128), nullable=True),
        sa.Column("source_kind", sa.String(16), nullable=False, server_default=sa.text("'file'")),
        sa.Column("source_url", sa.String(2048), nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("request_digest", sa.String(64), nullable=True),
        sa.Column("extraction_manifest", _LONGTEXT, nullable=True),
        sa.Column("original_retention", sa.String(24), nullable=False),
        sa.Column("indexed_text_digest", sa.String(64), nullable=True),
        sa.Column("index_verified_at", _UTC, nullable=True),
        sa.Column("original_deleted_at", _UTC, nullable=True),
        sa.Column("created_by_user_id", sa.String(140), nullable=False),
        sa.Column("approved_by_user_id", sa.String(140), nullable=True),
        sa.Column("approved_at", _UTC, nullable=True),
        sa.Column("created_at", _UTC, nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.ForeignKeyConstraint(["resource_id"], [f"{_RESOURCE}.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["tabUser.name"], ondelete="RESTRICT", onupdate="CASCADE"),
        sa.ForeignKeyConstraint(["approved_by_user_id"], ["tabUser.name"], ondelete="SET NULL", onupdate="CASCADE"),
        sa.UniqueConstraint("resource_id", "version_number", name="uq_rag_library_versions_resource_number"),
        sa.UniqueConstraint("resource_id", "idempotency_key", name="uq_rag_library_versions_idempotency"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_rag_library_versions_resource_state", _VERSION, ["resource_id", "state", "version_number"])
    op.create_index("ix_rag_library_versions_resource_digest", _VERSION, ["resource_id", "text_digest"])
    op.create_table(
        _JOB,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("job_key", sa.String(64), nullable=False),
        sa.Column("resource_id", _UUID, nullable=False),
        sa.Column("version_id", _UUID, nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("lease_fence", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("lease_expires_at", _UTC, nullable=True),
        sa.Column("available_at", _UTC, nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.Column("request_id", sa.String(128), nullable=True),
        sa.Column("trace_id", sa.String(64), nullable=True),
        sa.Column("traceparent", sa.String(55), nullable=True),
        sa.Column("created_at", _UTC, nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("completed_at", _UTC, nullable=True),
        sa.ForeignKeyConstraint(["resource_id"], [f"{_RESOURCE}.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["version_id"], [f"{_VERSION}.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("job_key", name="uq_rag_library_jobs_key"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_rag_library_jobs_claim", _JOB, ["state", "available_at", "created_at", "id"])
    op.create_index("ix_rag_library_jobs_version", _JOB, ["version_id", "kind", "state"])
    op.create_table(
        _AUDIT,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("resource_id", _UUID, nullable=True),
        sa.Column("version_id", _UUID, nullable=True),
        sa.Column("node_id", _UUID, nullable=True),
        sa.Column("actor_user_id", sa.String(140), nullable=False),
        sa.Column("action", sa.String(48), nullable=False),
        sa.Column("occurred_at", _UTC, nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.ForeignKeyConstraint(["resource_id"], [f"{_RESOURCE}.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["version_id"], [f"{_VERSION}.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["node_id"], [f"{_NODE}.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["actor_user_id"], ["tabUser.name"], ondelete="RESTRICT", onupdate="CASCADE"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_rag_library_audit_resource", _AUDIT, ["resource_id", "occurred_at", "id"])
    op.create_table(
        _LEASE,
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("resource_id", _UUID, nullable=False),
        sa.Column("version_id", _UUID, nullable=False),
        sa.Column("holder", sa.String(128), nullable=False),
        sa.Column("expires_at", _UTC, nullable=False),
        sa.Column("created_at", _UTC, nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.ForeignKeyConstraint(["resource_id"], [f"{_RESOURCE}.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["version_id"], [f"{_VERSION}.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("version_id", "holder", name="uq_rag_library_search_leases_version_holder"),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_rag_library_search_leases_expiry", _LEASE, ["version_id", "expires_at", "id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in _TABLES:
        if table in inspector.get_table_names() and bind.execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first() is not None:
            raise RuntimeError("cannot downgrade nonempty RAG library tables")
    # Dropping child tables removes their FK-backed indexes on MariaDB.  An
    # explicit index drop first fails with errno 1553 for those constraints.
    for table in reversed(_TABLES):
        if table in inspector.get_table_names():
            op.drop_table(table)
