"""The mobile API's port adapters and wiring (``composition.py``, review-fix-a; moved from ``test_routes.py``)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import anyio
import pytest
from fastapi import FastAPI, HTTPException

import scr.integrations.assistant_mobile.composition as composition
from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, BearerVerificationPolicy
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.stores.library.contracts import LibraryAccessDenied, LibraryConflict, LibraryNotFound
from scr.shared.student_principal import StudentPrincipal
from scr.integrations.assistant_mobile.composition import (
    BearerTokenIdentity,
    FrappeEnrollmentReader,
    LifecycleJobAcceptor,
    MobileQuestionSources,
    RequestSelectionResolver,
    build_assistant_mobile_service,
    install_assistant_mobile_routes,
)
from scr.integrations.assistant_mobile.service import (
    AssistantMobileService,
    EnrollmentReader,
    JobAcceptor,
    MobileRefusal,
    MobileUnavailable,
    SelectionResolver,
    SourceFactory,
    TokenIdentity,
    TurnCitationReader,
)
from scr.integrations.frappe_rest.errors import FrappeAuthError, FrappeUnavailable
from scr.integrations.raven_job_service import RavenJobQueueFull, RavenJobServiceError
from scr.integrations.raven_native_source import RavenNativeSourceDenied
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias
from scr.shared.bidi import BidiSettings, isolate_ltr_runs


_FRAPPE_SOURCE = SimpleNamespace(source="frappe_rest")
_SECRET = "s" * 40
_REST_CLIENT = SimpleNamespace(settings=SimpleNamespace(identity_cache_seconds=300.0, identity_cache_entries=512))


def _dev_identities(tmp_path):
    from scr.integrations.dev_identity import DevIdentityFile, StaticStudentIdentity

    return StaticStudentIdentity(DevIdentityFile.model_validate(
        {"users": {"student01@example.com": {"roles": ["Student"], "lms_courses": ["ANATOMY"]}}}
    ))


# -- the port adapters -----------------------------------------------------------


def test_enrolment_is_one_live_service_read_and_an_error_is_503() -> None:
    calls = []

    class Client:
        def list_enrollments(self, user, *, course=None, limit=500):
            calls.append((user, course, limit))
            return [{"course": course}] if course == "eye-anatomy" else []

    reader = FrappeEnrollmentReader(Client())
    assert reader.is_enrolled(owner_user_id="s", course="eye-anatomy") is True
    assert reader.is_enrolled(owner_user_id="s", course="other") is False
    assert calls == [("s", "eye-anatomy", 1), ("s", "other", 1)]

    class Down:
        def list_enrollments(self, *args, **kwargs):
            raise FrappeUnavailable("down")

    with pytest.raises(MobileUnavailable):
        FrappeEnrollmentReader(Down()).is_enrolled(owner_user_id="s", course="eye-anatomy")


def test_an_enrolment_yes_is_remembered_for_the_identity_window_and_a_no_never() -> None:
    """Capacity plan 2026-11-09: 300 questions of one course read Frappe once per student."""
    from scr.integrations.frappe_rest.identity import TtlCache

    calls: list[tuple[str, str]] = []
    now = [0.0]
    enrolled = {("s", "eye-anatomy")}

    class Client:
        def list_enrollments(self, user, *, course=None, limit=500):
            calls.append((user, course))
            return [{"course": course}] if (user, course) in enrolled else []

    reader = FrappeEnrollmentReader(Client(), cache=TtlCache(ttl_seconds=300, max_entries=512, clock=lambda: now[0]))
    assert all(reader.is_enrolled(owner_user_id="s", course="eye-anatomy") for _ in range(300))
    assert calls == [("s", "eye-anatomy")]
    assert reader.is_enrolled(owner_user_id="s", course="other") is False
    enrolled.add(("s", "other"))
    assert reader.is_enrolled(owner_user_id="s", course="other") is True, "a no is never remembered"
    now[0] = 300.0
    enrolled.clear()
    assert reader.is_enrolled(owner_user_id="s", course="eye-anatomy") is False, "the window ended"


def test_the_built_rest_service_remembers_enrolments_for_the_frappe_identity_window(monkeypatch) -> None:
    app = FastAPI()
    rest = SimpleNamespace(mode="rest", rest_client=lambda: _REST_CLIENT, identity_source=_FRAPPE_SOURCE,
                           bidi_settings=BidiSettings())
    monkeypatch.setattr(composition, "raven_integration_for", lambda _app: rest)
    app.state.raven_chat_settings = SimpleNamespace(site="college.test")
    app.state.raven_chat_session_factory = lambda: None
    app.state.raven_job_service = object()
    app.state.rag_library_runtime = object()
    cache = build_assistant_mobile_service(app).enrollments._cache
    assert (cache._ttl, cache._max) == (300.0, 512)


def test_a_whole_course_and_a_lesson_resolve_through_the_existing_validators(monkeypatch) -> None:
    seen = []

    async def saved(request, *, owner_user_id, course_keys, images):
        seen.append(("course", owner_user_id, course_keys, images))
        return "whole-course"

    async def native(request, *, owner_user_id, course_ref, lesson_refs, images, private_resource_ids=()):
        seen.append(("lesson", owner_user_id, course_ref, lesson_refs, images))
        return "lesson"

    monkeypatch.setattr(composition, "resolve_saved_course_selection", saved)
    monkeypatch.setattr(composition, "resolve_native_library_selection", native)
    resolver = RequestSelectionResolver(object())
    assert anyio.run(lambda: resolver.resolve(owner_user_id="s", course="eye-anatomy", lesson=None)) == "whole-course"
    assert anyio.run(lambda: resolver.resolve(owner_user_id="s", course="eye-anatomy", lesson="cornea",
                                              images=("img",))) == "lesson"
    ref = canonical_lms_course_ref("eye-anatomy")
    assert seen == [("course", "s", (ref,), ()), ("lesson", "s", ref, (lms_node_alias("lesson", "cornea"),), ("img",))]


def test_a_selection_of_lessons_and_own_files_narrows_the_search_to_them(monkeypatch) -> None:
    """2026-11-04: exactly the chosen lessons and the student's own files, nothing else of the course."""
    from uuid import uuid4

    seen = {}

    async def native(request, **kwargs):
        seen.update(kwargs)
        return "selection"

    monkeypatch.setattr(composition, "resolve_native_library_selection", native)
    own = uuid4()
    result = anyio.run(lambda: RequestSelectionResolver(object()).resolve(
        owner_user_id="s", course="eye-anatomy", lesson=None, lessons=("cornea", "lens"), files=(own,)))
    assert result == "selection"
    assert seen["lesson_refs"] == (lms_node_alias("lesson", "cornea"), lms_node_alias("lesson", "lens"))
    assert seen["private_resource_ids"] == (own,)


