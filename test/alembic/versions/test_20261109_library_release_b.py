"""Track B's revisions of release 2026-11-08 (B1, B3, B7, B9, B10).

The chain is pinned here only by each revision's own ``down_revision``; the
coordinator orders the release's revisions when the tracks are merged.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

ROOT = Path(__file__).resolve().parents[3]
REVISIONS = {
    "20261109_lease_holder": "20261109_lms_sync_options",
    "20261109_private_content_key": "20261109_lease_holder",
    "20261109_pdf_component": "20261109_private_content_key",
    "20261109_pending_file_keys": "20261109_pdf_component",
    "20261109_owner_epoch": "20261109_pending_file_keys",
}


def _revision(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"alembic/versions/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("name", "down"), sorted(REVISIONS.items()))
def test_each_revision_names_itself_within_the_version_column(name, down) -> None:
    module = _revision(name)
    assert (module.revision, module.down_revision) == (name, down)
    assert len(module.revision) <= 32, "rag_alembic_version.version_num is VARCHAR(32)"


@pytest.mark.non_rag_mariadb
def test_the_migrated_head_has_every_track_b_column_index_and_table(migrated_native_schema) -> None:
    inspector = sa.inspect(migrated_native_schema)
    assert "ix_rag_library_search_leases_holder" in {i["name"] for i in inspector.get_indexes("rag_library_search_leases")}
    resources = {c["name"]: c for c in inspector.get_columns("rag_library_resources")}
    for column in ("private_content_key", "owner_identity_epoch"):
        assert resources[column]["nullable"] and resources[column]["type"].length == 64
    assert "uq_rag_library_resources_private_content" in {
        u["name"] for u in inspector.get_unique_constraints("rag_library_resources")} | {
        i["name"] for i in inspector.get_indexes("rag_library_resources") if i.get("unique")}
    aliases = {c["name"] for c in inspector.get_columns("rag_library_resource_key_aliases")}
    assert aliases == {"id", "resource_id", "idempotency_key", "created_at"}
    [foreign] = inspector.get_foreign_keys("rag_library_resource_key_aliases")
    assert foreign["referred_table"] == "rag_library_resources" and foreign["options"].get("ondelete") == "CASCADE"
    jobs = {c["name"]: c for c in inspector.get_columns("rag_chat_jobs")}
    assert jobs["pending_file_keys_json"]["nullable"]


@pytest.mark.non_rag_mariadb
def test_the_pdf_component_data_revision_moves_only_lms_pdfs(migrated_native_schema) -> None:
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    module = _revision("20261109_pdf_component")
    engine = migrated_native_schema
    ids = {name: uuid4() for name in ("pdf", "pptx", "upload_pdf")}
    with engine.begin() as connection:
        connection.execute(sa.text("INSERT IGNORE INTO tabUser (name) VALUES ('lms-sync')"))
        for name, key, component, media in (
            ("pdf", "File:F-1", "slides", "application/pdf"),
            ("pptx", "File:F-2", "slides", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
            ("upload_pdf", None, "slides", "application/pdf"),
        ):
            connection.execute(sa.text(
                "INSERT INTO rag_library_resources (id, scope, course_ref, title, publication_state, component, "
                "lms_source_key, created_by_user_id) VALUES (:id, 'public', 'course/x', 't', 'draft', :component, "
                ":key, 'lms-sync')"), {"id": ids[name].hex, "component": component, "key": key})
            connection.execute(sa.text(
                "INSERT INTO rag_library_versions (id, resource_id, version_number, state, source_media_type, "
                "original_retention, created_by_user_id) VALUES (:id, :resource, 1, 'staged', :media, "
                "'academic_ephemeral', 'lms-sync')"), {"id": uuid4().hex, "resource": ids[name].hex, "media": media})
        def component(name: str) -> str:
            return connection.execute(sa.text("SELECT component FROM rag_library_resources WHERE id = :id"),
                                      {"id": ids[name].hex}).scalar_one()

        module.op = Operations(MigrationContext.configure(connection))
        module.upgrade()
        assert (component("pdf"), component("pptx"), component("upload_pdf")) == ("document", "slides", "slides")
        module.downgrade()
        assert component("pdf") == "slides"
