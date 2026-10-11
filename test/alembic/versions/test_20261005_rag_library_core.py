from __future__ import annotations

import importlib.util
from pathlib import Path
from datetime import timedelta
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]


def _module():
    spec = importlib.util.spec_from_file_location("rag_library_core_migration", ROOT / "alembic/versions/20261005_rag_library_core.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_library_migration_is_after_correlation_and_scoped_to_six_owned_tables() -> None:
    module = _module()
    assert module.down_revision == "20261004_job_correlation"
    assert module._TABLES == (
        "rag_library_nodes", "rag_library_resources", "rag_library_versions",
        "rag_library_jobs", "rag_library_audit", "rag_library_search_leases",
    )

import pytest
from sqlalchemy import inspect


@pytest.mark.non_rag_mariadb
def test_library_head_creates_all_owned_tables_and_required_version_columns(migrated_native_schema) -> None:
    with migrated_native_schema.connect() as connection:
        inspector = inspect(connection)
        tables = set(inspector.get_table_names())
        version_columns = {column["name"] for column in inspector.get_columns("rag_library_versions")}
        job_columns = {column["name"] for column in inspector.get_columns("rag_library_jobs")}
        revision = connection.exec_driver_sql("SELECT version_num FROM rag_alembic_version").scalar_one()
    assert set(_module()._TABLES) <= tables
    assert {"extracted_text", "text_digest", "original_relative_path", "source_kind", "source_url", "extraction_manifest", "index_profile"} <= version_columns
    assert {"request_id", "trace_id", "traceparent"} <= job_columns
    assert revision == "20261014_local_identity_boundary"

@pytest.mark.non_rag_mariadb
def test_empty_library_tables_can_round_trip_only_in_the_guarded_disposable_schema(migrated_native_schema) -> None:
    """Round-trip the library revisions, and leave the table physically clean.

    The rebuild at the end is not tidiness; without it this test poisons itself
    and then poisons later tests.  MariaDB drops a column with
    ``ALGORITHM=INSTANT`` by default, which does **not** reclaim the column's
    space: the dropped column stays physically in every row until the table is
    rebuilt.  Each round trip here adds and instantly drops
    ``rag_chat_jobs.answer_decision_json`` (``20261007_answer_decision``) and
    the other correlation columns, so the per-row overhead accumulates across
    runs against the same disposable schema.  After enough runs the *next*
    ``DROP COLUMN`` fails with ``1118 ER_TOO_BIG_ROWSIZE`` -- measured here:
    the test passed repeatedly and then failed permanently, and a single
    ``ALTER TABLE rag_chat_jobs FORCE`` made it pass again.  The failure then
    leaks the fixture's advisory lock and the next MariaDB test errors with
    "cleanup lock is unavailable", which is why this looked like an unrelated
    flake.

    This is a property of MariaDB's instant DDL, not of any one revision, and
    it applies to a deployment that upgrades and downgrades ``20261007``
    repeatedly as much as to this test.
    """

    from alembic import command
    from alembic.config import Config
    from pathlib import Path
    from sqlalchemy import inspect, text

    root = Path(__file__).resolve().parents[3]
    command.downgrade(Config(str(root / "alembic.ini")), "20261004_job_correlation")
    with migrated_native_schema.connect() as connection:
        assert set(_module()._TABLES).isdisjoint(inspect(connection).get_table_names())
    command.upgrade(Config(str(root / "alembic.ini")), "head")
    with migrated_native_schema.connect() as connection:
        assert set(_module()._TABLES) <= set(inspect(connection).get_table_names())

    # Reclaim this round trip's instant-DROP overhead so the test is
    # repeatable.  ``FORCE`` is a null rebuild: no column, index, constraint or
    # row changes, so it cannot mask a schema defect a later assertion would
    # catch.
    with migrated_native_schema.begin() as connection:
        connection.execute(text("ALTER TABLE rag_chat_jobs FORCE"))
    with migrated_native_schema.connect() as connection:
        assert "answer_decision_json" in {
            column["name"] for column in inspect(connection).get_columns("rag_chat_jobs")
        }

@pytest.mark.non_rag_mariadb
def test_library_orm_columns_match_the_fresh_mariadb_head(migrated_native_schema) -> None:
    from scr.DB.models.rag_library import (
        RagLibraryAudit, RagLibraryJob, RagLibraryNode, RagLibraryResource,
        RagLibrarySearchLease, RagLibraryVersion,
    )

    models = (RagLibraryNode, RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibraryAudit, RagLibrarySearchLease)
    with migrated_native_schema.connect() as connection:
        inspector = inspect(connection)
        for model in models:
            actual = {column["name"]: column for column in inspector.get_columns(model.__tablename__)}
            expected = {column.name: column for column in model.__table__.columns}
            assert set(expected) == set(actual)
            for name, column in expected.items():
                assert actual[name]["nullable"] is column.nullable
                # SQLAlchemy's model type is the contract used by writers;
                # compare the dialect's concrete family, not merely a column
                # name list that could miss a mapped/DDL drift.
                expected_type = str(column.type.compile(dialect=connection.dialect)).upper()
                actual_type = str(actual[name]["type"]).upper()
                expected_type = expected_type.split(" COLLATE ", 1)[0]
                # Maria's inspector does not report fractional-second
                # precision even when the DDL declares DATETIME(6).  Keep
                # the family check strict for every other mapped type.
                if expected_type.startswith("DATETIME(") and actual_type == "DATETIME":
                    expected_type = "DATETIME"
                assert expected_type == actual_type, (model.__tablename__, name, expected_type, actual_type)


@pytest.mark.non_rag_mariadb
def test_library_orm_round_trip_preserves_resource_version_job_and_related_values(migrated_native_schema) -> None:
    """Commit/read back values through every library table, including nullable paths."""
    from sqlalchemy.orm import Session

    from scr.DB.models.base import utc_now
    from scr.DB.models.rag_library import (
        RagLibraryAudit, RagLibraryJob, RagLibraryNode, RagLibraryResource,
        RagLibrarySearchLease, RagLibraryVersion,
    )

    owner = "synthetic.student@example.invalid"
    now = utc_now()
    node_id, resource_id, version_id, job_id, audit_id, lease_id = (uuid4() for _ in range(6))
    with Session(migrated_native_schema) as session:
        node = RagLibraryNode(
            id=node_id, source_system="motc", source_id="program-course-row", source_context="program-id",
            local_alias="course/local", kind="course", title="Source course", display_title="Local course",
            course_ref="course/ref", course_source_id="course-id", study_level=2, semester_ref="semester-1",
        )
        resource = RagLibraryResource(
            id=resource_id, scope="private", owner_user_id=owner, course_ref="course/ref", chapter_ref="chapter/ref",
            title="Arabic \u0645\u0630\u0643\u0631\u0629", idempotency_key="safe-key", request_digest="a" * 64,
            active_version_id=version_id, publication_state="private", created_by_user_id=owner,
        )
        version = RagLibraryVersion(
            id=version_id, resource_id=resource_id, version_number=1, state="active", extracted_text="verified text",
            text_digest="b" * 64, original_digest="c" * 64, original_relative_path="private/resource/version.bin",
            source_name="notes.txt", source_media_type="text/plain", source_kind="file", source_url=None,
            idempotency_key="replace-key", request_digest="e" * 64,
            extraction_manifest='{"chunks":[{"i":0,"page":1,"text":"verified text"}]}', original_retention="private",
            indexed_text_digest="b" * 64, index_verified_at=now, original_deleted_at=None,
            created_by_user_id=owner, approved_by_user_id=None, approved_at=None,
        )
        job = RagLibraryJob(
            id=job_id, job_key="d" * 64, resource_id=resource_id, version_id=version_id, kind="index", state="pending",
            attempts=0, max_attempts=3, lease_fence=0, lease_expires_at=None, available_at=now, failure_code=None,
            request_id="request-123", trace_id="1" * 32,
            traceparent="00-" + "1" * 32 + "-" + "2" * 16 + "-01", completed_at=None,
        )
        audit = RagLibraryAudit(id=audit_id, resource_id=resource_id, version_id=version_id, node_id=node_id, actor_user_id=owner, action="resource_created")
        lease = RagLibrarySearchLease(id=lease_id, resource_id=resource_id, version_id=version_id, holder="search-holder", expires_at=now + timedelta(minutes=1))
        # The intentionally relationship-free models keep core writes
        # explicit; flush each FK parent before dependent fixture rows.
        session.add_all((node, resource))
        session.flush()
        session.add(version)
        session.flush()
        session.add_all((job, audit, lease))
        session.commit()

    with Session(migrated_native_schema) as session:
        node = session.get(RagLibraryNode, node_id)
        resource = session.get(RagLibraryResource, resource_id)
        version = session.get(RagLibraryVersion, version_id)
        job = session.get(RagLibraryJob, job_id)
        audit = session.get(RagLibraryAudit, audit_id)
        lease = session.get(RagLibrarySearchLease, lease_id)
        assert node is not None and (node.source_system, node.source_id, node.source_context, node.local_alias, node.kind, node.title, node.display_title, node.course_ref, node.course_source_id, node.study_level, node.semester_ref, node.parent_id) == ("motc", "program-course-row", "program-id", "course/local", "course", "Source course", "Local course", "course/ref", "course-id", 2, "semester-1", None)
        assert resource is not None and (resource.scope, resource.owner_user_id, resource.course_ref, resource.chapter_ref, resource.title, resource.idempotency_key, resource.request_digest, resource.active_version_id, resource.publication_state, resource.created_by_user_id) == ("private", owner, "course/ref", "chapter/ref", "Arabic \u0645\u0630\u0643\u0631\u0629", "safe-key", "a" * 64, version_id, "private", owner)
        assert version is not None and (version.resource_id, version.version_number, version.state, version.extracted_text, version.text_digest, version.original_digest, version.original_relative_path, version.source_name, version.source_media_type, version.source_kind, version.source_url, version.idempotency_key, version.request_digest, version.extraction_manifest, version.original_retention, version.indexed_text_digest, version.original_deleted_at, version.created_by_user_id, version.approved_by_user_id, version.approved_at) == (resource_id, 1, "active", "verified text", "b" * 64, "c" * 64, "private/resource/version.bin", "notes.txt", "text/plain", "file", None, "replace-key", "e" * 64, '{"chunks":[{"i":0,"page":1,"text":"verified text"}]}', "private", "b" * 64, None, owner, None, None)
        assert job is not None and (job.job_key, job.resource_id, job.version_id, job.kind, job.state, job.attempts, job.max_attempts, job.lease_fence, job.lease_expires_at, job.failure_code, job.request_id, job.trace_id, job.traceparent, job.completed_at) == ("d" * 64, resource_id, version_id, "index", "pending", 0, 3, 0, None, None, "request-123", "1" * 32, "00-" + "1" * 32 + "-" + "2" * 16 + "-01", None)
        assert audit is not None and (audit.resource_id, audit.version_id, audit.node_id, audit.actor_user_id, audit.action) == (resource_id, version_id, node_id, owner, "resource_created")
        assert lease is not None and (lease.resource_id, lease.version_id, lease.holder) == (resource_id, version_id, "search-holder")