def test_a_foreign_file_is_unavailable_never_not_enrolled(monkeypatch) -> None:
    from uuid import uuid4

    async def refuse(request, **kwargs):
        raise HTTPException(status_code=403, detail="x")

    monkeypatch.setattr(composition, "resolve_native_library_selection", refuse)
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: RequestSelectionResolver(object()).resolve(
            owner_user_id="s", course="c", lesson=None, files=(uuid4(),)))
    assert refused.value.status_code == 417


@pytest.mark.parametrize(("status", "expected"), [(403, 403), (404, 417), (422, 417), (409, 417)])
def test_a_library_refusal_maps_onto_the_contract(monkeypatch, status, expected) -> None:
    async def refuse(request, **kwargs):
        raise HTTPException(status_code=status, detail="x")

    monkeypatch.setattr(composition, "resolve_native_library_selection", refuse)
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: RequestSelectionResolver(object()).resolve(owner_user_id="s", course="c", lesson="l"))
    assert refused.value.status_code == expected


def test_a_library_outage_is_503(monkeypatch) -> None:
    async def down(request, **kwargs):
        raise HTTPException(status_code=503, detail="library_identity_unavailable")

    monkeypatch.setattr(composition, "resolve_saved_course_selection", down)
    with pytest.raises(MobileUnavailable):
        anyio.run(lambda: RequestSelectionResolver(object()).resolve(owner_user_id="s", course="c", lesson=None))


