"""Model LMS lessons, components and source keys in the library (M13, T8).

What the columns are for
------------------------
The library mirrors the university's Frappe LMS (``LMS_LIBRARY_PLAN.md`` §7,
T8).  The catalogue gains one node kind, ``lesson``, below ``chapter``; the
kind is ``String(16)`` with no database CHECK, so only the application's
closed vocabulary (``scr/stores/library/core.py``) changes and no DDL is
needed for it.  The same holds for ``rag_library_jobs.kind`` (``String(24)``,
no CHECK): the ``lms_sync`` job kind needs no column change.

``rag_library_nodes`` gains four nullable LMS facts:

* ``sort_order`` -- the node's position among its siblings in the LMS;
* ``source_modified`` / ``source_digest`` -- the LMS ``modified`` timestamp
  and a SHA-256 of the catalogue fields, so a sync can tell a changed row
  from an unchanged one without fetching its content;
* ``lms_course_ref`` -- the one stable key per ``LMS Course`` (decision ق7):
  content binds to it once, however many programmes list the course.  It is
  indexed (``ix_rag_library_nodes_lms_course``) like ``course_ref``.

``rag_library_resources`` gains five nullable LMS facts:

* ``component`` -- ``notes|slides|document|video_transcript``, enforced by
  ``ck_rag_library_resources_component`` (NULL for uploaded files);
* ``lesson_ref`` -- the lesson node the resource belongs to, indexed;
* ``lms_source_key`` -- the one LMS field the resource mirrors
  (``Course Lesson:<name>:body`` or ``File:<name>``), UNIQUE, so a re-sync
  stages a new version of the same resource instead of a second resource.
  MariaDB lets a UNIQUE index hold any number of NULLs, so uploaded files are
  unaffected.  The column inherits the table's ``utf8mb4_unicode_ci``
  collation, which is the collation Frappe's own ``name`` columns use: two
  keys that Frappe treats as one name are one key here too;
* ``source_digest`` / ``source_modified`` -- the LMS content digest and
  timestamp the resource's active version was staged from.

Every column is nullable with no default, so ``ADD COLUMN`` is instant on
MariaDB and every existing row reads as "not from the LMS".

The downgrade refuses to discard LMS data
-----------------------------------------
Like ``20261015_retrieval_cited``, a rollback never discards recorded data:
the downgrade raises before it changes anything while any ``lesson`` node,
any ``lms_sync`` job, or any row with a value in one of the new columns
exists.  The earlier schema cannot represent any of them.  Otherwise the
constraints and indexes are dropped first (a MariaDB CHECK or index that
names a column blocks dropping it), then the columns through the shared
row-size recovery (``drop_column_reclaiming_row_size``).

Offline (``--sql``) rendering
-----------------------------
The upgrade renders offline, emitting every ``ADD`` unconditionally.  The
downgrade refuses to render offline, because a script cannot prove that no
LMS row exists.
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op
from scr.DB.migration import (
    drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size,
)
from scr.DB.migration import (
    owned_table_name,
)

revision = "20261017_library_lms_content"
down_revision = "20261016_drop_trace_tables"
branch_labels = None
depends_on = None


_NODES = "rag_library_nodes"
_RESOURCES = "rag_library_resources"
_JOBS = "rag_library_jobs"

_NODE_LMS_INDEX = "ix_rag_library_nodes_lms_course"
_RESOURCE_LESSON_INDEX = "ix_rag_library_resources_lesson"
_RESOURCE_SOURCE_KEY_UNIQUE = "uq_rag_library_resources_lms_source_key"
_RESOURCE_COMPONENT_CHECK = "ck_rag_library_resources_component"
_COMPONENT_PREDICATE = "component IS NULL OR component IN ('notes', 'slides', 'document', 'video_transcript')"


def _datetime6() -> sa.types.TypeEngine:
    return sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")


def _node_columns() -> tuple[sa.Column, ...]:
    return (
        sa.Column("sort_order", sa.Integer(), nullable=True),
        sa.Column("source_modified", _datetime6(), nullable=True),
        sa.Column("source_digest", sa.CHAR(length=64), nullable=True),
        sa.Column("lms_course_ref", sa.String(length=255), nullable=True),
    )


def _resource_columns() -> tuple[sa.Column, ...]:
    return (
        sa.Column("component", sa.String(length=24), nullable=True),
        sa.Column("lesson_ref", sa.String(length=255), nullable=True),
        sa.Column("lms_source_key", sa.String(length=255), nullable=True),
        sa.Column("source_digest", sa.CHAR(length=64), nullable=True),
        sa.Column("source_modified", _datetime6(), nullable=True),
    )


NODE_COLUMNS = tuple(column.name for column in _node_columns())
RESOURCE_COLUMNS = tuple(column.name for column in _resource_columns())


def _offline() -> bool:
    return op.get_context().as_sql


def _columns(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(table)}


def _indexes(bind, table: str) -> set[str]:
    inspector = sa.inspect(bind)
    names = {str(item["name"]) for item in inspector.get_indexes(table)}
    names |= {str(item["name"]) for item in inspector.get_unique_constraints(table)}
    return names


def _checks(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_check_constraints(table)}


def upgrade() -> None:
    """Add the nullable LMS columns, their indexes and the component CHECK."""
    nodes = owned_table_name(_NODES)
    resources = owned_table_name(_RESOURCES)
    if _offline():
        for column in _node_columns():
            op.add_column(nodes, column)
        op.create_index(_NODE_LMS_INDEX, nodes, ["lms_course_ref", "kind", "id"])
        for column in _resource_columns():
            op.add_column(resources, column)
        op.create_unique_constraint(_RESOURCE_SOURCE_KEY_UNIQUE, resources, ["lms_source_key"])
        op.create_index(_RESOURCE_LESSON_INDEX, resources, ["lesson_ref", "id"])
        op.create_check_constraint(_RESOURCE_COMPONENT_CHECK, resources, _COMPONENT_PREDICATE)
        return
    bind = op.get_bind()
    present = _columns(bind, nodes)
    for column in _node_columns():
        if column.name not in present:
            op.add_column(nodes, column)
    if _NODE_LMS_INDEX not in _indexes(bind, nodes):
        op.create_index(_NODE_LMS_INDEX, nodes, ["lms_course_ref", "kind", "id"])
    present = _columns(bind, resources)
    for column in _resource_columns():
        if column.name not in present:
            op.add_column(resources, column)
    indexes = _indexes(bind, resources)
    if _RESOURCE_SOURCE_KEY_UNIQUE not in indexes:
        op.create_unique_constraint(_RESOURCE_SOURCE_KEY_UNIQUE, resources, ["lms_source_key"])
    if _RESOURCE_LESSON_INDEX not in indexes:
        op.create_index(_RESOURCE_LESSON_INDEX, resources, ["lesson_ref", "id"])
    if _RESOURCE_COMPONENT_CHECK not in _checks(bind, resources):
        op.create_check_constraint(_RESOURCE_COMPONENT_CHECK, resources, _COMPONENT_PREDICATE)


def _lms_data_exists(bind, *, nodes: str, resources: str, jobs: str) -> bool:
    node_columns = [name for name in NODE_COLUMNS if name in _columns(bind, nodes)]
    resource_columns = [name for name in RESOURCE_COLUMNS if name in _columns(bind, resources)]
    probes = [
        f"SELECT 1 FROM {nodes} WHERE kind = 'lesson' LIMIT 1",
        f"SELECT 1 FROM {jobs} WHERE kind = 'lms_sync' LIMIT 1",
    ]
    if node_columns:
        probes.append(
            f"SELECT 1 FROM {nodes} WHERE " + " OR ".join(f"{name} IS NOT NULL" for name in node_columns) + " LIMIT 1"
        )
    if resource_columns:
        probes.append(
            f"SELECT 1 FROM {resources} WHERE "
            + " OR ".join(f"{name} IS NOT NULL" for name in resource_columns) + " LIMIT 1"
        )
    return any(bind.execute(sa.text(probe)).first() is not None for probe in probes)


def downgrade() -> None:
    """Never discard LMS lessons, sync jobs or LMS source facts during a rollback."""
    if _offline():
        raise RuntimeError("cannot render an offline downgrade that must prove no LMS library data exists")
    bind = op.get_bind()
    nodes = owned_table_name(_NODES)
    resources = owned_table_name(_RESOURCES)
    jobs = owned_table_name(_JOBS)
    if _lms_data_exists(bind, nodes=nodes, resources=resources, jobs=jobs):
        raise RuntimeError("cannot downgrade while LMS library data exists")
    if _RESOURCE_COMPONENT_CHECK in _checks(bind, resources):
        op.drop_constraint(_RESOURCE_COMPONENT_CHECK, resources, type_="check")
    indexes = _indexes(bind, resources)
    if _RESOURCE_LESSON_INDEX in indexes:
        op.drop_index(_RESOURCE_LESSON_INDEX, table_name=resources)
    if _RESOURCE_SOURCE_KEY_UNIQUE in indexes:
        op.drop_constraint(_RESOURCE_SOURCE_KEY_UNIQUE, resources, type_="unique")
    present = _columns(bind, resources)
    for name in RESOURCE_COLUMNS:
        if name in present:
            _drop_column_reclaiming_row_size(bind, resources, name)
    if _NODE_LMS_INDEX in _indexes(bind, nodes):
        op.drop_index(_NODE_LMS_INDEX, table_name=nodes)
    present = _columns(bind, nodes)
    for name in NODE_COLUMNS:
        if name in present:
            _drop_column_reclaiming_row_size(bind, nodes, name)
