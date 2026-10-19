"""Safely switch one isolated fixture resource to an already-indexed hybrid version.

This is deliberately a test-only operational tool.  It is not a route, does
not stage/reindex content, and is hard-restricted to ``raven.localhost``
fixture identities.  It is intended solely to compare already verified dense
and hybrid fixtures while preserving the original dense pointer for CAS-safe
restoration.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
import re
import stat
from typing import Any
from uuid import UUID

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from scr.DB.models import (
    RagLibraryJob,
    RagLibraryResource,
    RagLibrarySearchLease,
    RagLibraryVersion,
)
from scr.DB.models.base import utc_now
from scr.stores.library.audit_log import queue_library_audit
from scr.stores.library.hybrid_qdrant import (
    HYBRID_INDEX_PROFILE,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    LibraryHybridQdrantStore,
)
from scr.stores.library.pipeline import deterministic_point_id

_FIXTURE_SITE = "raven.localhost"
_FIXTURE_OWNER = re.compile(r"^rag-library-cohort-20261001-[a-z0-9-]+@example\.invalid$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_RECEIPT_VERSION = 1


class FixtureActivationError(RuntimeError):
    """The requested isolated fixture state is not safe to change."""


@dataclass(frozen=True, slots=True)
class FixtureProof:
    site: str
    owner_user_id: str
    scope: str
    course_ref: str
    chapter_ref: str | None
    resource_id: UUID
    dense_version_id: UUID
    hybrid_version_id: UUID
    expected_original_digest: str
    expected_text_digest: str
    expected_manifest_digest: str


@dataclass(frozen=True, slots=True)
class ActivationReceipt:
    format_version: int
    action: str
    created_at: str
    proof: dict[str, object]
    prior_active_version_id: str
    prior_dense_state: str
    prior_hybrid_state: str
    audit_action: str


def _require_uuid(value: object, field: str) -> UUID:
    if not isinstance(value, str):
        raise FixtureActivationError(f"fixture {field} is invalid")
    try:
        return UUID(value)
    except ValueError as error:
        raise FixtureActivationError(f"fixture {field} is invalid") from error


def _require_digest(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise FixtureActivationError(f"fixture {field} is invalid")
    return value


def load_fixture_proof(path: Path) -> FixtureProof:
    """Load an explicit, non-secret fixture mapping without accepting extras."""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise FixtureActivationError("fixture proof cannot be read") from error
    if not isinstance(raw, dict) or set(raw) != {
        "site", "owner_user_id", "scope", "course_ref", "chapter_ref", "resource_id",
        "dense_version_id", "hybrid_version_id", "expected_original_digest",
        "expected_text_digest", "expected_manifest_digest",
    }:
        raise FixtureActivationError("fixture proof fields are invalid")
    site = raw["site"]
    owner = raw["owner_user_id"]
    scope = raw["scope"]
    course = raw["course_ref"]
    chapter = raw["chapter_ref"]
    if site != _FIXTURE_SITE or not isinstance(owner, str) or not _FIXTURE_OWNER.fullmatch(owner):
        raise FixtureActivationError("fixture site or owner is not permitted")
    if scope not in {"public", "private"}:
        raise FixtureActivationError("fixture scope is invalid")
    if not isinstance(course, str) or not course or len(course) > 255:
        raise FixtureActivationError("fixture course is invalid")
    if chapter is not None and (not isinstance(chapter, str) or not chapter or len(chapter) > 255):
        raise FixtureActivationError("fixture chapter is invalid")
    return FixtureProof(
        site=site,
        owner_user_id=owner,
        scope=scope,
        course_ref=course,
        chapter_ref=chapter,
        resource_id=_require_uuid(raw["resource_id"], "resource_id"),
        dense_version_id=_require_uuid(raw["dense_version_id"], "dense_version_id"),
        hybrid_version_id=_require_uuid(raw["hybrid_version_id"], "hybrid_version_id"),
        expected_original_digest=_require_digest(raw["expected_original_digest"], "expected_original_digest"),
        expected_text_digest=_require_digest(raw["expected_text_digest"], "expected_text_digest"),
        expected_manifest_digest=_require_digest(raw["expected_manifest_digest"], "expected_manifest_digest"),
    )


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _write_new_receipt(path: Path, receipt: ActivationReceipt) -> None:
    """Durably record the exact restoration target before changing SQL state."""

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as error:
        raise FixtureActivationError("fixture receipt already exists") from error
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(_canonical_json(asdict(receipt)))
            handle.flush()
            os.fsync(handle.fileno())
        if stat.S_IMODE(path.stat().st_mode) != 0o600:
            raise FixtureActivationError("fixture receipt permissions are invalid")
        # A receipt is the recovery authority.  Persist its directory entry as
        # well as the file contents before the later SQL pointer mutation.
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _assert_immutable_version_matches_proof(
    version: RagLibraryVersion, proof: FixtureProof, *, label: str,
) -> None:
    """Require dense and hybrid pointers to describe the same retained source."""

    if (
        version.original_digest != proof.expected_original_digest
        or version.text_digest != proof.expected_text_digest
        or version.indexed_text_digest != proof.expected_text_digest
        or version.index_verified_at is None
        or sha256((version.extraction_manifest or "").encode("utf-8")).hexdigest()
        != proof.expected_manifest_digest
    ):
        raise FixtureActivationError(f"fixture {label} content proof is invalid")
    # Digest columns alone are not enough for a recovery authority: parse and
    # hash the retained snapshot body with the same code used for reindexing.
    try:
        _manifest_chunks(version, proof.expected_manifest_digest)
    except FixtureActivationError as error:
        raise FixtureActivationError(f"fixture {label} content proof is invalid") from error


def _assert_isolated_fixture_database(session: Session) -> None:
    """Hard-bind an apply operation to the explicitly identified local fixture DB.

    The URL is private configuration, so the expected database name is supplied
    separately by the isolated runtime.  The Frappe catalog and marker users
    are then checked in that schema; this refuses a look-alike application DB.
    """

    expected_database = os.getenv("RAVEN_ISOLATED_FIXTURE_DATABASE_NAME", "").strip()
    actual_database = session.scalar(text("SELECT DATABASE()"))
    if not expected_database or not isinstance(actual_database, str) or actual_database != expected_database:
        raise FixtureActivationError("fixture database identity is not approved")
    doctypes = session.execute(text("""
        SELECT name, module, description, custom
        FROM `tabDocType`
        WHERE name IN ('Program Enrollment', 'Program Enrollment Course', 'Student')
    """)).mappings().all()
    expected_doctypes = {
        "Program Enrollment", "Program Enrollment Course", "Student",
    }
    if {
        row["name"] for row in doctypes
    } != expected_doctypes or any(
        row["module"] != "Raven Chat Bridge"
        or row["description"] != "RAG library isolated test catalog"
        or int(row["custom"] or 0) != 1
        for row in doctypes
    ):
        raise FixtureActivationError("fixture database marker is invalid")
    users = session.execute(text("""
        SELECT name
        FROM `tabUser`
        WHERE name IN (
          'rag-library-cohort-20261001-moderator@example.invalid',
          'rag-library-cohort-20261001-student-1@example.invalid'
        )
    """)).mappings().all()
    expected_users = {
        "rag-library-cohort-20261001-moderator@example.invalid",
        "rag-library-cohort-20261001-student-1@example.invalid",
    }
    if {
        row["name"] for row in users
    } != expected_users:
        raise FixtureActivationError("fixture database marker is invalid")


def _manifest_chunks(version: RagLibraryVersion, expected_digest: str) -> list[dict[str, object]]:
    """Parse the exact retained snapshot through the production manifest parser."""

    manifest = version.extraction_manifest
    if not isinstance(manifest, str) or sha256(manifest.encode("utf-8")).hexdigest() != expected_digest:
        raise FixtureActivationError("hybrid manifest digest is invalid")
    # Reuse the worker's immutable v2 parser.  The helper must not invent a
    # second interpretation of chunk boundaries or page provenance.
    from types import SimpleNamespace
    from scr.stores.library.pipeline import LibraryConflict, extract_retained_snapshot

    try:
        _, chunks = extract_retained_snapshot(SimpleNamespace(
            extracted_text=version.extracted_text,
            text_digest=version.text_digest,
            extraction_manifest=manifest,
        ))
    except (LibraryConflict, TypeError, ValueError) as error:
        raise FixtureActivationError("hybrid manifest chunks are invalid") from error
    return [{"i": chunk.index, "page": chunk.page, "text": chunk.text} for chunk in chunks]


def verify_hybrid_readback(*, proof: FixtureProof, resource: RagLibraryResource, version: RagLibraryVersion, store: LibraryHybridQdrantStore) -> None:
    """Require every deterministic hybrid point and immutable payload field."""

    chunks = _manifest_chunks(version, proof.expected_manifest_digest)
    collection = HYBRID_STUDENT_COLLECTION if resource.scope == "private" else HYBRID_UNIVERSITY_COLLECTION
    if resource.scope not in {"private", "public"}:
        raise FixtureActivationError("fixture resource scope is invalid")
    ids = [
        str(deterministic_point_id(collection_name=collection, version_id=version.id, chunk_index=index))
        for index in range(len(chunks))
    ]
    # This is exact-ID readback, never a query-based approximation or a write.
    points = store._client.retrieve(collection_name=collection, ids=ids, with_payload=True, with_vectors=False)
    actual = {str(point.id): dict(point.payload or {}) for point in points}
    if set(actual) != set(ids):
        raise FixtureActivationError("hybrid index readback is incomplete")
    for index, (point_id, chunk) in enumerate(zip(ids, chunks, strict=True)):
        payload = actual[point_id]
        expected = {
            "resource_id": str(resource.id),
            "version_id": str(version.id),
            "course_ref": proof.course_ref,
            "chapter_ref": proof.chapter_ref,
            "scope": resource.scope,
            "index_profile": HYBRID_INDEX_PROFILE,
            "extraction_manifest_digest": proof.expected_manifest_digest,
            "chunk_index": index,
            "page": chunk["page"],
            "text_digest": sha256(str(chunk["text"]).encode("utf-8")).hexdigest(),
        }
        if any(payload.get(name) != value for name, value in expected.items()):
            raise FixtureActivationError("hybrid index readback provenance is invalid")
        if payload.get("text") != chunk["text"]:
            raise FixtureActivationError("hybrid index readback text is invalid")
        if resource.scope == "private" and payload.get("owner_user_id") != proof.owner_user_id:
            raise FixtureActivationError("hybrid private readback owner is invalid")


def _locked_fixture(session: Session, proof: FixtureProof) -> tuple[RagLibraryResource, RagLibraryVersion, RagLibraryVersion]:
    resource = session.scalar(select(RagLibraryResource).where(RagLibraryResource.id == proof.resource_id).with_for_update())
    if resource is None or resource.scope != proof.scope:
        raise FixtureActivationError("fixture resource binding is invalid")
    if (
        (resource.scope == "private" and resource.owner_user_id != proof.owner_user_id)
        or (resource.scope == "public" and resource.created_by_user_id != proof.owner_user_id)
    ):
        raise FixtureActivationError("fixture resource binding is invalid")
    if resource.course_ref != proof.course_ref or resource.chapter_ref != proof.chapter_ref:
        raise FixtureActivationError("fixture resource course binding is invalid")
    versions = session.scalars(
        select(RagLibraryVersion).where(RagLibraryVersion.resource_id == resource.id).with_for_update()
    ).all()
    by_id = {version.id: version for version in versions}
    dense, hybrid = by_id.get(proof.dense_version_id), by_id.get(proof.hybrid_version_id)
    if dense is None or hybrid is None or resource.active_version_id != dense.id:
        raise FixtureActivationError("fixture version pointer is invalid")
    if dense.index_profile != "dense-v1" or dense.state != "active":
        raise FixtureActivationError("fixture dense version is not active")
    if hybrid.index_profile != HYBRID_INDEX_PROFILE or hybrid.state not in {"ready", "superseded"}:
        raise FixtureActivationError("fixture hybrid version is not verified")
    _assert_immutable_version_matches_proof(dense, proof, label="dense")
    _assert_immutable_version_matches_proof(hybrid, proof, label="hybrid")
    busy_job = session.scalar(
        select(RagLibraryJob.id).where(
            RagLibraryJob.resource_id == resource.id, RagLibraryJob.state.in_(("pending", "processing"))
        ).with_for_update()
    )
    if busy_job is not None:
        raise FixtureActivationError("fixture has live library work")
    now = utc_now()
    live_lease = session.scalar(
        select(RagLibrarySearchLease.id).where(
            RagLibrarySearchLease.resource_id == resource.id,
            RagLibrarySearchLease.expires_at > now,
        ).with_for_update()
    )
    if live_lease is not None:
        raise FixtureActivationError("fixture has a live search lease")
    return resource, dense, hybrid


def activate(*, session_factory: sessionmaker[Session], proof: FixtureProof, receipt_path: Path, readback_store: LibraryHybridQdrantStore) -> ActivationReceipt:
    """Preflight, write receipt, then atomically switch only an isolated fixture."""

    with session_factory.begin() as session:
        _assert_isolated_fixture_database(session)
        resource, dense, hybrid = _locked_fixture(session, proof)
        verify_hybrid_readback(proof=proof, resource=resource, version=hybrid, store=readback_store)
        receipt = ActivationReceipt(
            format_version=_RECEIPT_VERSION,
            action="activate_hybrid_fixture",
            created_at=datetime.now(timezone.utc).isoformat(),
            proof={key: str(value) if isinstance(value, UUID) else value for key, value in asdict(proof).items()},
            prior_active_version_id=str(dense.id),
            prior_dense_state=dense.state,
            prior_hybrid_state=hybrid.state,
            audit_action="isolated_fixture_hybrid_activated",
        )
        _write_new_receipt(receipt_path, receipt)
        dense.state, hybrid.state, resource.active_version_id = "superseded", "active", hybrid.id
        # ``rag_library_audit`` was dropped in M8.2: the action is a
        # ``rag.library.audit`` log line once this transaction commits.
        queue_library_audit(
            session, actor_user_id=proof.owner_user_id, action=receipt.audit_action,
            resource_id=resource.id, version_id=hybrid.id,
        )
    return receipt


def restore(*, session_factory: sessionmaker[Session], receipt_path: Path) -> None:
    """CAS-restore the original dense pointer only if nobody changed this fixture."""

    try:
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        proof = load_fixture_proof_from_receipt(raw)
        receipt = ActivationReceipt(**raw)
    except (OSError, TypeError, ValueError) as error:
        raise FixtureActivationError("fixture receipt is invalid") from error
    with session_factory.begin() as session:
        _assert_isolated_fixture_database(session)
        resource, dense, hybrid = _locked_fixture_for_restore(session, proof, receipt)
        # The CAS used to read the latest ``rag_library_audit`` row; that
        # table was dropped in M8.2.  Every library mutation of this resource
        # writes a version or a job, so one created after the activation
        # receipt means the fixture changed and is never overwritten.
        activated_at = _receipt_time(receipt.created_at)
        newer_version = session.scalar(
            select(RagLibraryVersion.id).where(
                RagLibraryVersion.resource_id == resource.id, RagLibraryVersion.created_at > activated_at,
            ).limit(1)
        )
        newer_job = session.scalar(
            select(RagLibraryJob.id).where(
                RagLibraryJob.resource_id == resource.id, RagLibraryJob.created_at > activated_at,
            ).limit(1)
        )
        if newer_version is not None or newer_job is not None:
            raise FixtureActivationError("fixture changed after activation; restore refused")
        hybrid.state, dense.state, resource.active_version_id = receipt.prior_hybrid_state, receipt.prior_dense_state, dense.id
        queue_library_audit(
            session, actor_user_id=proof.owner_user_id, action="isolated_fixture_dense_restored",
            resource_id=resource.id, version_id=dense.id,
        )


def _receipt_time(value: object) -> datetime:
    """The receipt's aware UTC timestamp as the naive UTC the database stores."""

    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as error:
        raise FixtureActivationError("fixture receipt is invalid") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise FixtureActivationError("fixture receipt is invalid")
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def load_fixture_proof_from_receipt(raw: object) -> FixtureProof:
    if not isinstance(raw, dict) or raw.get("format_version") != _RECEIPT_VERSION or raw.get("action") != "activate_hybrid_fixture":
        raise FixtureActivationError("fixture receipt is invalid")
    proof = raw.get("proof")
    if not isinstance(proof, dict):
        raise FixtureActivationError("fixture receipt is invalid")
    # Build directly so restoration does not touch the original mutable mapping.
    if set(proof) != {
        "site", "owner_user_id", "scope", "course_ref", "chapter_ref", "resource_id",
        "dense_version_id", "hybrid_version_id", "expected_original_digest",
        "expected_text_digest", "expected_manifest_digest",
    }:
        raise FixtureActivationError("fixture receipt is invalid")
    try:
        parsed = FixtureProof(
            site=str(proof["site"]), owner_user_id=str(proof["owner_user_id"]),
            scope=str(proof["scope"]), course_ref=str(proof["course_ref"]), chapter_ref=proof["chapter_ref"],
            resource_id=UUID(str(proof["resource_id"])), dense_version_id=UUID(str(proof["dense_version_id"])),
            hybrid_version_id=UUID(str(proof["hybrid_version_id"])),
            expected_original_digest=_require_digest(proof["expected_original_digest"], "expected_original_digest"),
            expected_text_digest=_require_digest(proof["expected_text_digest"], "expected_text_digest"),
            expected_manifest_digest=_require_digest(proof["expected_manifest_digest"], "expected_manifest_digest"),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise FixtureActivationError("fixture receipt is invalid") from error
    if (
        parsed.site != _FIXTURE_SITE
        or not _FIXTURE_OWNER.fullmatch(parsed.owner_user_id)
        or parsed.scope not in {"public", "private"}
        or not parsed.course_ref
        or (parsed.chapter_ref is not None and (not isinstance(parsed.chapter_ref, str) or not parsed.chapter_ref))
    ):
        raise FixtureActivationError("fixture receipt is invalid")
    return parsed


def _locked_fixture_for_restore(session: Session, proof: FixtureProof, receipt: ActivationReceipt) -> tuple[RagLibraryResource, RagLibraryVersion, RagLibraryVersion]:
    resource = session.scalar(select(RagLibraryResource).where(RagLibraryResource.id == proof.resource_id).with_for_update())
    if resource is None or resource.scope != proof.scope:
        raise FixtureActivationError("fixture resource binding is invalid")
    if (
        (resource.scope == "private" and resource.owner_user_id != proof.owner_user_id)
        or (resource.scope == "public" and resource.created_by_user_id != proof.owner_user_id)
        or resource.course_ref != proof.course_ref
        or resource.chapter_ref != proof.chapter_ref
    ):
        raise FixtureActivationError("fixture restore binding is invalid")
    versions = session.scalars(select(RagLibraryVersion).where(RagLibraryVersion.resource_id == resource.id).with_for_update()).all()
    by_id = {version.id: version for version in versions}
    dense, hybrid = by_id.get(proof.dense_version_id), by_id.get(proof.hybrid_version_id)
    if dense is None or hybrid is None:
        raise FixtureActivationError("fixture restore versions are invalid")
    if dense.index_profile != "dense-v1" or hybrid.index_profile != HYBRID_INDEX_PROFILE:
        raise FixtureActivationError("fixture restore provenance is invalid")
    _assert_immutable_version_matches_proof(dense, proof, label="dense")
    _assert_immutable_version_matches_proof(hybrid, proof, label="hybrid")
    if (
        receipt.prior_active_version_id != str(dense.id)
        or receipt.prior_dense_state != "active"
        or receipt.prior_hybrid_state not in {"ready", "superseded"}
    ):
        raise FixtureActivationError("fixture receipt does not preserve the exact dense target")
    if resource.active_version_id != hybrid.id or dense.state != "superseded" or hybrid.state != "active":
        raise FixtureActivationError("fixture changed after activation; restore refused")
    busy_job = session.scalar(
        select(RagLibraryJob.id).where(
            RagLibraryJob.resource_id == resource.id, RagLibraryJob.state.in_(("pending", "processing"))
        ).with_for_update()
    )
    if busy_job is not None:
        raise FixtureActivationError("fixture has live library work")
    live_lease = session.scalar(
        select(RagLibrarySearchLease.id).where(
            RagLibrarySearchLease.resource_id == resource.id, RagLibrarySearchLease.expires_at > utc_now(),
        ).with_for_update()
    )
    if live_lease is not None:
        raise FixtureActivationError("fixture has a live search lease")
    return resource, dense, hybrid


def _database_url_from_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise FixtureActivationError(f"{name} is required")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("activate", "restore"))
    parser.add_argument("--proof", type=Path, help="0600 fixture proof JSON required for activate")
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--database-url-env", default="RAVEN_ISOLATED_TEST_DATABASE_URL")
    parser.add_argument("--apply", action="store_true", help="perform the requested test-only mutation")
    args = parser.parse_args(argv)
    if not args.apply:
        raise FixtureActivationError("refusing mutation without --apply")
    engine = create_engine(_database_url_from_env(args.database_url_env), future=True)
    factories = sessionmaker(engine, expire_on_commit=False)
    store = LibraryHybridQdrantStore()
    try:
        if args.action == "activate":
            if args.proof is None:
                raise FixtureActivationError("--proof is required for activate")
            activate(session_factory=factories, proof=load_fixture_proof(args.proof), receipt_path=args.receipt, readback_store=store)
        else:
            restore(session_factory=factories, receipt_path=args.receipt)
    finally:
        store.close()
        engine.dispose()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FixtureActivationError as error:
        raise SystemExit(f"fixture activation refused: {error}")