def test_the_acceptor_uses_the_native_acceptance_use_case() -> None:
    job_id = uuid4()

    class JobService:
        def __init__(self, error=None):
            self.error, self.calls = error, []

        async def accept_verified_raven_source(self, source, **kwargs):
            self.calls.append((source, kwargs))
            if self.error is not None:
                raise self.error
            return SimpleNamespace(job_id=job_id)

    service = JobService()
    assert anyio.run(lambda: LifecycleJobAcceptor(service).accept("source", library_selection="sel")) == job_id
    assert service.calls == [("source", {"library_selection": "sel"})]
    with pytest.raises(MobileUnavailable):
        anyio.run(lambda: LifecycleJobAcceptor(JobService(RavenJobQueueFull("full"))).accept("s", library_selection="x"))
    with pytest.raises(MobileRefusal):
        anyio.run(lambda: LifecycleJobAcceptor(JobService(RavenJobServiceError("conflict"))).accept("s", library_selection="x"))


def test_the_service_is_built_only_in_rest_mode_with_the_runtime(monkeypatch) -> None:
    app = FastAPI()
    legacy = SimpleNamespace(mode="legacy_bridge")
    monkeypatch.setattr(composition, "raven_integration_for", lambda _app: legacy)
    assert build_assistant_mobile_service(app) is None
    rest = SimpleNamespace(mode="rest", rest_client=lambda: _REST_CLIENT, identity_source=_FRAPPE_SOURCE,
                           bidi_settings=BidiSettings())
    monkeypatch.setattr(composition, "raven_integration_for", lambda _app: rest)
    assert build_assistant_mobile_service(app) is None, "no chat runtime yet"
    app.state.raven_chat_settings = SimpleNamespace(site="college.test")
    app.state.raven_chat_session_factory = lambda: None
    app.state.raven_job_service = object()
    assert build_assistant_mobile_service(app) is None, "no library runtime"
    app.state.rag_library_runtime = object()
    service = build_assistant_mobile_service(app)
    assert isinstance(service, AssistantMobileService) and service.site == "college.test"


def test_the_built_service_runs_over_one_adapter_per_port(monkeypatch) -> None:
    app = FastAPI()
    rest = SimpleNamespace(mode="rest", rest_client=lambda: _REST_CLIENT, identity_source=_FRAPPE_SOURCE,
                           bidi_settings=BidiSettings())
    monkeypatch.setattr(composition, "raven_integration_for", lambda _app: rest)
    app.state.raven_chat_settings = SimpleNamespace(site="college.test")
    app.state.raven_chat_session_factory = lambda: None
    app.state.raven_job_service = object()
    app.state.rag_library_runtime = object()
    service = build_assistant_mobile_service(app)
    assert isinstance(service.verifier, TokenIdentity) and isinstance(service.enrollments, EnrollmentReader)
    assert isinstance(service.acceptor, JobAcceptor) and isinstance(service.source_factory, SourceFactory)
    assert isinstance(service.citation_reader, TurnCitationReader)
    assert isinstance(service.selections(object()), SelectionResolver)
    # Plan P3: the answer and the titles leave through the integration's bidi setting.
    assert service.present_text("القلب {{1}}") == isolate_ltr_runs("القلب {{1}}")


