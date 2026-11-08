"""LMS PDF attachments are ``document``, not ``slides`` (B7, release 2026-11-08); data only.

``lms_sync._COMPONENT_BY_TYPE`` now maps ``application/pdf`` to ``document``.
An LMS resource's placement -- scope, course, chapter, lesson, component -- is
its identity (``LibraryRepository.create_resource`` refuses "a different
placement"), so the PDFs already mirrored move with the code: every
``File:...`` resource whose versions are PDFs and whose component is
``slides`` becomes ``document``.  No other row or column is touched; the
B8 re-index then re-embeds them with the new component in their payload.

The downgrade moves exactly those PDFs back to ``slides`` (before this
revision every LMS PDF was ``slides``).  Offline (``--sql``) both render the
same two ``UPDATE`` statements.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op
from scr.DB.migration import owned_table_name

revision = "20261109_pdf_component"
down_revision = "20261109_private_content_key"
branch_labels = None
depends_on = None

RESOURCES = "rag_library_resources"
VERSIONS = "rag_library_versions"


def _move(source: str, target: str) -> None:
    resources, versions = owned_table_name(RESOURCES), owned_table_name(VERSIONS)
    op.execute(sa.text(
        f"UPDATE {resources} SET component = :target "
        f"WHERE component = :source AND lms_source_key LIKE 'File:%' "
        f"AND EXISTS (SELECT 1 FROM {versions} v WHERE v.resource_id = {resources}.id "
        f"AND v.source_media_type = 'application/pdf')"
    ).bindparams(source=source, target=target))


def upgrade() -> None:
    _move("slides", "document")


def downgrade() -> None:
    _move("document", "slides")
