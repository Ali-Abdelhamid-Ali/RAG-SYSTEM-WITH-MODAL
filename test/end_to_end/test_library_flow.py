"""Guarded real component integration for the isolated versioned library.

This opt-in test is deliberately narrower than a browser or university test.  It
uses the real signed FastAPI routes, the disposable MariaDB schema, the real
library identity resolver over a stubbed Raven bridge, the durable worker,
the isolated Qdrant collections,
and the signed BGE Gateway provider.  Its only synthetic inputs are two
marker Frappe identities and their uploaded fixture documents.  It never reads
or writes a university database, never creates collections, and removes only
its deterministic vector/version/original artifacts in ``finally``.  Raven is
stubbed: identity, roles and enrolment arrive through the same injected port
the API uses in production, so no Frappe table is created, read or written
here either.

Run only from a purpose-built container connected to the guarded MariaDB,
``raven-isolated`` Qdrant/Gateway network, and a mounted *read-only* API
keyring, with ``RAVEN_LIBRARY_REAL_E2E=1``.  The default suite skips it.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.integrations.library_access import (
    IsolatedLibraryRuntime,
    LibraryIdentityDenied,
    LibraryIdentityEvidence,
    RavenLibraryIdentityResolver,
)
from scr.integrations.service_auth import SignedServiceAuthMiddleware
from scr.routes import data, project
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
from scr.stores.library.contracts import AcademicNodeInput, LibraryAccessDenied, LibraryNotFound, canonical_course_ref
from scr.stores.library.core import LibraryRepository
from scr.stores.library.management import LibraryManagementService
from scr.stores.library.pipeline import LibraryIndexPipeline
from scr.stores.library.search_pipeline import LibraryPipelineReadiness, LibrarySearchPipeline
from scr.stores.library.qdrant import LibraryQdrantStore, STUDENT_COLLECTION, UNIVERSITY_COLLECTION
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.library.pipeline import extract_staged_file
from scr.stores.library.worker import LibraryWorker, LibraryWorkerRuntimeSettings, build_library_embedding_http_client


pytestmark = pytest.mark.non_rag_mariadb

_SITE = "library-e2e.test"
_PROGRAM = "synthetic-program"
_SEMESTER = "synthetic-semester"
_COURSE = "synthetic-course"
_COURSE_REF = canonical_course_ref(_PROGRAM, 2, _SEMESTER, _COURSE)
_CHAPTER = "chapter:library-e2e"
_STUDENT_A = "library.e2e.student.a@example.invalid"
_STUDENT_B = "library.e2e.student.b@example.invalid"
_MODERATOR = "library.e2e.moderator@example.invalid"
_MARKER = "library-e2e-20261001"


def _one_page_pdf(value: str) -> bytes:
    stream = f"BT /F1 18 Tf 72 720 Td ({value}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, item in enumerate(objects, start=1):
        offsets.append(len(content)); content.extend(f"{number} 0 obj\n".encode()); content.extend(item); content.extend(b"\nendobj\n")
    xref = len(content); content.extend(f"xref\n0 {len(objects)+1}\n".encode()); content.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]: content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(content)


class _ReplayStore:
    """Local signature replay boundary, distinct from the production Redis test."""

    def __init__(self) -> None:
        self._seen: set[str] = set()

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        assert ttl_seconds > 0
        if key in self._seen:
            return False
        self._seen.add(key)
        return True


def _require_real_e2e() -> None:
    if os.getenv("RAVEN_LIBRARY_REAL_E2E") != "1":
        pytest.skip("set RAVEN_LIBRARY_REAL_E2E=1 in the isolated test container")


def _signed_settings() -> tuple[ServiceAuthSettings, dict[ServicePurpose, ServiceKey]]:
    keys = {
        ServicePurpose.LIBRARY: ServiceKey("library-e2e", ServicePurpose.LIBRARY, _SITE, b"l" * 32),
        ServicePurpose.LIBRARY_ADMIN: ServiceKey("library-admin-e2e", ServicePurpose.LIBRARY_ADMIN, _SITE, b"a" * 32),
    }
    return (
        ServiceAuthSettings(
            mode="signed", environment="isolated", authority=_SITE,
            keys=tuple(keys.values()), replay_redis_url="redis://e2e-replay.invalid/0",
            allow_insecure_same_host_http=True,
        ),
        keys,
    )


class _StubRavenIdentity:
    """The Raven bridge's identity method, stubbed in process.

    This is the whole of what Raven is asked for: whether the identity is
    enabled, which roles it holds, and which program/course identifiers it is
    enrolled on.  Mapping those course identifiers to ``course_ref`` values
    stays in the resolver, against ``rag_library_nodes`` -- our own table in
    our own database -- so this stub cannot fake a curriculum.
    """

    def __init__(self) -> None:
        self.enrolled: dict[str, tuple[str, ...]] = {
            _STUDENT_A: (_COURSE,),
            _STUDENT_B: (_COURSE,),
        }
        self.roles: dict[str, tuple[str, ...]] = {
            _STUDENT_A: ("Student",),
            _STUDENT_B: ("Student",),
            _MODERATOR: ("Moderator",),
        }

    def withdraw(self, owner_user_id: str) -> None:
        """Model a withdrawn enrolment, as Raven would then report it."""

        self.enrolled[owner_user_id] = ()

    def fetch(self, owner_user_id: str) -> LibraryIdentityEvidence:
        if owner_user_id not in self.roles:
            raise LibraryIdentityDenied("library identity is not enabled")
        return LibraryIdentityEvidence(
            owner_user_id=owner_user_id,
            enabled=True,
            roles=frozenset(self.roles[owner_user_id]),
            program=_PROGRAM,
            course_source_ids=frozenset(self.enrolled.get(owner_user_id, ())),
            has_student_record=True,
        )

    # The rest of ``StudentIdentityPort``: the resolver takes only a typed port.
    def fetch_fresh(self, owner_user_id: str) -> LibraryIdentityEvidence:
        return self.fetch(owner_user_id)

    def authorize_lms_lessons(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        return frozenset()

    def close(self) -> None:
        return None


def _resolver(sessions, identity: _StubRavenIdentity) -> RavenLibraryIdentityResolver:
    return RavenLibraryIdentityResolver(sessions, identity_client=identity)


def _fixture_schema(engine) -> None:
    """Clear only this test's deterministic library artifacts.

    No Frappe table is created, seeded or deleted: identity no longer comes
    from the database at all.  A failed opt-in attempt may be interrupted
    before ``finally``, so the marker rows are cleared before being recreated;
    no broad deletion is permitted.
    """

    _cleanup_fixture_schema(engine)


def _cleanup_fixture_schema(engine) -> None:
    with engine.begin() as connection:
        identities = {"a": _STUDENT_A, "b": _STUDENT_B, "m": _MODERATOR}
        # Remove only library artifacts whose actor is one of this test's three
        # deterministic marker identities.  ``rag_library_audit`` was dropped
        # in M8.2 (audit events are log lines now), so there is no audit row
        # to clear and the table does not exist at the migrated head.
        connection.execute(text("DELETE FROM rag_library_resources WHERE created_by_user_id IN (:a,:b,:m)"), identities)
        connection.execute(text("DELETE FROM rag_library_nodes WHERE local_alias = :chapter"), {"chapter": _CHAPTER})
        connection.execute(text("DELETE FROM rag_library_nodes WHERE local_alias = :course"), {"course": f"course:{_MARKER}"})


def _import_catalog(sessions, moderator) -> None:
    with sessions() as session, session.begin():
        repository = LibraryRepository(session)
        repository.import_academic_node(actor=moderator, node=AcademicNodeInput(
            source_system="e2e", source_id=f"{_MARKER}-course", source_context=_PROGRAM,
            local_alias=f"course:{_MARKER}", kind="course", title="Synthetic course",
            course_source_id=_COURSE, course_ref=_COURSE_REF, study_level=2, semester_ref=_SEMESTER,
        ))
        repository.import_academic_node(actor=moderator, node=AcademicNodeInput(
            source_system="e2e", source_id=f"{_MARKER}-chapter", source_context=_COURSE_REF,
            local_alias=_CHAPTER, kind="chapter", title="Synthetic chapter", parent_alias=f"course:{_MARKER}",
            course_ref=_COURSE_REF, study_level=2, semester_ref=_SEMESTER,
        ))


def _multipart_request(*, path: str, fields: dict[str, str], filename: str, content: bytes, media_type: str) -> tuple[bytes, str]:
    request = httpx.Request("POST", f"http://{_SITE}{path}", data=fields, files={"file": (filename, content, media_type)})
    return request.read(), request.headers["content-type"]


def _headers(*, key: ServiceKey, purpose: ServicePurpose, owner: str, method: str, path: str, body: bytes, content_type: str | None = None) -> dict[str, str]:
    result = sign_http_request(
        ServiceAuthRequest(method=method, scheme="http", authority=_SITE, path=path, query="", headers={}, body=body),
        key=key, owner_user_id=owner, channel_id=None, nonce=uuid4().hex,
    )
    if content_type is not None:
        result["content-type"] = content_type
    return result


def _app(*, runtime, sessions, settings, replay) -> FastAPI:
    app = FastAPI()
    app.state.raven_service_auth_settings = settings
    app.state.raven_service_auth_replay_store = replay
    app.state.raven_chat_settings = SimpleNamespace(site=_SITE, service_token=None)
    app.state.rag_library_runtime = runtime
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=98_304)
    app.include_router(data.router, prefix="/v1")
    app.include_router(project.router, prefix="/v1")
    return app


def _authorized_search(runtime, search, *, owner, course_ref, chapter_refs=(), private_resource_ids=(), query, limit=8):
    """Lease SQL-authorized candidates, search them, release every lease.

    The retrieval-only ``POST /v1/nlp/search`` (no caller) was removed on
    2026-10-11; this is the same sequence it ran, called in process: the
    resolver-derived actor, ``acquire_search_candidates`` (where a foreign
    private resource is refused before any model request), the real search
    pipeline over those candidates only, and ``release_search_candidate``.
    Empty candidates return no hits without calling the embedder.
    """

    actor = runtime.identity_resolver.resolve(owner_user_id=owner)
    management = LibraryManagementService(runtime.session_factory)
    holder = str(uuid4())
    candidates = management.acquire_search_candidates(
        actor=actor, course_ref=course_ref, holder=holder,
        chapter_refs=frozenset(chapter_refs), private_resource_ids=frozenset(private_resource_ids),
    )
    try:
        if not candidates:
            return candidates, []
        hits = search.search(
            query=query, candidates=candidates, owner_user_id=actor.owner_user_id,
            deadline_seconds=120, per_version_limit=8, limit=limit,
        )
        return candidates, hits
    finally:
        for candidate in candidates:
            management.release_search_candidate(lease_id=candidate.lease.id, holder=holder)


@pytest.mark.skipif(os.getenv("RAVEN_LIBRARY_REAL_E2E") != "1", reason="explicit real BGE/Qdrant integration only")
def test_signed_library_files_cross_real_resolver_worker_bge_qdrant_and_isolation(migrated_native_schema, tmp_path) -> None:
    """Two signed uploads prove public approval, private ownership, retrieval, and isolation.

    The BGE Gateway and Qdrant are real isolated services.  The fixture uploads
    only tiny synthetic course text; vectors and content are never emitted in
    assertion output or logs.
    """

    _require_real_e2e()
    sessions = sessionmaker(bind=migrated_native_schema, autoflush=False, expire_on_commit=False)
    _fixture_schema(migrated_native_schema)
    qdrant = LibraryQdrantStore()
    originals = LibraryOriginalStore(tmp_path / "library-originals")
    embedder = None
    created_versions: list[tuple[str, UUID]] = []
    identity = _StubRavenIdentity()
    try:
        with sessions() as session, session.begin():
            moderator = _resolver(sessions, identity).resolve(owner_user_id=_MODERATOR)
        _import_catalog(sessions, moderator)
        resolver = _resolver(sessions, identity)
        runtime = IsolatedLibraryRuntime(session_factory=sessions, identity_resolver=resolver, original_store=originals)
        # This provider reads only the mounted isolated service-auth configuration.
        provider_settings = ServiceAuthSettings.from_environment()
        embedder = ModalBGEEmbeddingProvider(
            http_client=build_library_embedding_http_client(LibraryWorkerRuntimeSettings(
                poll_seconds=1, lease_seconds=720, embedding_timeout_seconds=660
            )),
            service_auth_settings=provider_settings,
        )
        readiness = LibraryPipelineReadiness(qdrant=qdrant, embedder=embedder)
        readiness.check_ready()  # non-mutating: collections must have been provisioned already.
        search = LibrarySearchPipeline(qdrant=qdrant, embedder=embedder)
        pipeline = LibraryIndexPipeline(originals=originals, qdrant=qdrant, embedder=embedder)
        worker = LibraryWorker(session_factory=sessions, pipeline=pipeline, originals=originals, qdrant=qdrant, lease_seconds=720)
        settings, keys = _signed_settings()
        app = _app(runtime=runtime, sessions=sessions, settings=settings, replay=_ReplayStore())

        public_bytes = b"Known public answer: synthetic anatomy page one."
        private_bytes = b"Known private answer: synthetic student note."
        public_bytes = _one_page_pdf("Known public answer: synthetic anatomy page one.")
        public_body, public_type = _multipart_request(path="/v1/admin/academic-resources", fields={
            "course_ref": _COURSE_REF, "chapter_ref": _CHAPTER, "title": "Public note", "idempotency_key": "public-e2e-key-0001",
        }, filename="public.pdf", content=public_bytes, media_type="application/pdf")
        private_body, private_type = _multipart_request(path="/v1/data/documents", fields={
            "course_ref": _COURSE_REF, "title": "Private note", "idempotency_key": "private-e2e-key-0001",
        }, filename="private.txt", content=private_bytes, media_type="text/plain")

        with TestClient(app, base_url=f"http://{_SITE}") as client:
            public = client.post("/v1/admin/academic-resources", content=public_body, headers=_headers(key=keys[ServicePurpose.LIBRARY_ADMIN], purpose=ServicePurpose.LIBRARY_ADMIN, owner=_MODERATOR, method="POST", path="/v1/admin/academic-resources", body=public_body, content_type=public_type))
            private = client.post("/v1/data/documents", content=private_body, headers=_headers(key=keys[ServicePurpose.LIBRARY], purpose=ServicePurpose.LIBRARY, owner=_STUDENT_A, method="POST", path="/v1/data/documents", body=private_body, content_type=private_type))
            assert public.status_code == 202, public.json()
            assert private.status_code == 202, private.json()
            public_data, private_data = public.json(), private.json()
            public_resource, public_version = UUID(public_data["resource_id"]), UUID(public_data["version_id"])
            private_resource, private_version = UUID(private_data["resource_id"]), UUID(private_data["version_id"])
            created_versions.extend(((UNIVERSITY_COLLECTION, public_version), (STUDENT_COLLECTION, private_version)))

            # An unpublished public source is absent before invoking BGE search:
            # SQL authorization leases no candidate, so no query is embedded.
            unpublished_candidates, unpublished = _authorized_search(
                runtime, search, owner=_STUDENT_A, course_ref=_COURSE_REF, chapter_refs=(_CHAPTER,),
                query="known public answer",
            )
            assert unpublished_candidates == [] and unpublished == []

            assert worker.run_once().outcome == "completed"
            assert worker.run_once().outcome == "completed"

            approval_body = __import__("json").dumps({"published": True, "version_id": str(public_version)}, separators=(",", ":")).encode()
            approval = client.patch(f"/v1/admin/academic-resources/{public_resource}/publication", content=approval_body, headers=_headers(key=keys[ServicePurpose.LIBRARY_ADMIN], purpose=ServicePurpose.LIBRARY_ADMIN, owner=_MODERATOR, method="PATCH", path=f"/v1/admin/academic-resources/{public_resource}/publication", body=approval_body, content_type="application/json"))
            assert approval.status_code == 200 and approval.json()["published"] is True

            _candidates, hits = _authorized_search(
                runtime, search, owner=_STUDENT_A, course_ref=_COURSE_REF, chapter_refs=(_CHAPTER,),
                private_resource_ids=(private_resource,), query="known answer", limit=8,
            )
            rows = [dict(hit.payload) for hit in hits]
            assert {row["resource_id"] for row in rows} == {str(public_resource), str(private_resource)}
            assert {row["version_id"] for row in rows} == {str(public_version), str(private_version)}
            assert all(isinstance(hit.score, float) and hit.score == hit.score for hit in hits)
            assert any(row["resource_id"] == str(public_resource) and row.get("page") == 0 for row in rows)
            # Private evidence is A's own; public evidence carries no owner.
            for row in rows:
                expected_owner = _STUDENT_A if row["resource_id"] == str(private_resource) else None
                assert row.get("owner_user_id") == expected_owner

            # B naming A's private resource is refused at SQL authorization,
            # before any query embedding.
            with pytest.raises((LibraryAccessDenied, LibraryNotFound)):
                _authorized_search(
                    runtime, search, owner=_STUDENT_B, course_ref=_COURSE_REF,
                    private_resource_ids=(private_resource,), query="known private answer",
                )
            with sessions() as session:
                held = session.execute(text("SELECT COUNT(*) FROM rag_library_search_leases")).scalar_one()
            assert held == 0, "a search lease outlived its read"

        with sessions() as session:
            private_resource_row = session.get(RagLibraryResource, private_resource)
            public_version_row = session.get(RagLibraryVersion, public_version)
            assert private_resource_row is not None and private_resource_row.owner_user_id == _STUDENT_A
            assert public_version_row is not None and public_version_row.state == "active"
    finally:
        for collection, version_id in created_versions:
            try:
                qdrant.delete_version(collection_name=collection, version_id=version_id)
            except Exception:
                pass
        if embedder is not None:
            embedder.close()
        qdrant.close()
        _cleanup_fixture_schema(migrated_native_schema)


@pytest.mark.skipif(os.getenv("RAVEN_LIBRARY_AUTH_REVIEW") != "1", reason="explicit disposable authorization review only")
def test_disposable_authorization_snapshot_and_identical_private_vectors(migrated_native_schema, monkeypatch):
    """Real SQL identity/lease lifecycle plus real Qdrant filters; no model calls.

    Qdrant must be a dedicated loopback instance bearing an explicit synthetic
    confirmation. Synthetic vectors test authorization, never retrieval quality.
    """
    from urllib.parse import urlparse
    from scr.stores.library.contracts import LibraryAccessDenied, LibraryConflict, ResourceDraft, SourceVersionDraft, VersionDraft
    from scr.stores.library.management import LibraryManagementService
    from scr.stores.library.hybrid_qdrant import LibraryHybridQdrantStore, HybridLibraryVectorPoint, HYBRID_STUDENT_COLLECTION

    url = _owned_authreview_qdrant_url()
    sessions = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    _fixture_schema(migrated_native_schema)
    identity = _StubRavenIdentity()
    resolver = _resolver(sessions, identity)
    moderator = resolver.resolve(owner_user_id=_MODERATOR)
    _import_catalog(sessions, moderator)
    moderator = resolver.resolve(owner_user_id=_MODERATOR)
    a, b = [resolver.resolve(owner_user_id=user) for user in (_STUDENT_A, _STUDENT_B)]
    assert a.allowed_course_refs == b.allowed_course_refs == frozenset({_COURSE_REF})
    service = LibraryManagementService(sessions)
    content = "identical synthetic content"
    digest = sha256(content.encode()).hexdigest()

    def active(actor, scope):
        with sessions.begin() as session:
            repo = LibraryRepository(session)
            r = repo.create_resource(actor=actor, draft=ResourceDraft(scope, _COURSE_REF, _CHAPTER if scope == "public" else None, "Synthetic", digest, "academic_ephemeral" if scope == "public" else "private"))
            v = repo.stage_source_version(actor=actor, resource_id=r.id, draft=SourceVersionDraft(f"private/{r.id}/source.txt", digest, "source.txt", "text/plain"))
            job = repo.accept_index_job(actor=actor, resource_id=r.id, version_id=v.id)
            claim = repo.claim_next_job(lease_seconds=30)
            assert claim.id == job.id
            repo.record_extracted_text(job_id=job.id, lease_fence=claim.lease_fence, draft=VersionDraft(content, digest))
            repo.complete_job(job_id=job.id, lease_fence=claim.lease_fence, indexed_text_digest=digest)
            if scope == "public":
                repo.activate_version(actor=actor, resource_id=r.id, version_id=v.id)
            return r.id, v.id

    ra, va = active(a, "private")
    rb, vb = active(b, "private")
    rp, vp = active(moderator, "public")
    def candidates(actor, private=frozenset(), chapters=frozenset()):
        return service.acquire_search_candidates(actor=actor, course_ref=_COURSE_REF, holder="authreview", chapter_refs=chapters, private_resource_ids=private)
    with pytest.raises(LibraryAccessDenied):
        candidates(b, frozenset({ra}))
    held = candidates(a, frozenset({ra}), frozenset({_CHAPTER}))
    assert {x.version_id for x in held} == {va, vp}
    with sessions.begin() as session:
        repo = LibraryRepository(session)
        repo.unpublish_resource(actor=moderator, resource_id=rp)
        # A failed replacement cannot switch the still-valid private version.
        replacement = repo.stage_source_version(actor=a, resource_id=ra, draft=SourceVersionDraft("private/replacement.txt", digest, "source.txt", "text/plain"))
        job = repo.accept_index_job(actor=a, resource_id=ra, version_id=replacement.id)
        claim = repo.claim_next_job(lease_seconds=30)
        repo.fail_job(job_id=job.id, lease_fence=claim.lease_fence, failure_code="synthetic_failure", retryable=False)
        assert repo.get_active_version(actor=a, resource_id=ra).id == va
    assert candidates(a, chapters=frozenset({_CHAPTER})) == []
    # Raven now reports the enrolment as withdrawn; nothing of ours changed.
    identity.withdraw(_STUDENT_A)
    try:
        withdrawn = resolver.resolve(owner_user_id=_STUDENT_A)
    except LibraryIdentityDenied:
        withdrawn = None
    if withdrawn is not None:
        assert _COURSE_REF not in withdrawn.allowed_course_refs
        with pytest.raises(LibraryAccessDenied):
            candidates(withdrawn, frozenset({ra}))
    # Already captured immutable identities retain their leases after withdrawal.
    with sessions() as session:
        from scr.DB.models.rag_library import RagLibrarySearchLease
        assert all(session.get(RagLibrarySearchLease, item.lease.id) is not None for item in held)
    store = LibraryHybridQdrantStore(url=url)
    original_query = store._client.query_points
    observed_queries = []
    def query_with_evidence(**kwargs):
        response = original_query(**kwargs)
        observed_queries.append((kwargs, list(response.points)))
        return response
    monkeypatch.setattr(store._client, "query_points", query_with_evidence)
    try:
        store.provision()
        for owner, rid, vid in ((_STUDENT_A, ra, va), (_STUDENT_B, rb, vb)):
            store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[HybridLibraryVectorPoint(uuid4(), (0.1,) * 1024, (3, 7), (.2, .4), {"resource_id": str(rid), "version_id": str(vid), "text": content, "text_digest": digest, "extraction_manifest_digest": digest, "index_profile": "hybrid-v1", "embedding_model": "bge-m3-hybrid-v1", "embedding_model_revision": "5617a9f61b028005a4858fdac845db406aefb181", "scope": "private", "owner_user_id": owner, "course_ref": _COURSE_REF, "chunk_index": 0, "page": 0})])
        def search(owner, vid, vector):
            return store.search_authorized_version(collection_name=HYBRID_STUDENT_COLLECTION, vector_name=vector, version_id=vid, course_ref=_COURSE_REF, limit=5, owner_user_id=owner, dense_query=(.1,) * 1024, sparse_indices=(3, 7), sparse_values=(.2, .4))
        for vector in ("dense", "sparse"):
            assert len(search(_STUDENT_A, va, vector)) == 1
            assert not search(_STUDENT_B, va, vector)
            assert len(search(_STUDENT_B, vb, vector)) == 1
        # Inspect the actual request filters and raw Qdrant response. This must
        # not pass merely because application post-processing hides leakage.
        assert len(observed_queries) == 6
        for request, raw_points in observed_queries:
            filters = {clause.key: clause.match.value for clause in request["query_filter"].must}
            assert filters["course_ref"] == _COURSE_REF
            assert filters["index_profile"] == "hybrid-v1"
            assert "owner_user_id" in filters and "version_id" in filters
            assert all(point.payload["owner_user_id"] == filters["owner_user_id"] and point.payload["version_id"] == filters["version_id"] for point in raw_points)
        with sessions.begin() as session:
            repo = LibraryRepository(session)
            jobs = repo.request_resource_deletion(actor=a, resource_id=ra)
            assert repo.claim_next_job(lease_seconds=30) is not None  # failed replacement has no search lease
            # The actual active source remains protected by its outstanding lease.
            protected = next(job for job in jobs if job.version_id == va)
            assert protected.available_at.replace(tzinfo=UTC) > datetime.now(UTC)
        # Evidence has been copied: release the snapshot before physical deletion.
        for item in held:
            service.release_search_candidate(lease_id=item.lease.id, holder="authreview")
        held.clear()
        # External deletion is scoped to one version; identical content survives for B.
        store.delete_version(collection_name=HYBRID_STUDENT_COLLECTION, version_id=va)
        for vector in ("dense", "sparse"):
            assert not search(_STUDENT_A, va, vector)
            assert len(search(_STUDENT_B, vb, vector)) == 1
    finally:
        store.close()
        for item in held:
            service.release_search_candidate(lease_id=item.lease.id, holder="authreview")


def _owned_authreview_qdrant_url():
    from urllib.parse import urlparse
    url = os.environ["AUTHREVIEW_QDRANT_URL"]
    assert urlparse(url).hostname == "127.0.0.1"
    assert os.environ.get("AUTHREVIEW_QDRANT_CONFIRM") == "owned-disposable"
    import json
    import subprocess
    container = os.environ["AUTHREVIEW_QDRANT_CONTAINER"]
    assert container.startswith("authreview-")
    inspected = json.loads(subprocess.run(["docker", "inspect", container], check=True, capture_output=True, text=True).stdout)[0]
    assert inspected["Config"]["Labels"].get("rag.test.role") == "authreview"
    assert inspected["NetworkSettings"]["Ports"]["6333/tcp"] == [{"HostIp": "127.0.0.1", "HostPort": str(urlparse(url).port)}]
    networks = inspected["NetworkSettings"]["Networks"]
    assert len(networks) == 1 and next(iter(networks)).startswith("authreview-")
    return url


@pytest.mark.skipif(os.getenv("RAVEN_LIBRARY_AUTH_REVIEW") != "1", reason="explicit disposable deletion review only")
@pytest.mark.parametrize("index_profile", ["dense-v1", "hybrid-v1"])
def test_disposable_cleanup_worker_retry_preserves_other_owner(migrated_native_schema, tmp_path, monkeypatch, index_profile):
    """Real filesystem/SQL/Qdrant cleanup including a failure between stores."""
    from scr.stores.library.contracts import LibraryActor, ResourceDraft, SourceVersionDraft, VersionDraft
    from scr.stores.library.qdrant import LibraryVectorPoint
    from scr.DB.models.rag_library import RagLibraryJob
    from scr.DB.models.base import utc_now

    url = _owned_authreview_qdrant_url()
    sessions = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    originals = LibraryOriginalStore(tmp_path / "originals")
    from scr.stores.library.hybrid_qdrant import LibraryHybridQdrantStore, HybridLibraryVectorPoint, HYBRID_STUDENT_COLLECTION
    hybrid = index_profile == "hybrid-v1"
    store = LibraryHybridQdrantStore(url=url) if hybrid else LibraryQdrantStore(url=url)
    collection = HYBRID_STUDENT_COLLECTION if hybrid else STUDENT_COLLECTION
    store.provision()
    content = b"identical raw source that must be deleted for one owner only"
    digest = sha256(content).hexdigest()
    created = []
    try:
        for owner in ("synthetic.student@example.invalid", "synthetic.reviewer@example.invalid"):
            actor = LibraryActor(owner, frozenset(), frozenset({_COURSE_REF}))
            with sessions.begin() as session:
                repo = LibraryRepository(session)
                resource = repo.create_resource(actor=actor, draft=ResourceDraft("private", _COURSE_REF, None, "Owned source", digest, "private"))
                vid = uuid4()
                path, _ = originals.write_private_original(resource_id=resource.id, version_id=vid, filename="source.txt", content=content)
                version = repo.stage_source_version(actor=actor, resource_id=resource.id, version_id=vid, draft=SourceVersionDraft(path, digest, "source.txt", "text/plain"))
                # Synthetic verified index fixture: no model/indexing-quality claim.
                version.index_profile = index_profile
                job = repo.accept_index_job(actor=actor, resource_id=resource.id, version_id=vid)
                claim = repo.claim_next_job(lease_seconds=30)
                repo.record_extracted_text(job_id=job.id, lease_fence=claim.lease_fence, draft=VersionDraft(content.decode(), digest, '{"synthetic":true}'))
                payload = {"resource_id":str(resource.id), "version_id":str(vid), "owner_user_id":owner, "course_ref":_COURSE_REF, "scope":"private", "text":content.decode(), "text_digest":digest, "chunk_index":0}
                if hybrid:
                    payload.update(index_profile="hybrid-v1", embedding_model="bge-m3-hybrid-v1", embedding_model_revision="5617a9f61b028005a4858fdac845db406aefb181", extraction_manifest_digest=digest, page=0)
                    point = HybridLibraryVectorPoint(uuid4(), (.1,) * 1024, (3,7), (.2,.4), payload)
                else:
                    point = LibraryVectorPoint(uuid4(), (.1,) * 1024, payload)
                store.upsert_verified(collection_name=collection, points=[point])
                repo.complete_job(job_id=job.id, lease_fence=claim.lease_fence, indexed_text_digest=digest, index_profile=index_profile)
                created.append((actor, resource.id, vid, path))
        actor, rid, vid, path = created[0]
        with sessions.begin() as session:
            cleanup = LibraryRepository(session).request_resource_deletion(actor=actor, resource_id=rid)[0]
            cleanup_id = cleanup.id
        worker = LibraryWorker(session_factory=sessions, pipeline=None, originals=originals, qdrant=store, hybrid_qdrant=store if hybrid else None, lease_seconds=30)
        real_remove = originals.remove_authorized_cleanup_original
        def unavailable(**kwargs):
            raise OSError("synthetic original-store outage")
        monkeypatch.setattr(originals, "remove_authorized_cleanup_original", unavailable)
        assert worker.run_once().outcome == "failed"
        with sessions() as session:
            assert session.get(RagLibraryJob, cleanup_id).state == "pending"
            version = session.get(RagLibraryVersion, vid)
            assert version.state == "deletion_pending" and version.extracted_text == content.decode()
            assert session.get(RagLibraryResource, rid).publication_state == "deletion_pending"
        assert originals.read_original(relative_path=path, max_bytes=1024) == content
        monkeypatch.setattr(originals, "remove_authorized_cleanup_original", real_remove)
        with sessions.begin() as session:
            session.get(RagLibraryJob, cleanup_id).available_at = utc_now()
        assert worker.run_once().outcome == "completed"
        with sessions() as session:
            deleted = session.get(RagLibraryVersion, vid)
            assert deleted.state == "deleted"
            assert all(getattr(deleted, field) is None for field in ("extracted_text", "extraction_manifest", "original_relative_path", "source_url"))
            assert session.get(RagLibraryResource, rid).publication_state == "deleted"
            other = session.get(RagLibraryVersion, created[1][2])
            assert other.state == "active" and other.extracted_text == content.decode()
        assert not (tmp_path / "originals" / path).exists()
        assert originals.read_original(relative_path=created[1][3], max_bytes=1024) == content
        for index, (owner, resource, version, original) in enumerate(created):
            common = dict(collection_name=collection, version_id=version, course_ref=_COURSE_REF, owner_user_id=owner.owner_user_id, limit=5)
            if hybrid:
                for vector in ("dense", "sparse"):
                    hits = store.search_authorized_version(**common, vector_name=vector, dense_query=(.1,) * 1024, sparse_indices=(3,7), sparse_values=(.2,.4))
                    assert len(hits) == index
            else:
                assert len(store.search_authorized_version(**common, query_vector=(.1,) * 1024)) == index
    finally:
        store.close()