def test_the_token_adapter_turns_a_refusal_into_401_an_outage_into_503_and_throttling_into_429() -> None:
    for error, expected in ((FrappeAuthError("no", status=401), MobileRefusal), (FrappeUnavailable("down"), MobileUnavailable)):
        def refuse(self, token, error=error):
            raise error
        verifier = composition.mobile_bearer_verifier(
            type("R", (), {"introspect_token": refuse, "get_logged_user": refuse})(),
            AssistantMobileSettings(token_cache_seconds=0, failed_auth_per_minute=1),
        )
        identity = BearerTokenIdentity(verifier)
        with pytest.raises(expected) as raised:
            identity.verify("token", client_ip="203.0.113.9")
        if expected is MobileRefusal:
            assert raised.value.status_code == 401
            with pytest.raises(MobileRefusal) as throttled:
                identity.verify("other", client_ip="203.0.113.9")
            assert throttled.value.status_code == 429


def test_the_mobile_verifier_is_built_from_the_typed_settings() -> None:
    settings = AssistantMobileSettings(
        token_cache_seconds=120, token_negative_cache_seconds=7, allowed_client_ids=("a_app", "b_app"),
        failed_auth_per_minute=4,
    )
    verifier = composition.mobile_bearer_verifier(SimpleNamespace(), settings)
    assert isinstance(verifier, BearerIdentityVerifier)
    assert verifier._policy == BearerVerificationPolicy(
        allowed_client_ids=frozenset({"a_app", "b_app"}), cache_seconds=120, negative_cache_seconds=7, channel="mobile"
    )
    assert verifier._limiter._limit == 4


def test_a_refused_source_is_a_417() -> None:
    def refuse(**_kwargs):
        raise RavenNativeSourceDenied("invalid native message content")

    with pytest.raises(MobileRefusal) as refused:
        MobileQuestionSources(refuse)(owner_user_id="s")
    assert refused.value.status_code == 417


def test_the_routes_are_mounted_by_the_composition_root() -> None:
    app = FastAPI()
    install_assistant_mobile_routes(app)
    # Against ``app.openapi()``, never an ``app.routes`` walk (CLAUDE.md §10).
    assert set(app.openapi()["paths"]) == {
        "/v1/assistant/ask", "/v1/assistant/turns", "/v1/assistant/turns/{request_id}", "/v1/assistant/status",
        "/v1/assistant/files", "/v1/assistant/files/{file_id}", "/v1/assistant/courses",
        "/v1/assistant/courses/{course}/lessons", "/v1/assistant/conversations",
    }


# -- dev_static (the local backend, 2026-11-01) -----------------------------------


def test_the_dev_token_names_a_user_of_the_identity_file(tmp_path) -> None:
    identity = composition.DevStaticTokenIdentity(secret=_SECRET, identities=_dev_identities(tmp_path))
    assert isinstance(identity, TokenIdentity)
    assert identity.verify(f"{_SECRET}:student01@example.com", client_ip="127.0.0.1") == StudentPrincipal(
        sub="student01@example.com", role="student", channel="mobile", client_id="dev_static", expires_at=None
    )
    for token in ("student01@example.com", "wrong:student01@example.com", f"{_SECRET}:nobody@example.com", _SECRET):
        with pytest.raises(MobileRefusal) as refused:
            identity.verify(token, client_ip="127.0.0.1")
        assert refused.value.status_code == 401


def test_the_dev_enrolments_are_the_identity_file_courses(tmp_path) -> None:
    reader = composition.DevStaticEnrollmentReader(_dev_identities(tmp_path))
    assert isinstance(reader, EnrollmentReader)
    assert reader.is_enrolled(owner_user_id="student01@example.com", course="ANATOMY")
    assert not reader.is_enrolled(owner_user_id="student01@example.com", course="PHYSIO")
    assert not reader.is_enrolled(owner_user_id="nobody@example.com", course="ANATOMY")


