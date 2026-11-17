"""HTTP-stage library ingestion is durable staging only, never extraction."""

from __future__ import annotations

from contextlib import nullcontext
import asyncio
import ipaddress
import json
from pathlib import Path
import socket
from types import SimpleNamespace as _Namespace
from uuid import UUID

import pytest
from pptx import Presentation
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.external_user import external_user_table
from scr.DB.models.rag_library import (
    RagLibraryJob,
    RagLibraryNode,
    RagLibraryResource,
    RagLibrarySearchLease,
    RagLibraryVersion,
)
from scr.integrations.library_access import IsolatedLibraryRuntime
from scr.controllers.basecontroller import BadRequest, DependencyUnavailable
from scr.integrations.library_api import (
    MANUAL_UPLOAD_DISABLED,
    MANUAL_UPLOAD_STATE,
    LibraryApiService,
    ManualUploadGateMiddleware,
    ResolvedLibraryActor,
    _validate_file,
    is_manual_upload_request,
    library_error_http,
    resolve_library_actor,
    resolve_library_actor_for_owner,
    resolve_native_library_selection,
    student_file_media_type,
)
from scr.stores.library.contracts import LibraryAccessDenied, LibraryActor, LibraryConflict, identity_epoch_digest
from scr.stores.library.core import LibraryRepository
from scr.stores.library.storage import LibraryOriginalStore
from scr.shared.service_auth import ServicePurpose


def _epoch(owner):
    return identity_epoch_digest(owner_user_id=owner, created="2025-01-01 00:00:00")


def _actor(owner, roles, courses):
    return LibraryActor(owner, roles, courses, identity_epoch=_epoch(owner))


def _originals(store):
    """Keep the exact persistent per-version lock inode, reject other artifacts."""
    originals = []
    for path in store._root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(store._root)
        if relative.parts[0] == ".locks":
            assert len(relative.parts) == 2 and path.suffix == ".lock"
            assert str(UUID(path.stem)) == path.stem
        else:
            originals.append(path)
    return originals


@pytest.fixture
def runtime(tmp_path: Path):
    engine = create_engine("sqlite://")
    external_user_table.create(engine)
    for model in (
        RagLibraryNode,
        RagLibraryResource,
        RagLibraryVersion,
        RagLibraryJob,
        RagLibrarySearchLease,
        IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation,
    ):
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        session.execute(text("INSERT INTO tabUser (name) VALUES ('student'), ('moderator')"))
    return IsolatedLibraryRuntime(
        session_factory=factory,
        identity_resolver=object(),
        original_store=LibraryOriginalStore(tmp_path),
        site="college.invalid", account_epoch_resolver=_epoch,
    )


# --- submit-time SSRF refusal (front line; the worker's fetch-time check stays authoritative) ---
#
# ``stage_web`` calls ``safe_web.validate_public_url`` -- the one SSRF validator --
# right after the syntax check.  These tests stub the resolver that validator
# calls (``socket.getaddrinfo``), never the validator itself, so they exercise
# the real decision.  No test here opens a socket: pytest-socket blocks that
# suite-wide and the stub answers from a table.
_PUBLIC_ADDRESS = "93.184.215.14"  # a globally routable address; never contacted
_STUB_DNS: dict[str, tuple[str, ...]] = {
    "example.org": (_PUBLIC_ADDRESS,),
    "localhost": ("127.0.0.1",),
    "intranet.example.test": ("10.0.0.7",),
    "metadata.example.test": ("169.254.169.254",),
    "split-horizon.example.test": (_PUBLIC_ADDRESS, "192.168.1.20"),
    "rebind-v6.example.test": ("::1",),
}


