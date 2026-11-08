"""A private file's content key and its other staging keys (B3, release 2026-11-08).

The same file sent twice -- a Raven message and the mobile app, or one chat
twice -- was staged, embedded and searched twice.  Additive, owned DB only:

* ``rag_library_resources.private_content_key`` -- nullable ``CHAR(64)``,
  ``sha256(owner|course|original digest)`` of a private file; UNIQUE
  (``uq_rag_library_resources_private_content``; NULLs never collide), so the
  second staging resolves to the first resource.  Withdrawing the resource
  clears it.
* ``rag_library_resource_key_aliases (id, resource_id, idempotency_key,
  created_at)`` -- the second staging's key, so a channel that asks for its
  own key's state finds the first resource.  ``ON DELETE CASCADE`` with the
  resource; no identity column of its own.

The downgrade refuses while any alias or content key exists (dropping them
would make a duplicate upload stage the file again unnoticed) and refuses to
render offline (``--sql``).
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op
from scr.DB.migration import drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size
from scr.DB.migration import owned_table_name

revision = "20261109_private_content_key"
down_revision = "20261109_lease_holder"
branch_labels = None
depends_on = None

RESOURCES = "rag_library_resources"
ALIASES = "rag_library_resource_key_aliases"
COLUMN = "private_content_key"
UNIQUE = "uq_rag_library_resources_private_content"
ALIAS_UNIQUE = "uq_rag_library_resource_key_aliases"
ALIAS_INDEX = "ix_rag_library_resource_key_aliases_key"


_UTC = sa.DateTime(timezone=True).with_variant(mysql.DATETIME(fsp=6), "mysql")


def _columns(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(table)}


def _indexes(bind, table: str) -> set[str]:
    inspector = sa.inspect(bind)
    return ({str(item["name"]) for item in inspector.get_indexes(table)}
            | {str(item["name"]) for item in inspector.get_unique_constraints(table)})


def _create_aliases(aliases: str, resources: str) -> None:
    op.create_table(
        aliases,
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("resource_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("created_at", _UTC, nullable=False, server_default=sa.text("UTC_TIMESTAMP(6)")),
        sa.ForeignKeyConstraint(["resource_id"], [f"{resources}.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("resource_id", "idempotency_key", name=ALIAS_UNIQUE),
        mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index(ALIAS_INDEX, aliases, ["idempotency_key", "resource_id"])


def upgrade() -> None:
    resources, aliases = owned_table_name(RESOURCES), owned_table_name(ALIASES)
    if op.get_context().as_sql:
        op.add_column(resources, sa.Column(COLUMN, sa.CHAR(length=64), nullable=True))
        op.create_unique_constraint(UNIQUE, resources, [COLUMN])
        _create_aliases(aliases, resources)
        return
    bind = op.get_bind()
    if COLUMN not in _columns(bind, resources):
        op.add_column(resources, sa.Column(COLUMN, sa.CHAR(length=64), nullable=True))
    if UNIQUE not in _indexes(bind, resources):
        op.create_unique_constraint(UNIQUE, resources, [COLUMN])
    if aliases not in set(sa.inspect(bind).get_table_names()):
        _create_aliases(aliases, resources)


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("private_content_key_downgrade_requires_proof_of_no_duplicate_record")
    bind = op.get_bind()
    resources, aliases = owned_table_name(RESOURCES), owned_table_name(ALIASES)
    tables = set(sa.inspect(bind).get_table_names())
    if aliases in tables and bind.execute(sa.text(f"SELECT 1 FROM {aliases} LIMIT 1")).first() is not None:
        raise RuntimeError("private_content_key_downgrade_refuses_alias_loss")
    if COLUMN in _columns(bind, resources) and bind.execute(
        sa.text(f"SELECT 1 FROM {resources} WHERE {COLUMN} IS NOT NULL LIMIT 1")
    ).first() is not None:
        raise RuntimeError("private_content_key_downgrade_refuses_content_key_loss")
    if aliases in tables:
        op.drop_table(aliases)
    if UNIQUE in _indexes(bind, resources):
        op.drop_constraint(UNIQUE, resources, type_="unique")
    if COLUMN in _columns(bind, resources):
        _drop_column_reclaiming_row_size(bind, resources, COLUMN)
