"""Give the LMS sync its own library job row (M13, T12).

What changes
------------
``rag_library_jobs`` binds every job to one resource version: ``index``,
``reindex`` and ``cleanup`` all name a ``resource_id`` and a ``version_id``.
The LMS sync job (``kind = 'lms_sync'``, reserved by
``20261017_library_lms_content``) targets no version: it reads the LMS
catalogue and *stages* versions.  Rather than a new table, the two locator
columns become nullable, and one CHECK keeps the old rule for every other
kind:

* ``ck_rag_library_jobs_lms_sync_target`` -- an ``lms_sync`` row has
  ``resource_id`` and ``version_id`` NULL; every other row has both set and
  no sync scope.

One nullable ``TEXT`` column, ``lms_sync_targets``, holds an ``lms_sync``
job's scope: NULL means the whole catalogue, otherwise one canonical JSON
object of LMS document names (``Course Lesson``, ``Course Chapter``,
``LMS Course`` and ``File`` names) to re-read.  It holds no lesson text and no
student data.

One sync at a time needs no new index: the sync claims through the existing
``job_key`` UNIQUE key (one ``pending`` slot and one ``running`` slot,
``scr/stores/library/core.py``) and the existing lease fence.

``MODIFY ... NULL`` on the two foreign-key columns keeps their type (native
``uuid``) and their ``ON DELETE CASCADE`` keys; nothing is rewritten for
existing rows, which all satisfy the CHECK.

The downgrade refuses to discard a sync job
-------------------------------------------
Like ``20261017_library_lms_content``, the downgrade raises before it changes
anything while any ``lms_sync`` row exists (the earlier schema cannot hold a
job without a version), and refuses to render offline (``--sql``), because a
script cannot prove that no such row exists.  The upgrade renders offline.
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

revision = "20261019_library_lms_sync_job"
down_revision = "20261018_course_selection"
branch_labels = None
depends_on = None

_JOBS = "rag_library_jobs"
COLUMN = "lms_sync_targets"
CHECK = "ck_rag_library_jobs_lms_sync_target"
# Kept literal here (an applied revision never imports the ORM's constant);
# ``scr.DB.models.rag_library.LMS_SYNC_JOB_TARGET_PREDICATE`` is pinned to it.
PREDICATE = (
    "(kind = 'lms_sync' AND resource_id IS NULL AND version_id IS NULL)"
    " OR (kind <> 'lms_sync' AND resource_id IS NOT NULL AND version_id IS NOT NULL"
    " AND lms_sync_targets IS NULL)"
)
_LOCATORS = ("resource_id", "version_id")


def _offline() -> bool:
    return op.get_context().as_sql


def _columns(bind, table: str) -> dict[str, dict]:
    return {str(item["name"]): item for item in sa.inspect(bind).get_columns(table)}


def _checks(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_check_constraints(table)}


def upgrade() -> None:
    """Make the version locators nullable for ``lms_sync`` only, and add its scope column."""
    jobs = owned_table_name(_JOBS)
    if _offline():
        op.add_column(jobs, sa.Column(COLUMN, sa.Text(), nullable=True))
        for name in _LOCATORS:
            op.alter_column(jobs, name, existing_type=sa.Uuid(as_uuid=True), existing_nullable=False, nullable=True)
        op.create_check_constraint(CHECK, jobs, PREDICATE)
        return
    bind = op.get_bind()
    columns = _columns(bind, jobs)
    if COLUMN not in columns:
        op.add_column(jobs, sa.Column(COLUMN, sa.Text(), nullable=True))
    for name in _LOCATORS:
        if not columns[name]["nullable"]:
            op.alter_column(jobs, name, existing_type=sa.Uuid(as_uuid=True), existing_nullable=False, nullable=True)
    if CHECK not in _checks(bind, jobs):
        op.create_check_constraint(CHECK, jobs, PREDICATE)


def downgrade() -> None:
    """Never discard an LMS sync job: refuse while one exists."""
    if _offline():
        raise RuntimeError("cannot render an offline downgrade that must prove no LMS sync job exists")
    bind = op.get_bind()
    jobs = owned_table_name(_JOBS)
    columns = _columns(bind, jobs)
    probes = [f"SELECT 1 FROM {jobs} WHERE kind = 'lms_sync' LIMIT 1"]
    if COLUMN in columns:
        probes.append(f"SELECT 1 FROM {jobs} WHERE {COLUMN} IS NOT NULL LIMIT 1")
    probes.extend(f"SELECT 1 FROM {jobs} WHERE {name} IS NULL LIMIT 1" for name in _LOCATORS)
    if any(bind.execute(sa.text(probe)).first() is not None for probe in probes):
        raise RuntimeError("cannot downgrade while an LMS sync job exists")
    if CHECK in _checks(bind, jobs):
        op.drop_constraint(CHECK, jobs, type_="check")
    for name in _LOCATORS:
        if columns[name]["nullable"]:
            op.alter_column(jobs, name, existing_type=sa.Uuid(as_uuid=True), existing_nullable=True, nullable=False)
    if COLUMN in columns:
        _drop_column_reclaiming_row_size(bind, jobs, COLUMN)
