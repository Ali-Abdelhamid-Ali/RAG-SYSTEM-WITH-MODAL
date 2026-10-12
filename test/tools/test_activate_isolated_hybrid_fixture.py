from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.fixture(scope="module")
def helper_module():
    path = Path(__file__).resolve().parents[2] / "tools" / "activate_isolated_hybrid_fixture.py"
    spec = importlib.util.spec_from_file_location("isolated_hybrid_fixture", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _proof(*, scope: str = "private") -> dict[str, object]:
    return {
        "site": "raven.localhost",
        "owner_user_id": "rag-library-cohort-20261001-student-1@example.invalid",
        "scope": scope,
        "course_ref": "course/" + "a" * 64,
        "chapter_ref": "academic:fixture",
        "resource_id": str(uuid4()),
        "dense_version_id": str(uuid4()),
        "hybrid_version_id": str(uuid4()),
        "expected_original_digest": "1" * 64,
        "expected_text_digest": "2" * 64,
        "expected_manifest_digest": "3" * 64,
    }


def test_fixture_proof_requires_exact_isolated_owner_scope_and_fields(helper_module, tmp_path) -> None:
    path = tmp_path / "proof.json"
    path.write_text(json.dumps(_proof()), encoding="utf-8")
    proof = helper_module.load_fixture_proof(path)
    assert proof.site == "raven.localhost"
    assert proof.scope == "private"

    invalid = _proof()
    invalid["site"] = "production.example"
    path.write_text(json.dumps(invalid), encoding="utf-8")
    with pytest.raises(helper_module.FixtureActivationError, match="not permitted"):
        helper_module.load_fixture_proof(path)

    invalid = _proof()
    invalid["unexpected"] = True
    path.write_text(json.dumps(invalid), encoding="utf-8")
    with pytest.raises(helper_module.FixtureActivationError, match="fields are invalid"):
        helper_module.load_fixture_proof(path)


def test_receipt_is_new_mode_600_and_preserves_restoration_proof(helper_module, tmp_path) -> None:
    proof = helper_module.load_fixture_proof_from_receipt({
        "format_version": 1,
        "action": "activate_hybrid_fixture",
        "proof": _proof(scope="public"),
    })
    receipt = helper_module.ActivationReceipt(
        format_version=1,
        action="activate_hybrid_fixture",
        created_at="2026-10-03T12:00:00+00:00",
        proof={key: str(value) for key, value in helper_module.asdict(proof).items()},
        prior_active_version_id=str(proof.dense_version_id),
        prior_dense_state="active",
        prior_hybrid_state="superseded",
        audit_action="isolated_fixture_hybrid_activated",
    )
    path = tmp_path / "receipt.json"
    helper_module._write_new_receipt(path, receipt)
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(helper_module.FixtureActivationError, match="already exists"):
        helper_module._write_new_receipt(path, receipt)
    restored = helper_module.load_fixture_proof_from_receipt(json.loads(path.read_text(encoding="utf-8")))
    assert restored == proof


def test_hybrid_readback_rejects_payload_text_that_does_not_match_manifest(helper_module) -> None:
    """A copied digest cannot authorize a different Qdrant payload body."""

    from datetime import UTC, datetime
    from hashlib import sha256

    from scr.DB.models import RagLibraryResource, RagLibraryVersion
    from scr.stores.library.hybrid_qdrant import HYBRID_STUDENT_COLLECTION
    from scr.stores.library.pipeline import deterministic_point_id

    resource_id = uuid4()
    version_id = uuid4()
    text = "immutable fixture chunk"
    manifest = json.dumps({"format": "library-extraction-v2", "chunks": [{"index": 0, "page": 0, "text": text}]}, separators=(",", ":"))
    proof = helper_module.FixtureProof(
        site="raven.localhost",
        owner_user_id="rag-library-cohort-20261001-student-1@example.invalid",
        scope="private",
        course_ref="course/" + "a" * 64,
        chapter_ref=None,
        resource_id=resource_id,
        dense_version_id=uuid4(),
        hybrid_version_id=version_id,
        expected_original_digest="1" * 64,
        expected_text_digest=sha256(text.encode("utf-8")).hexdigest(),
        expected_manifest_digest=sha256(manifest.encode("utf-8")).hexdigest(),
    )
    resource = RagLibraryResource(
        id=resource_id,
        scope="private",
        owner_user_id=proof.owner_user_id,
        created_by_user_id=proof.owner_user_id,
        course_ref=proof.course_ref,
        chapter_ref=None,
        title="fixture",
    )
    version = RagLibraryVersion(
        id=version_id,
        resource_id=resource_id,
        version_number=2,
        state="superseded",
        source_kind="file",
        original_retention="private",
        created_by_user_id=proof.owner_user_id,
        original_digest=proof.expected_original_digest,
        extracted_text=text,
        text_digest=proof.expected_text_digest,
        indexed_text_digest=proof.expected_text_digest,
        index_verified_at=datetime.now(UTC),
        extraction_manifest=manifest,
        index_profile="hybrid-v1",
    )
    point_id = str(deterministic_point_id(
        collection_name=HYBRID_STUDENT_COLLECTION, version_id=version_id, chunk_index=0,
    ))
    payload = {
        "resource_id": str(resource_id), "version_id": str(version_id),
        "course_ref": proof.course_ref, "chapter_ref": None, "scope": "private",
        "index_profile": "hybrid-v1", "extraction_manifest_digest": proof.expected_manifest_digest,
        "chunk_index": 0, "page": 0, "text_digest": sha256(text.encode("utf-8")).hexdigest(),
        # Preserve the original digest while replacing the payload body.
        "text": "different payload text", "owner_user_id": proof.owner_user_id,
    }

    class _Point:
        def __init__(self, point_id: str, point_payload: dict[str, object]) -> None:
            self.id = point_id
            self.payload = point_payload

    class _Client:
        def retrieve(self, **_kwargs):
            return [_Point(point_id, payload)]

    class _Store:
        _client = _Client()

    with pytest.raises(helper_module.FixtureActivationError, match="readback text"):
        helper_module.verify_hybrid_readback(proof=proof, resource=resource, version=version, store=_Store())


def test_dense_and_hybrid_must_share_the_same_immutable_content_proof(helper_module) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    proof = helper_module.FixtureProof(
        site="raven.localhost",
        owner_user_id="rag-library-cohort-20261001-student-1@example.invalid",
        scope="private",
        course_ref="course/" + "a" * 64,
        chapter_ref=None,
        resource_id=uuid4(), dense_version_id=uuid4(), hybrid_version_id=uuid4(),
        expected_original_digest="1" * 64,
        expected_text_digest="2" * 64,
        expected_manifest_digest="3" * 64,
    )
    # A synthetic mismatched dense version must fail before any pointer swap.
    version = SimpleNamespace(
        original_digest="f" * 64, text_digest=proof.expected_text_digest,
        indexed_text_digest=proof.expected_text_digest, index_verified_at=datetime.now(UTC),
        extraction_manifest="",
    )
    with pytest.raises(helper_module.FixtureActivationError, match="dense content proof"):
        helper_module._assert_immutable_version_matches_proof(version, proof, label="dense")


def test_isolated_database_guard_requires_explicit_name_and_fixture_markers(helper_module, monkeypatch) -> None:
    class _Rows:
        def __init__(self, rows): self._rows = rows
        def mappings(self): return self
        def all(self): return self._rows

    class _Session:
        def __init__(self, database: str, doctypes, users):
            self.database, self.doctypes, self.users = database, doctypes, users
        def scalar(self, _statement): return self.database
        def execute(self, statement):
            rendered = str(statement)
            return _Rows(self.doctypes if "tabDocType" in rendered else self.users)

    doctypes = [
        {"name": name, "module": "Raven Chat Bridge", "description": "RAG library isolated test catalog", "custom": 1}
        for name in ("Program Enrollment", "Program Enrollment Course", "Student")
    ]
    users = [
        {"name": name}
        for name in (
            "rag-library-cohort-20261001-moderator@example.invalid",
            "rag-library-cohort-20261001-student-1@example.invalid",
        )
    ]
    monkeypatch.setenv("RAVEN_ISOLATED_FIXTURE_DATABASE_NAME", "isolated_fixture")
    helper_module._assert_isolated_fixture_database(_Session("isolated_fixture", doctypes, users))
    with pytest.raises(helper_module.FixtureActivationError, match="database identity"):
        helper_module._assert_isolated_fixture_database(_Session("other", doctypes, users))
    with pytest.raises(helper_module.FixtureActivationError, match="database marker"):
        helper_module._assert_isolated_fixture_database(_Session("isolated_fixture", doctypes[:-1], users))


def test_guarded_mariadb_activation_restore_cas_and_live_work_refusal(
    helper_module, migrated_native_schema, monkeypatch, tmp_path,
) -> None:
    """Exercise pointer swaps only in the explicitly guarded disposable schema."""

    from datetime import timedelta
    from hashlib import sha256

    from sqlalchemy import text
    from sqlalchemy.orm import Session, sessionmaker

    from scr.DB.models import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
    from scr.DB.models.base import utc_now
    from scr.stores.library.hybrid_qdrant import HYBRID_STUDENT_COLLECTION
    from scr.stores.library.pipeline import deterministic_point_id

    owner = "rag-library-cohort-20261001-student-1@example.invalid"
    course = "course/" + "a" * 64
    resource_id, dense_id, hybrid_id = uuid4(), uuid4(), uuid4()
    immutable_text = "guarded immutable chunk"
    manifest = json.dumps({"format": "library-extraction-v2", "chunks": [{"index": 0, "page": 0, "text": immutable_text}]}, separators=(",", ":"))
    manifest_digest = sha256(manifest.encode("utf-8")).hexdigest()
    proof = helper_module.FixtureProof(
        site="raven.localhost", owner_user_id=owner, scope="private", course_ref=course,
        chapter_ref=None, resource_id=resource_id, dense_version_id=dense_id, hybrid_version_id=hybrid_id,
        expected_original_digest="1" * 64, expected_text_digest=sha256(immutable_text.encode("utf-8")).hexdigest(),
        expected_manifest_digest=manifest_digest,
    )
    point_id = str(deterministic_point_id(
        collection_name=HYBRID_STUDENT_COLLECTION, version_id=hybrid_id, chunk_index=0,
    ))
    payload = {
        "resource_id": str(resource_id), "version_id": str(hybrid_id), "course_ref": course,
        "chapter_ref": None, "scope": "private", "index_profile": "hybrid-v1",
        "extraction_manifest_digest": manifest_digest, "chunk_index": 0, "page": 0,
        "text_digest": sha256(immutable_text.encode("utf-8")).hexdigest(), "text": immutable_text,
        "owner_user_id": owner,
    }

    class _Point:
        def __init__(self): self.id, self.payload = point_id, payload

    class _Client:
        def retrieve(self, **_kwargs): return [_Point()]

    class _Store:
        _client = _Client()

    factory = sessionmaker(migrated_native_schema, expire_on_commit=False)
    with migrated_native_schema.begin() as connection:
        database = connection.execute(text("SELECT DATABASE()")).scalar_one()
        connection.execute(text("CREATE TABLE IF NOT EXISTS `tabDocType` (name VARCHAR(140) PRIMARY KEY, module VARCHAR(140), description TEXT, custom TINYINT)"))
        connection.execute(text("DELETE FROM `tabDocType` WHERE name IN ('Program Enrollment', 'Program Enrollment Course', 'Student')"))
        connection.execute(text("INSERT INTO `tabDocType` (name, module, description, custom) VALUES "
                                "('Program Enrollment','Raven Chat Bridge','RAG library isolated test catalog',1),"
                                "('Program Enrollment Course','Raven Chat Bridge','RAG library isolated test catalog',1),"
                                "('Student','Raven Chat Bridge','RAG library isolated test catalog',1)"))
        connection.execute(text("INSERT IGNORE INTO tabUser (name) VALUES (:owner), (:moderator)"), {
            "owner": owner,
            "moderator": "rag-library-cohort-20261001-moderator@example.invalid",
        })
    monkeypatch.setenv("RAVEN_ISOLATED_FIXTURE_DATABASE_NAME", database)
    try:
        with factory.begin() as session:
            resource = RagLibraryResource(
                id=resource_id, scope="private", owner_user_id=owner, created_by_user_id=owner,
                course_ref=course, chapter_ref=None, title="fixture", active_version_id=dense_id,
            )
            common = dict(
                resource_id=resource_id, original_digest=proof.expected_original_digest,
                extracted_text=immutable_text, text_digest=proof.expected_text_digest,
                indexed_text_digest=proof.expected_text_digest, index_verified_at=utc_now(),
                extraction_manifest=manifest, source_kind="file",
                original_retention="private", created_by_user_id=owner,
            )
            session.add_all([
                resource,
                RagLibraryVersion(id=dense_id, version_number=1, state="active", index_profile="dense-v1", **common),
                RagLibraryVersion(id=hybrid_id, version_number=2, state="superseded", index_profile="hybrid-v1", **common),
            ])
        receipt = tmp_path / "activate.json"
        helper_module.activate(session_factory=factory, proof=proof, receipt_path=receipt, readback_store=_Store())
        with Session(migrated_native_schema) as session:
            resource = session.get(RagLibraryResource, resource_id)
            assert resource.active_version_id == hybrid_id
            assert session.get(RagLibraryVersion, dense_id).state == "superseded"
            assert session.get(RagLibraryVersion, hybrid_id).state == "active"
        helper_module.restore(session_factory=factory, receipt_path=receipt)
        with Session(migrated_native_schema) as session:
            resource = session.get(RagLibraryResource, resource_id)
            assert resource.active_version_id == dense_id
            assert session.get(RagLibraryVersion, dense_id).state == "active"
            assert session.get(RagLibraryVersion, hybrid_id).state == "superseded"

        # A pending job and then a live lease each block a new pointer swap.
        with factory.begin() as session:
            session.add(RagLibraryJob(
                id=uuid4(), job_key="a" * 64, resource_id=resource_id, version_id=dense_id,
                kind="index", state="pending", available_at=utc_now(),
            ))
        with pytest.raises(helper_module.FixtureActivationError, match="live library work"):
            helper_module.activate(session_factory=factory, proof=proof, receipt_path=tmp_path / "job.json", readback_store=_Store())
        with factory.begin() as session:
            session.execute(text("DELETE FROM rag_library_jobs WHERE resource_id=:resource_id"), {"resource_id": str(resource_id)})
            session.add(RagLibrarySearchLease(
                id=uuid4(), resource_id=resource_id, version_id=dense_id, holder="guarded-test",
                expires_at=utc_now() + timedelta(minutes=5),
            ))
        with pytest.raises(helper_module.FixtureActivationError, match="live search lease"):
            helper_module.activate(session_factory=factory, proof=proof, receipt_path=tmp_path / "lease.json", readback_store=_Store())
        with factory.begin() as session:
            session.execute(text("DELETE FROM rag_library_search_leases WHERE resource_id=:resource_id"), {"resource_id": str(resource_id)})

        # Restore refuses to overwrite a newer mutation after its own swap.
        cas_receipt = tmp_path / "cas.json"
        helper_module.activate(session_factory=factory, proof=proof, receipt_path=cas_receipt, readback_store=_Store())
        # ``rag_library_audit`` was dropped in M8.2: the newer mutation is
        # now a version staged after the activation receipt.
        with factory.begin() as session:
            session.add(RagLibraryVersion(
                id=uuid4(), resource_id=resource_id, version_number=3, state="staged", index_profile="hybrid-v1",
                original_retention="private", created_by_user_id=owner, created_at=utc_now(),
            ))
        with pytest.raises(helper_module.FixtureActivationError, match="changed after activation"):
            helper_module.restore(session_factory=factory, receipt_path=cas_receipt)
    finally:
        with migrated_native_schema.begin() as connection:
            connection.execute(text("DROP TABLE IF EXISTS `tabDocType`"))


def test_manifest_reader_accepts_the_retained_v2_index_and_null_page(helper_module) -> None:
    from hashlib import sha256
    from types import SimpleNamespace

    text = "control"
    manifest = json.dumps({"format": "library-extraction-v2", "chunks": [{"index": 0, "page": None, "text": text}]})
    version = SimpleNamespace(
        extraction_manifest=manifest, extracted_text=text,
        text_digest=sha256(text.encode("utf-8")).hexdigest(),
    )
    assert helper_module._manifest_chunks(version, sha256(manifest.encode("utf-8")).hexdigest()) == [
        {"i": 0, "page": None, "text": "control"},
    ]


def test_dense_snapshot_body_must_match_its_persisted_digest(helper_module) -> None:
    from hashlib import sha256
    from types import SimpleNamespace

    retained = "retained"
    stale = "stale"
    manifest = json.dumps({"format": "library-extraction-v2", "chunks": [{"index": 0, "page": 0, "text": retained}]})
    proof = helper_module.FixtureProof(
        site="raven.localhost", owner_user_id="rag-library-cohort-20261001-student-1@example.invalid",
        scope="private", course_ref="course/" + "a" * 64, chapter_ref=None,
        resource_id=uuid4(), dense_version_id=uuid4(), hybrid_version_id=uuid4(),
        expected_original_digest="1" * 64, expected_text_digest=sha256(retained.encode()).hexdigest(),
        expected_manifest_digest=sha256(manifest.encode()).hexdigest(),
    )
    version = SimpleNamespace(
        original_digest=proof.expected_original_digest, text_digest=proof.expected_text_digest,
        indexed_text_digest=proof.expected_text_digest, index_verified_at=object(),
        extraction_manifest=manifest, extracted_text=stale,
    )
    with pytest.raises(helper_module.FixtureActivationError, match="dense content proof"):
        helper_module._assert_immutable_version_matches_proof(version, proof, label="dense")