def test_dev_static_builds_the_service_without_any_frappe_client(monkeypatch, tmp_path) -> None:
    app = FastAPI()
    identities = _dev_identities(tmp_path)

    def no_frappe():
        raise AssertionError("dev_static must not build a Frappe client")

    integration = SimpleNamespace(
        mode="rest", rest_client=no_frappe, identity_source=SimpleNamespace(source="dev_static"),
        bidi_settings=BidiSettings(),
        library_identity_client=lambda: identities,
    )
    monkeypatch.setattr(composition, "raven_integration_for", lambda _app: integration)
    app.state.raven_chat_settings = SimpleNamespace(site="college.test", service_token=_SECRET)
    app.state.raven_chat_session_factory = lambda: None
    app.state.raven_job_service = object()
    app.state.rag_library_runtime = object()
    service = build_assistant_mobile_service(app)
    assert isinstance(service.verifier, composition.DevStaticTokenIdentity)
    assert isinstance(service.enrollments, composition.DevStaticEnrollmentReader)


def test_dev_static_with_a_token_site_checks_real_tokens_but_keeps_local_enrolments(monkeypatch, tmp_path) -> None:
    app = FastAPI()
    identities = _dev_identities(tmp_path)
    integration = SimpleNamespace(
        mode="rest", rest_client=lambda: (_ for _ in ()).throw(AssertionError("no service client")),
        identity_source=SimpleNamespace(source="dev_static"), bidi_settings=BidiSettings(),
        library_identity_client=lambda: identities,
    )
    monkeypatch.setattr(composition, "raven_integration_for", lambda _app: integration)
    app.state.raven_chat_settings = SimpleNamespace(site="college.test", service_token=_SECRET)
    app.state.raven_chat_session_factory = lambda: None
    app.state.raven_job_service = object()
    app.state.rag_library_runtime = object()
    settings = AssistantMobileSettings(dev_token_site="https://site.example")
    service = build_assistant_mobile_service(app, settings=settings)
    assert isinstance(service.verifier, composition.BearerTokenIdentity)
    assert isinstance(service.enrollments, composition.DevStaticEnrollmentReader)


# -- student files adapter ---------------------------------------------------------

def _verified_file_request(owner):
    principal = StudentPrincipal(sub=owner, role="student", channel="mobile", client_id="eye_college_mobile",
                                 expires_at=None, identity_epoch="a" * 64)
    return SimpleNamespace(state=SimpleNamespace(mobile_upload_principal=principal))


@pytest.mark.parametrize(("error", "status"), [
    (LibraryAccessDenied("x"), 403), (LibraryNotFound("x"), 404), (LibraryConflict("x"), 417),
    (RuntimeError("x"), 503),
])
def test_the_files_adapter_maps_library_errors_onto_the_contract(monkeypatch, error, status) -> None:
    resolved = SimpleNamespace(actor=SimpleNamespace(owner_user_id="s@x", identity_epoch="a" * 64), runtime="runtime")

    async def actor(request, *, owner_user_id, fresh_identity=False):
        return resolved

    class Failing:
        def __init__(self, runtime):
            pass

        def stage(self, **arguments):
            raise error

    monkeypatch.setattr(composition, "resolve_library_actor_for_owner", actor)
    monkeypatch.setattr(composition, "StudentFiles", Failing)
    adapter = composition.RequestStudentFiles(request=_verified_file_request("s@x"))
    call = adapter.stage(owner_user_id="s@x", course="C1", filename="a.pdf", content_type="application/pdf",
                         content=b"%PDF-", idempotency_key="mobile-key-0000000001")
    if status == 503:
        with pytest.raises(composition.MobileUnavailable):
            anyio.run(lambda: call)
    else:
        with pytest.raises(composition.MobileRefusal) as refused:
            anyio.run(lambda: call)
        assert refused.value.status_code == status