@pytest.fixture
def stub_resolver(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answer ``getaddrinfo`` from ``_STUB_DNS``; record every name looked up."""

    looked_up: list[str] = []

    def getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else str(host)
        looked_up.append(name)
        try:
            literal = ipaddress.ip_address(name)
        except ValueError:
            literal = None
        if literal is not None:
            answers: tuple[str, ...] = (name,)
        elif name.lower() in _STUB_DNS:
            answers = _STUB_DNS[name.lower()]
        else:
            raise socket.gaierror(socket.EAI_NONAME, "stub resolver: no such name")
        result = []
        for address in answers:
            if ipaddress.ip_address(address).version == 6:
                result.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port, 0, 0)))
            else:
                result.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)))
        return result

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return looked_up


def _stage_web(runtime: IsolatedLibraryRuntime, url: str, *, key: str = "web-ssrf-key-000001"):
    return LibraryApiService(runtime).stage_web(
        actor=_actor("student", frozenset(), frozenset({"course/hash"})),
        scope="private", course_ref="course/hash", chapter_ref=None, title="Web source",
        source_url=url, idempotency_key=key,
    )


def _nothing_staged(runtime: IsolatedLibraryRuntime) -> bool:
    with runtime.session_factory() as session:
        return all(
            session.query(model).count() == 0
            for model in (RagLibraryResource, RagLibraryVersion, RagLibraryJob)
        )


_REFUSED_URLS = {
    "localhost": "http://localhost/notes",
    "ipv4_loopback": "http://127.0.0.1/notes",
    "private_ipv4": "http://10.20.30.40/notes",
    "private_ipv4_192_168": "https://192.168.0.10/notes",
    "link_local_metadata": "http://169.254.169.254/latest/meta-data/",
    "ipv6_loopback": "http://[::1]/notes",
    "ipv6_link_local": "http://[fe80::1]/notes",
    "ipv4_mapped_ipv6_loopback": "http://[::ffff:127.0.0.1]/notes",
    "unspecified": "http://0.0.0.0/notes",
    "hostname_resolving_to_private": "https://intranet.example.test/notes",
    "hostname_resolving_to_link_local": "https://metadata.example.test/notes",
    "hostname_with_one_private_answer": "https://split-horizon.example.test/notes",
    "hostname_resolving_to_ipv6_loopback": "https://rebind-v6.example.test/notes",
    "unresolvable_hostname": "https://no-such-host.example.test/notes",
}


@pytest.mark.parametrize("url", list(_REFUSED_URLS.values()), ids=list(_REFUSED_URLS))
def test_stage_web_refuses_a_non_public_url_before_anything_is_staged(runtime, stub_resolver, url) -> None:
    with pytest.raises(BadRequest) as refused:
        _stage_web(runtime, url)

    # A fixed message: neither the URL, its host, nor the validator's reason.
    host = url.split("//", 1)[1].split("/", 1)[0].strip("[]")
    message = str(refused.value)
    assert message == "library web URL is not allowed"
    assert url not in message and host not in message
    assert refused.value.__cause__ is None and refused.value.__suppress_context__
    assert _nothing_staged(runtime)


def test_stage_web_resolves_the_host_on_the_accepted_path_too(runtime, stub_resolver) -> None:
    """The guard is on the live path, not only on the refusal path."""

    accepted = _stage_web(runtime, "https://example.org/reading")

    assert accepted.status == "pending"
    assert stub_resolver == ["example.org"]


def test_a_temporary_resolver_failure_is_unavailable_not_a_refusal(runtime, monkeypatch) -> None:
    def getaddrinfo(*_args, **_kwargs):
        raise socket.gaierror(socket.EAI_AGAIN, "temporary failure in name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    with pytest.raises(DependencyUnavailable) as unavailable:
        _stage_web(runtime, "https://example.org/reading")

    assert "example.org" not in str(unavailable.value)
    assert _nothing_staged(runtime)


def test_a_refused_url_maps_to_the_library_routes_400_envelope_without_echoing_it(runtime, stub_resolver) -> None:
    url = "http://169.254.169.254/latest/meta-data/iam"
    with pytest.raises(BadRequest) as refused:
        _stage_web(runtime, url)

    mapped = library_error_http(refused.value)

    assert mapped.status_code == 400
    assert mapped.detail == "library_conflict"
    assert "169.254" not in repr(mapped.detail)


@pytest.mark.parametrize(
    ("label", "url"),
    [("localhost", "http://localhost/notes"), ("metadata", "http://169.254.169.254/latest/meta-data/"),
     ("resolves_private", "https://intranet.example.test/notes")],
)
def test_the_live_web_route_answers_a_refused_url_with_400_and_does_not_echo_it(
    runtime, stub_resolver, monkeypatch, label, url,
) -> None:
    """Drive the real ``POST /v1/admin/academic-resources/web`` route with the real service.

    Moved from ``POST /v1/data/web`` when that route (no caller) was removed on
    2026-10-11: the administrator web route is now the only HTTP caller of
    ``stage_web``, so the front-line SSRF refusal is pinned there.
    """

    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from scr.routes import project

    actor = _actor("moderator", frozenset({"moderator"}), frozenset({"course/hash"}))

    async def resolve(_request: Request, *, purpose):
        assert purpose is ServicePurpose.LIBRARY_ADMIN
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    monkeypatch.setattr(project, "resolve_library_actor", resolve)
    app = FastAPI()
    app.state.rag_library_runtime = runtime
    app.include_router(project.router, prefix="/v1")
    with TestClient(app) as client:
        response = client.post("/v1/admin/academic-resources/web", json={
            "course_ref": "course/hash", "chapter_ref": "course/hash/chapter", "title": "Notes",
            "url": url, "idempotency_key": f"web-route-{label}-0001",
        })

    assert response.status_code == 400, label
    assert response.json() == {"detail": "library_conflict"}
    host = url.split("//", 1)[1].split("/", 1)[0]
    assert host not in response.text
    assert _nothing_staged(runtime)


def test_stage_file_writes_only_an_immutable_original_version_and_pending_job(runtime: IsolatedLibraryRuntime) -> None:
    service = LibraryApiService(runtime)
    actor = _actor("student", frozenset(), frozenset({"course/hash"}))

    accepted = service.stage_file(
        actor=actor,
        scope="private",
        course_ref="course/hash",
        chapter_ref=None,
        title=None,
        filename="notes.txt",
        content_type="text/plain; charset=utf-8",
        content="نص طبي محفوظ".encode(),
        idempotency_key="library-upload-key-0001",
    )

    with runtime.session_factory() as session:
        resource = session.get(RagLibraryResource, accepted.resource_id)
        version = session.get(RagLibraryVersion, accepted.version_id)
        job = session.get(RagLibraryJob, accepted.job_id)
    assert (resource.scope, resource.owner_user_id, resource.active_version_id) == ("private", "student", None)
    assert (version.state, version.extracted_text, version.source_media_type) == ("staged", None, "text/plain")
    assert (job.kind, job.state) == ("index", "pending")
    assert runtime.original_store.read_original(relative_path=version.original_relative_path, max_bytes=1024) == "نص طبي محفوظ".encode()


@pytest.mark.parametrize(
    ("filename", "media_type", "content"),
    [
        ("notes.txt", "text/plain", b"\xff"),
        ("notes.pdf", "application/pdf", b"not-a-pdf"),
        ("notes.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"not-a-zip"),
        ("notes.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", b"x"),
        ("notes.ppt", "application/vnd.ms-powerpoint", b"PK\x03\x04 not an OLE file"),
        ("notes.ppt", "application/vnd.openxmlformats-officedocument.presentationml.presentation",
         bytes.fromhex("D0CF11E0A1B11AE1")),
    ],
)
def test_file_stage_rejects_unsupported_or_invalid_containers_before_storage(filename, media_type, content) -> None:
    with pytest.raises(Exception):
        _validate_file(filename=filename, content_type=media_type, content=content)


def test_file_stage_accepts_pptx_for_the_bounded_worker_extractor(tmp_path: Path) -> None:
    """The API stages a valid deck; worker-side extraction enforces slide safety."""

    source = tmp_path / "lecture.pptx"
    presentation = Presentation()
    presentation.slides.add_slide(presentation.slide_layouts[6])
    presentation.save(source)

    assert _validate_file(
        filename="lecture.pptx",
        content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        content=source.read_bytes(),
    ) == "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def test_file_stage_accepts_a_legacy_ppt_by_its_ole_signature() -> None:
    content = bytes.fromhex("D0CF11E0A1B11AE1") + b"\0" * 64
    assert _validate_file(
        filename="lecture.ppt", content_type="application/vnd.ms-powerpoint", content=content,
    ) == "application/vnd.ms-powerpoint"
    assert student_file_media_type("Lecture.PPT") == "application/vnd.ms-powerpoint"


def test_stage_file_coalesces_a_lost_response_retry_only_for_the_same_scoped_request(
    runtime: IsolatedLibraryRuntime,
) -> None:
    service = LibraryApiService(runtime)
    actor = _actor("student", frozenset(), frozenset({"course/hash"}))
    kwargs = dict(
        actor=actor,
        scope="private",
        course_ref="course/hash",
        chapter_ref=None,
        title="Notes",
        filename="notes.txt",
        content_type="text/plain",
        content=b"same trusted bytes",
        idempotency_key="library-upload-key-retry-01",
    )

    first = service.stage_file(**kwargs)
    replay = service.stage_file(**kwargs)

    assert replay == first
    with runtime.session_factory() as session:
        assert session.query(RagLibraryResource).count() == 1
        assert session.query(RagLibraryVersion).count() == 1
        assert session.query(RagLibraryJob).count() == 1
    assert _originals(runtime.original_store) == [
        runtime.original_store._root
        / "private"
        / str(first.resource_id)
        / str(first.version_id)
        / "notes.txt"
    ]

    with pytest.raises(LibraryConflict, match="idempotency"):
        service.stage_file(**(kwargs | {"content": b"changed trusted bytes"}))


def test_stage_file_compensates_only_its_just_written_original_on_transaction_failure(
    runtime: IsolatedLibraryRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = LibraryApiService(runtime)
    actor = _actor("student", frozenset(), frozenset({"course/hash"}))

    def fail_after_stage(self, **_kwargs):
        raise LibraryConflict("synthetic durable queue failure")

    monkeypatch.setattr("scr.integrations.library_api.LibraryRepository.accept_index_job", fail_after_stage)
    with pytest.raises(LibraryConflict, match="synthetic"):
        service.stage_file(
            actor=actor,
            scope="private",
            course_ref="course/hash",
            chapter_ref=None,
            title="Notes",
            filename="notes.txt",
            content_type="text/plain",
            content=b"safe",
            idempotency_key="library-upload-key-0002",
        )
    assert _originals(runtime.original_store) == []
    with runtime.session_factory() as session:
        assert session.query(RagLibraryResource).count() == 0


def test_file_stage_rejects_nul_text_and_public_upload_without_a_verified_chapter(runtime: IsolatedLibraryRuntime) -> None:
    service = LibraryApiService(runtime)
    student = _actor("student", frozenset(), frozenset({"course/hash"}))
    moderator = _actor("moderator", frozenset({"moderator"}), frozenset({"course/hash"}))

    with pytest.raises(Exception, match="NUL"):
        service.stage_file(
            actor=student, scope="private", course_ref="course/hash", chapter_ref=None,
            title=None, filename="notes.txt", content_type="text/plain", content=b"safe\x00text",
            idempotency_key="library-upload-key-0003",
        )
    with pytest.raises(Exception, match="chapter_ref"):
        service.stage_file(
            actor=moderator, scope="public", course_ref="course/hash", chapter_ref=None,
            title=None, filename="guide.txt", content_type="text/plain", content=b"safe text",
            idempotency_key="library-upload-key-0004",
        )


def test_stage_file_coalesces_a_replacement_retry_without_writing_a_second_original(
    runtime: IsolatedLibraryRuntime,
) -> None:
    service = LibraryApiService(runtime)
    actor = _actor("student", frozenset(), frozenset({"course/hash"}))
    original = service.stage_file(
        actor=actor, scope="private", course_ref="course/hash", chapter_ref=None,
        title="Notes", filename="notes.txt", content_type="text/plain", content=b"version one",
        idempotency_key="library-upload-key-original-001",
    )
    replacement_kwargs = dict(
        actor=actor, scope="private", course_ref="course/hash", chapter_ref=None,
        title="Notes", filename="notes-v2.txt", content_type="text/plain", content=b"version two",
        idempotency_key="library-upload-key-replace-001", resource_id=original.resource_id,
    )

    first = service.stage_file(**replacement_kwargs)
    replay = service.stage_file(**replacement_kwargs)

    assert replay == first
    assert first.resource_id == original.resource_id
    with runtime.session_factory() as session:
        assert session.query(RagLibraryResource).count() == 1
        assert session.query(RagLibraryVersion).count() == 2
        assert session.query(RagLibraryJob).count() == 2
    assert sorted(path.name for path in _originals(runtime.original_store)) == [
        "notes-v2.txt", "notes.txt"
    ]
    with pytest.raises(LibraryConflict, match="idempotency"):
        service.stage_file(**(replacement_kwargs | {"content": b"changed version two"}))


def test_library_admin_purpose_rejects_a_non_moderator_after_signed_owner_resolution(
    runtime: IsolatedLibraryRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = IsolatedLibraryRuntime(
        session_factory=runtime.session_factory,
        identity_resolver=type("Resolver", (), {
            "resolve": lambda _self, *, owner_user_id: _actor(
                owner_user_id, frozenset(), frozenset({"course/hash"})
            )
        })(),
        original_store=runtime.original_store,
    )
    request = type("Request", (), {
        "app": type("App", (), {
            "state": type("State", (), {
                "rag_library_runtime": runtime,
                "raven_chat_settings": type("Settings", (), {"site": "isolated.example"})(),
            })()
        })()
    })()

    async def signed_owner(*_args, **_kwargs):
        return type("Principal", (), {"owner_user_id": "student"})()

    monkeypatch.setattr("scr.integrations.library_api.require_service_request", signed_owner)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as raised:
        asyncio.run(resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN))

    assert raised.value.status_code == 403


@pytest.mark.parametrize("purpose", [ServicePurpose.LIBRARY, ServicePurpose.LIBRARY_ADMIN])
def test_signed_external_owner_cannot_use_reserved_lms_sync_identity(monkeypatch, purpose) -> None:
    from fastapi import HTTPException
    from scr.stores.library.contracts import LMS_SYNC_APPROVER

    request = _Namespace(app=_Namespace(state=_Namespace(raven_chat_settings=_Namespace(site="isolated.example"))))
    async def signed_owner(*args, **kwargs):
        assert kwargs["require_owner"] is True
        return _Namespace(owner_user_id=LMS_SYNC_APPROVER)
    monkeypatch.setattr("scr.integrations.library_api.require_service_request", signed_owner)
    monkeypatch.setattr("scr.integrations.library_api._runtime", lambda request: pytest.fail("reserved owner reached runtime/resolver"))
    with pytest.raises(HTTPException) as raised:
        asyncio.run(resolve_library_actor(request, purpose=purpose))
    assert raised.value.status_code == 403
    assert raised.value.detail == "forbidden"


def test_jobs_owner_resolution_cannot_use_reserved_lms_sync_identity(monkeypatch) -> None:
    from fastapi import HTTPException
    from scr.stores.library.contracts import LMS_SYNC_APPROVER

    monkeypatch.setattr("scr.integrations.library_api._runtime", lambda request: pytest.fail("reserved owner reached runtime/resolver"))
    with pytest.raises(HTTPException) as raised:
        asyncio.run(resolve_library_actor_for_owner(object(), owner_user_id=LMS_SYNC_APPROVER))
    assert raised.value.status_code == 403


def test_native_raven_selection_re_resolves_the_jobs_owner_before_snapshot(runtime: IsolatedLibraryRuntime) -> None:
    """The native JOBS route reuses no browser actor or cached library grants."""

    course_ref = "course/" + "a" * 64
    calls: list[str] = []

    class Resolver:
        def resolve(self, *, owner_user_id: str) -> LibraryActor:
            calls.append(owner_user_id)
            return _actor(owner_user_id, frozenset(), frozenset({course_ref}))

    configured = IsolatedLibraryRuntime(
        session_factory=runtime.session_factory, identity_resolver=Resolver(), original_store=runtime.original_store
    )
    request = type("Request", (), {
        "app": type("App", (), {"state": type("State", (), {"rag_library_runtime": configured})()})()
    })()

    selection = asyncio.run(resolve_native_library_selection(
        request, owner_user_id="student", course_ref=course_ref, chapter_refs=[], private_resource_ids=[]
    ))

    assert calls == ["student"]
    assert selection.course_ref == course_ref
    assert selection.chapter_refs == ()
    assert selection.private_resource_ids == ()


def test_every_upload_is_staged_hybrid_and_reaches_the_index_branch(runtime, monkeypatch):
    from types import SimpleNamespace
    from scr.stores.library.core import LibraryRepository
    from scr.stores.library.pipeline import LibraryIndexPipeline, LibraryExtractedChunk
    # The retired setting no longer selects anything (D1): hybrid-v1 is the only profile.
    monkeypatch.setenv('RAVEN_LIBRARY_INGEST_INDEX_PROFILE', 'dense-v1')
    actor = _actor('student', frozenset(), frozenset({'course/hash'}))
    accepted = LibraryApiService(runtime).stage_file(actor=actor, scope='private', course_ref='course/hash', chapter_ref=None,
        title=None, filename='profile.txt', content_type='text/plain', content=b'profile source', idempotency_key='profile-upload-0001')
    with runtime.session_factory.begin() as session:
        repo = LibraryRepository(session)
        version = session.get(RagLibraryVersion, accepted.version_id)
        assert version.index_profile == 'hybrid-v1'
        claimed = repo.claim_next_job(lease_seconds=60)
        context = repo.get_claimed_index_context(job_id=claimed.id, lease_fence=claimed.lease_fence)
    calls = []
    class Hybrid:
        def embed_texts(self, texts, **kwargs):
            calls.append(list(texts))
            return [SimpleNamespace(dense=(0.2,)*1024, sparse_indices=(5,), sparse_values=(0.4,)) for _ in texts]
    writes = []
    pipeline = LibraryIndexPipeline(originals=runtime.original_store,
        hybrid_embedder=Hybrid(), hybrid_qdrant=SimpleNamespace(provision=lambda:None, upsert_verified=lambda **k:writes.append(k)))
    collection, points = pipeline.index(context=context, chunks=[LibraryExtractedChunk(index=0,text='profile source',page=0)],
        extraction_manifest='{"format":"library-extraction-v2","chunks":[{"index":0,"text":"profile source","page":0}]}')
    assert calls == [['profile source']] and len(writes) == 1
    assert collection == 'student_materials_hybrid_v1'
    assert points[0].payload['index_profile'] == 'hybrid-v1'
    assert points[0].payload['embedding_model_revision'] == '5617a9f61b028005a4858fdac845db406aefb181'
    from hashlib import sha256
    from scr.stores.library.contracts import VersionDraft
    digest = sha256(b'profile source').hexdigest()
    with runtime.session_factory.begin() as session:
        repo = LibraryRepository(session)
        repo.record_extracted_text(job_id=claimed.id, lease_fence=claimed.lease_fence,
            draft=VersionDraft('profile source', digest, '{"format":"library-extraction-v2","chunks":[{"index":0,"text":"profile source","page":0}]}'))
        repo.verify_claimed_index(job_id=claimed.id, lease_fence=claimed.lease_fence, indexed_text_digest=digest, index_profile='hybrid-v1')
        repo.complete_job(job_id=claimed.id, lease_fence=claimed.lease_fence, indexed_text_digest=digest, index_profile='hybrid-v1')
    with runtime.session_factory() as session:
        assert session.get(RagLibraryJob, claimed.id).state == 'completed'
        assert session.get(RagLibraryVersion, accepted.version_id).state == 'active'
        assert session.get(RagLibraryVersion, accepted.version_id).index_profile == 'hybrid-v1'


def test_idempotent_replay_and_a_replacement_stay_hybrid(runtime, monkeypatch):
    monkeypatch.delenv('RAVEN_LIBRARY_INGEST_INDEX_PROFILE', raising=False)
    actor = _actor('student', frozenset(), frozenset({'course/hash'}))
    args = dict(actor=actor, scope='private', course_ref='course/hash', chapter_ref=None,
        title=None, filename='legacy.txt', content_type='text/plain', content=b'legacy source', idempotency_key='legacy-profile-key-0001')
    service = LibraryApiService(runtime)
    original = service.stage_file(**args)
    replay = service.stage_file(**args)
    assert replay == original
    replacement = service.stage_file(**{**args, 'resource_id': original.resource_id, 'idempotency_key': 'legacy-profile-key-0002'})
    with runtime.session_factory() as session:
        assert session.get(RagLibraryVersion, original.version_id).index_profile == 'hybrid-v1'
        assert session.get(RagLibraryVersion, replacement.version_id).index_profile == 'hybrid-v1'
    with pytest.raises(LibraryConflict):
        service.stage_file(**{**args, 'content': b'changed payload'})


def test_web_source_uses_server_owned_profile(runtime, monkeypatch, stub_resolver):
    accepted = LibraryApiService(runtime).stage_web(actor=_actor('student', frozenset(), frozenset({'course/hash'})),
        scope='private',course_ref='course/hash',chapter_ref=None,title='Web profile',source_url='https://example.org/source',idempotency_key='web-profile-key-0001')
    with runtime.session_factory() as session:
        assert session.get(RagLibraryVersion,accepted.version_id).index_profile == 'hybrid-v1'


@pytest.mark.non_rag_mariadb
def test_ingestion_profile_real_mariadb_stage_claim_index_and_replay(migrated_native_schema, tmp_path, monkeypatch):
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with factory.begin() as session:
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student')"))
    live = IsolatedLibraryRuntime(session_factory=factory, identity_resolver=object(), original_store=LibraryOriginalStore(tmp_path), site="college.invalid", account_epoch_resolver=_epoch)
    test_every_upload_is_staged_hybrid_and_reaches_the_index_branch(live, monkeypatch)
    test_idempotent_replay_and_a_replacement_stay_hybrid(live, monkeypatch)


def test_private_stage_holds_the_subject_fence_across_the_original_write(
    runtime: IsolatedLibraryRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The private writer locks its subject while writing, serializing retirement."""
    engine = runtime.session_factory.kw["bind"]
    trace: list[str] = []
    event.listen(engine, "begin", lambda _connection: trace.append("begin"))
    event.listen(engine, "commit", lambda _connection: trace.append("commit"))
    event.listen(engine, "rollback", lambda _connection: trace.append("rollback"))

    def observe(_connection, clause, _multiparams, _params, _options):
        if (getattr(clause, "is_select", False) and clause._for_update_arg is not None
                and any(getattr(table, "name", None) == "rag_identity_retirement_subjects"
                        for table in clause.get_final_froms())):
            trace.append("subject_lock")

    event.listen(engine, "before_execute", observe)
    store = runtime.original_store
    original_writer = store.write_private_original

    def traced_write(**kwargs):
        trace.append("write")
        return original_writer(**kwargs)

    monkeypatch.setattr(store, "write_private_original", traced_write)
    accepted = LibraryApiService(runtime).stage_file(
        actor=_actor("student", frozenset(), frozenset({"course/hash"})),
        scope="private", course_ref="course/hash", chapter_ref=None, title="Notes",
        filename="notes.txt", content_type="text/plain", content=b"trusted bytes",
        idempotency_key="library-upload-key-nolock-01",
    )
    assert accepted.status == "pending"
    write_index = trace.index("write")
    open_transaction = trace[:write_index]
    assert open_transaction.count("begin") - open_transaction.count("commit") - open_transaction.count("rollback") == 1
    last_begin = max(index for index, item in enumerate(open_transaction) if item == "begin")
    assert "subject_lock" in open_transaction[last_begin:]


def _stage_private(service: LibraryApiService, actor: LibraryActor, content: bytes, key: str, *, resource_id=None):
    return service.stage_file(
        actor=actor, scope="private", course_ref="course/hash", chapter_ref=None, title=None,
        filename="notes.txt", content_type="text/plain", content=content, idempotency_key=key,
        resource_id=resource_id,
    )


def test_the_private_listing_reports_the_size_of_the_original_it_names(runtime: IsolatedLibraryRuntime) -> None:
    """``original_size_bytes`` is the stored original's byte size -- of the
    active version when there is one, else of the latest, exactly the version
    whose ``source_name`` the listing shows -- and ``None`` rather than a
    guess when that original is gone."""

    service = LibraryApiService(runtime)
    actor = _actor("student", frozenset(), frozenset({"course/hash"}))
    first = _stage_private(service, actor, "نص طبي محفوظ".encode(), "library-size-key-0001")
    other = _stage_private(service, actor, b"x" * 37, "library-size-key-0002")

    def sizes() -> dict:
        page = service.list_private_resources_page(actor=actor, course_ref="course/hash", cursor=None, limit=10)
        return {item.resource_id: item.original_size_bytes for item in page.items}

    # Pending uploads: the latest (only) version is the one the listing names.
    assert sizes() == {first.resource_id: len("نص طبي محفوظ".encode()), other.resource_id: 37}

    # Once a version is active, a newer staged replacement does not change
    # the size the listing reports: it names the active original.
    with runtime.session_factory.begin() as session:
        session.get(RagLibraryResource, first.resource_id).active_version_id = first.version_id
        session.get(RagLibraryVersion, first.version_id).state = "active"
    replacement = _stage_private(service, actor, b"y" * 500, "library-size-key-0003", resource_id=first.resource_id)
    assert replacement.version_id != first.version_id
    assert sizes()[first.resource_id] == len("نص طبي محفوظ".encode())

    # A missing original is reported as unknown, never as zero or a guess.
    with runtime.session_factory() as session:
        missing = session.get(RagLibraryVersion, other.version_id).original_relative_path
    runtime.original_store.remove_uncommitted_original(
        relative_path=missing, resource_id=other.resource_id, version_id=other.version_id
    )
    assert sizes()[other.resource_id] is None


def test_the_private_listing_never_reads_an_original_to_size_it(runtime: IsolatedLibraryRuntime, monkeypatch) -> None:
    service = LibraryApiService(runtime)
    actor = _actor("student", frozenset(), frozenset({"course/hash"}))
    _stage_private(service, actor, b"z" * 64, "library-size-key-0004")
    monkeypatch.setattr(runtime.original_store, "read_original", lambda **_: pytest.fail("listing read file content"))
    page = service.list_private_resources_page(actor=actor, course_ref="course/hash", cursor=None, limit=10)
    assert [item.original_size_bytes for item in page.items] == [64]


# --- M13 (2026-10-13): the manual-upload fallback gate ----------------------


def _drive_gate(method: str, path: str, *, state: dict | None) -> tuple[list[dict], list[str], int]:
    """Drive the gate at ASGI level: (sent messages, downstream entries, receive() calls)."""

    entered: list[str] = []
    received = [0]

    async def downstream(scope, receive, send) -> None:
        entered.append(scope["path"])
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> dict:
        received[0] += 1
        return {"type": "http.request", "body": b"secret upload bytes", "more_body": False}

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    app = _Namespace(state=_Namespace(**(state or {})))
    scope = {"type": "http", "method": method, "path": path, "app": app, "state": {"request_id": "req-gate-1"}}
    asyncio.run(ManualUploadGateMiddleware(downstream)(scope, receive, send))
    return sent, entered, received[0]


_GATED = (
    ("POST", "/v1/data/documents"),
    ("POST", "/v1/admin/academic-resources"),
    ("POST", "/v1/admin/academic-resources/web"),
    ("POST", "/v1/admin/academic-resources/0b8d1f4e-3c8a-4c43-9d55-5d1d9a1f0e11/reindex"),
)
_OPEN = (
    ("GET", "/v1/data/library/tree"),
    ("GET", "/v1/data/my-files"),
    ("DELETE", "/v1/data/my-files/0b8d1f4e-3c8a-4c43-9d55-5d1d9a1f0e11"),
    ("GET", "/v1/admin/academic-resources"),
    ("GET", "/v1/admin/academic-resources/tree"),
    ("POST", "/v1/admin/academic-resources/chapters"),
    ("PATCH", "/v1/admin/academic-resources/0b8d1f4e-3c8a-4c43-9d55-5d1d9a1f0e11/publication"),
    ("DELETE", "/v1/admin/academic-resources/0b8d1f4e-3c8a-4c43-9d55-5d1d9a1f0e11"),
    ("GET", "/v1/admin/academic-resources/0b8d1f4e-3c8a-4c43-9d55-5d1d9a1f0e11/versions"),
    ("POST", "/v1/admin/lms-sync/notify"),
    ("GET", "/v1/data/documents"),
    ("POST", "/v1/data/documents/extra"),
    ("POST", "/v1/admin/academic-resources/x/reindex/more"),
)


@pytest.mark.parametrize(("method", "path"), _GATED)
def test_a_closed_gate_refuses_a_manual_upload_before_reading_its_body(method: str, path: str) -> None:
    assert is_manual_upload_request(method, path)
    sent, entered, received = _drive_gate(method, path, state={MANUAL_UPLOAD_STATE: False})

    assert entered == [] and received == 0
    start, body = sent
    assert start["status"] == 503
    assert json.loads(body["body"]) == {
        "error": "service_unavailable", "detail": MANUAL_UPLOAD_DISABLED, "request_id": "req-gate-1",
    }
    assert MANUAL_UPLOAD_DISABLED == "manual_upload_disabled"


@pytest.mark.parametrize(("method", "path"), _GATED)
def test_an_open_gate_passes_a_manual_upload_through(method: str, path: str) -> None:
    sent, entered, _ = _drive_gate(method, path, state={MANUAL_UPLOAD_STATE: True})
    assert entered == [path] and sent[0]["status"] == 204


@pytest.mark.parametrize(("method", "path"), _OPEN)
def test_a_closed_gate_leaves_reading_and_management_open(method: str, path: str) -> None:
    assert not is_manual_upload_request(method, path)
    sent, entered, _ = _drive_gate(method, path, state={MANUAL_UPLOAD_STATE: False})
    assert entered == [path] and sent[0]["status"] == 204


@pytest.mark.parametrize("state", [None, {MANUAL_UPLOAD_STATE: None}, {MANUAL_UPLOAD_STATE: "true"}, {MANUAL_UPLOAD_STATE: 1}])
def test_a_gate_without_a_parsed_switch_fails_closed(state) -> None:
    sent, entered, received = _drive_gate("POST", "/v1/data/documents", state=state)
    assert entered == [] and received == 0 and sent[0]["status"] == 503


def test_the_gate_ignores_non_http_scopes() -> None:
    seen: list[str] = []

    async def downstream(scope, receive, send) -> None:
        seen.append(scope["type"])

    async def nothing():  # pragma: no cover - never awaited
        raise AssertionError

    asyncio.run(ManualUploadGateMiddleware(downstream)({"type": "lifespan"}, nothing, nothing))
    assert seen == ["lifespan"]


# Replays preserve acceptance and authorization without restaging existing work.
def _replay_request(**updates):
    fields = dict(actor=_actor("student", frozenset(), frozenset({"course/hash"})),
                  scope="private", course_ref="course/hash", chapter_ref=None, title="Notes",
                  filename="notes.txt", content_type="text/plain", content=b"same synthetic upload bytes",
                  idempotency_key="readonly-replay-key-001")
    fields.update(updates)
    return fields


@pytest.mark.parametrize("state", ["pending", "processing", "completed", "failed", "cancelled"])
def test_existing_upload_replay_reads_current_acceptance_without_original_or_enqueue(runtime, monkeypatch, state):
    service = LibraryApiService(runtime)
    first = service.stage_file(**_replay_request())
    with runtime.session_factory.begin() as session:
        job = session.get(RagLibraryJob, first.job_id)
        job.state = state
        before_job = (job.id, job.state, job.attempts, job.lease_fence)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("accepted replay performed new upload work")

    for method in ("write_private_original", "write_academic_original", "read_original", "remove_uncommitted_original"):
        monkeypatch.setattr(runtime.original_store, method, forbidden)
    monkeypatch.setattr(LibraryRepository, "stage_source_version", forbidden)
    monkeypatch.setattr(LibraryRepository, "accept_index_job", forbidden)
    statements = []
    engine = runtime.session_factory.kw["bind"]

    def observe(_connection, clause, _multiparams, _params, _options):
        statements.append(clause)

    event.listen(engine, "before_execute", observe)
    try:
        replay = service.stage_file(**_replay_request())
    finally:
        event.remove(engine, "before_execute", observe)
    assert (replay.job_id, replay.resource_id, replay.version_id, replay.status) == (
        first.job_id, first.resource_id, first.version_id, state)
    # Statement structure, not SQLite's omission of FOR UPDATE, proves that
    # the coherent version/job snapshot itself is a nonlocking read.
    snapshots = [statement for statement in statements if getattr(statement, "is_select", False)
                 and "job_version_id" in {column.key for column in statement.selected_columns}]
    assert len(snapshots) == 1 and snapshots[0]._for_update_arg is None
    assert all(getattr(statement, "is_select", False) for statement in statements)
    locking_reads = [statement for statement in statements if statement._for_update_arg is not None]
    assert locking_reads, "replay must retain its resource authorization lock"
    locked_tables = {getattr(table, "name", None) for statement in locking_reads
                     for table in statement.get_final_froms()}
    assert RagLibraryResource.__tablename__ in locked_tables
    assert "rag_identity_retirement_subjects" in locked_tables
    assert not {RagLibraryVersion.__tablename__, RagLibraryJob.__tablename__} & locked_tables, (
        "replay must never lock the worker's version or job rows")
    with runtime.session_factory() as session:
        job = session.get(RagLibraryJob, first.job_id)
        assert (job.id, job.state, job.attempts, job.lease_fence) == before_job
        assert tuple(session.query(model).count() for model in (RagLibraryResource, RagLibraryVersion, RagLibraryJob)) == (1, 1, 1)


def test_existing_upload_replay_still_validates_filename_and_does_not_recover_missing_original(runtime, monkeypatch):
    service = LibraryApiService(runtime)
    first = service.stage_file(**_replay_request())
    with pytest.raises(LibraryConflict, match="filename"):
        service.stage_file(**_replay_request(filename="../notes.txt"))
    with runtime.session_factory() as session:
        path = runtime.original_store._root / session.get(RagLibraryVersion, first.version_id).original_relative_path
    path.unlink()  # This test-created file only; exercise an already-lost original.

    def forbidden(*_args, **_kwargs):
        raise AssertionError("lost-response replay touched the original")

    monkeypatch.setattr(runtime.original_store, "read_original", forbidden)
    monkeypatch.setattr(runtime.original_store, "write_private_original", forbidden)
    assert service.stage_file(**_replay_request()) == first
    assert not path.exists()


def test_existing_upload_replay_keeps_payload_owner_and_current_grant_checks(runtime):
    service = LibraryApiService(runtime)
    first = service.stage_file(**_replay_request())
    with pytest.raises(LibraryConflict, match="idempotency"):
        service.stage_file(**_replay_request(content=b"different content"))
    other = _actor("moderator", frozenset(), frozenset({"course/hash"}))
    with pytest.raises(LibraryAccessDenied):
        service.stage_file(**_replay_request(actor=other, resource_id=first.resource_id))
    with pytest.raises(LibraryAccessDenied):
        service.stage_file(**_replay_request(actor=_actor("student", frozenset(), frozenset())))
    independent = service.stage_file(**_replay_request(actor=other))
    assert independent.resource_id != first.resource_id and independent.version_id != first.version_id
    assert independent.job_id != first.job_id


@pytest.mark.parametrize(("model", "attribute", "value"), [
    (RagLibraryResource, "publication_state", "deletion_pending"), (RagLibraryResource, "publication_state", "deleted"),
    (RagLibraryVersion, "state", "deletion_pending"), (RagLibraryVersion, "state", "deleted"),
    (RagLibraryResource, "lms_source_key", "File:synthetic-readonly-replay"),
])
def test_existing_upload_replay_does_not_bypass_deletion_or_lms_ownership(runtime, model, attribute, value):
    service = LibraryApiService(runtime)
    first = service.stage_file(**_replay_request())
    with runtime.session_factory.begin() as session:
        identifier = first.resource_id if model is RagLibraryResource else first.version_id
        setattr(session.get(model, identifier), attribute, value)
    with pytest.raises(LibraryConflict):
        service.stage_file(**_replay_request())


def test_existing_upload_replay_keeps_catalog_and_config_validation(runtime, monkeypatch):
    with runtime.session_factory.begin() as session:
        session.add(RagLibraryNode(source_system="synthetic", source_id="chapter", local_alias="chapter",
                                  kind="chapter", title="Chapter", course_ref="course/hash"))
    service = LibraryApiService(runtime)
    args = _replay_request(chapter_ref="chapter")
    service.stage_file(**args)
    with runtime.session_factory.begin() as session:
        session.query(RagLibraryNode).filter_by(local_alias="chapter").one().course_ref = "different/course"
    with pytest.raises(LibraryConflict, match="chapter"):
        service.stage_file(**args)


@pytest.mark.parametrize("damage", ["wrong_key", "wrong_kind", "wrong_resource", "wrong_version", "duplicate_index"])
def test_existing_upload_replay_refuses_inconsistent_job_binding(runtime, damage):
    service = LibraryApiService(runtime)
    first = service.stage_file(**_replay_request())
    other = service.stage_file(**_replay_request(idempotency_key="readonly-replay-other", content=b"other"))
    with runtime.session_factory.begin() as session:
        job = session.get(RagLibraryJob, first.job_id)
        if damage == "wrong_key":
            job.job_key = "0" * 64
        elif damage == "wrong_kind":
            job.kind = "cleanup"
        elif damage == "wrong_resource":
            job.resource_id = other.resource_id
        elif damage == "wrong_version":
            job.version_id = other.version_id
        else:
            session.add(RagLibraryJob(job_key="0" * 64, resource_id=first.resource_id,
                                      version_id=first.version_id, kind="index"))
    with pytest.raises(LibraryConflict, match="binding"):
        service.stage_file(**_replay_request())


def test_existing_upload_version_without_job_keeps_enqueue_fallback_without_original_write(runtime, monkeypatch):
    service = LibraryApiService(runtime)
    first = service.stage_file(**_replay_request())
    with runtime.session_factory.begin() as session:
        session.delete(session.get(RagLibraryJob, first.job_id))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("existing version must not rewrite the original")

    monkeypatch.setattr(runtime.original_store, "write_private_original", forbidden)
    replay = service.stage_file(**_replay_request())
    assert replay.resource_id == first.resource_id and replay.version_id == first.version_id
    assert replay.job_id != first.job_id and replay.status == "pending"