def test_deleting_another_students_file_is_404_not_403(monkeypatch) -> None:
    async def actor(request, *, owner_user_id, fresh_identity=False):
        return SimpleNamespace(actor="actor", runtime="runtime")

    class Foreign:
        def __init__(self, runtime):
            pass

        def delete(self, **arguments):
            raise LibraryAccessDenied("private resource ownership does not match")

    monkeypatch.setattr(composition, "resolve_library_actor_for_owner", actor)
    monkeypatch.setattr(composition, "StudentFiles", Foreign)
    with pytest.raises(composition.MobileRefusal) as refused:
        anyio.run(lambda: composition.RequestStudentFiles(request=object()).delete(
            owner_user_id="b@x", file_id="6f1c1f4e-6c3a-4f1e-9b9a-2d5f3c1e0a11"))
    assert refused.value.status_code == 404


def _delete_with(monkeypatch, error: Exception | None):
    async def actor(request, *, owner_user_id, fresh_identity=False):
        return SimpleNamespace(actor="actor", runtime="runtime")

    class Library:
        def __init__(self, runtime):
            pass

        def delete(self, **arguments):
            if error is not None:
                raise error
            return ()

    monkeypatch.setattr(composition, "resolve_library_actor_for_owner", actor)
    monkeypatch.setattr(composition, "StudentFiles", Library)
    return anyio.run(lambda: composition.RequestStudentFiles(request=object()).delete(
        owner_user_id="a@x", file_id="6f1c1f4e-6c3a-4f1e-9b9a-2d5f3c1e0a11"))


# Plan 1.2 (2026-11-10): a repeated delete is safe; the library checks ownership first.

def test_a_second_delete_of_a_file_still_being_deleted_is_the_same_success(monkeypatch) -> None:
    assert _delete_with(monkeypatch, None) is None
    assert _delete_with(monkeypatch, LibraryConflict("resource is being deleted", code="resource_being_deleted")) is None


@pytest.mark.parametrize("error", [
    LibraryConflict("resource is deleted", code="resource_deleted"),
    LibraryAccessDenied("private resource ownership does not match"),
    LibraryNotFound("library resource not found"),
])
def test_a_delete_after_completion_or_of_a_foreign_file_is_404(monkeypatch, error) -> None:
    with pytest.raises(composition.MobileRefusal) as refused:
        _delete_with(monkeypatch, error)
    assert (refused.value.status_code, refused.value.message) == (404, "File not found.")


def test_other_conflicts_of_a_delete_stay_the_generic_refusal(monkeypatch) -> None:
    with pytest.raises(composition.MobileRefusal) as refused:
        _delete_with(monkeypatch, LibraryConflict("deletion-pending version has no cleanup job"))
    assert refused.value.status_code == 417


# Plan 1.4 (2026-11-10): a request_id reused with different files says so.

def test_a_reused_request_id_is_417_with_its_own_message(monkeypatch) -> None:
    async def actor(request, *, owner_user_id, fresh_identity=False):
        return SimpleNamespace(actor=SimpleNamespace(owner_user_id=owner_user_id, identity_epoch="a" * 64), runtime="runtime")

    class Reused:
        def __init__(self, runtime):
            pass

        def stage(self, **arguments):
            raise LibraryConflict("idempotency key is already bound to a different request",
                                  code="idempotency_key_reused")

    monkeypatch.setattr(composition, "resolve_library_actor_for_owner", actor)
    monkeypatch.setattr(composition, "StudentFiles", Reused)
    with pytest.raises(composition.MobileRefusal) as refused:
        anyio.run(lambda: composition.RequestStudentFiles(request=_verified_file_request("s@x")).stage(
            owner_user_id="s@x", course="C1", filename="a.pdf", content_type="application/pdf", content=b"%PDF-",
            idempotency_key="mobile-key-0000000001"))
    assert (refused.value.status_code, refused.value.message) == (
        417, "request_id was already used with different files.")


# Plan 1.3 (2026-11-10): the batch check is the library's own file check, with no write.

def test_validate_runs_the_librarys_file_check_and_maps_a_refusal_to_417() -> None:
    adapter = composition.RequestStudentFiles(request=object())
    assert anyio.run(lambda: adapter.validate(filename="a.pdf", content_type="application/pdf",
                                              content=b"%PDF-1.7")) is None
    for filename, content_type, content in (("run.exe", "application/octet-stream", b"MZ"),
                                            ("a.pdf", "application/pdf", b"not a pdf"),
                                            ("a.pdf", "application/pdf", b"")):
        with pytest.raises(composition.MobileRefusal) as refused:
            anyio.run(lambda: adapter.validate(filename=filename, content_type=content_type, content=content))
        assert refused.value.status_code == 417


def test_an_unenrolled_actor_is_403(monkeypatch) -> None:
    async def actor(request, *, owner_user_id, fresh_identity=False):
        raise HTTPException(status_code=403, detail="forbidden")

    monkeypatch.setattr(composition, "resolve_library_actor_for_owner", actor)
    with pytest.raises(composition.MobileRefusal) as refused:
        anyio.run(lambda: composition.RequestStudentFiles(request=object()).page(
            owner_user_id="s@x", course="C1", limit=10, before=None))
    assert refused.value.status_code == 403


# -- plan 2026-11-10 (phase 1): the adapters' refusals carry a fixed reason ----------


def test_the_adapters_refusals_name_their_reasons(monkeypatch) -> None:
    from uuid import uuid4

    def refuse(self, token):
        raise FrappeAuthError("no", status=401)

    def down(self, token):
        raise FrappeUnavailable("down")

    for call, reason in ((refuse, "introspect_refused"), (down, "frappe_unavailable")):
        verifier = composition.mobile_bearer_verifier(
            type("R", (), {"introspect_token": call, "get_logged_user": call})(),
            AssistantMobileSettings(token_cache_seconds=0, failed_auth_per_minute=1),
        )
        with pytest.raises((MobileRefusal, MobileUnavailable)) as raised:
            BearerTokenIdentity(verifier).verify("token", client_ip="203.0.113.9")
        assert raised.value.reason == reason
        if call is refuse:
            with pytest.raises(MobileRefusal) as throttled:
                BearerTokenIdentity(verifier).verify("other", client_ip="203.0.113.9")
            assert throttled.value.reason == "auth_throttled"

    async def forbidden(request, **kwargs):
        raise HTTPException(status_code=403, detail="x")

    monkeypatch.setattr(composition, "resolve_native_library_selection", forbidden)
    with pytest.raises(MobileRefusal) as foreign:
        anyio.run(lambda: RequestSelectionResolver(object()).resolve(
            owner_user_id="s", course="c", lesson=None, files=(uuid4(),)))
    assert foreign.value.reason == "foreign_file"
    with pytest.raises(MobileRefusal) as enrolment:
        anyio.run(lambda: RequestSelectionResolver(object()).resolve(owner_user_id="s", course="c", lesson="l"))
    assert enrolment.value.reason == "not_enrolled"

    class JobService:
        def __init__(self, error):
            self.error = error

        async def accept_verified_raven_source(self, source, **kwargs):
            raise self.error

    with pytest.raises(MobileUnavailable) as full:
        anyio.run(lambda: LifecycleJobAcceptor(JobService(RavenJobQueueFull("full"))).accept("s", library_selection="x"))
    assert full.value.reason == "queue_full"
    with pytest.raises(MobileRefusal) as conflict:
        anyio.run(lambda: LifecycleJobAcceptor(JobService(RavenJobServiceError("c"))).accept("s", library_selection="x"))
    assert conflict.value.reason == "job_not_accepted"

    def denied(**_kwargs):
        raise RavenNativeSourceDenied("invalid native message content")

    with pytest.raises(MobileRefusal) as source:
        MobileQuestionSources(denied)(owner_user_id="s")
    assert source.value.reason == "source_refused"
