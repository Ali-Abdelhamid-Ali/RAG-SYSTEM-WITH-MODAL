"""The LMS course button's selection route, without a database (M13, T16).

``PUT /v1/chats/{chat_id}/library-selection`` stores the course whose LMS page
the student opened as the chosen course of the assistant DM.  The route, its
body, and the library check (``resolve_lms_course_preselection``) are tested
here with stand-ins; the storage is tested on MariaDB in
``test/scr/DB/crud/test_course_preselection.py`` and the signed HTTP path in
the api-flow journey (``_journey.chat_library_selection``).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from scr.integrations import library_api, lms_contract
from scr.integrations import raven_chat_service as service
from scr.integrations.chat_access import ResolvedChatAccess
from scr.stores.access import StudentAccessContext
from scr.stores.library.contracts import LibraryActor, canonical_lms_course_ref

STUDENT = "student@example.invalid"
IDENTITY_EPOCH = "a" * 64
ANATOMY = canonical_lms_course_ref("anatomy-101")


# --- the request body --------------------------------------------------------


def test_the_course_name_mirror_has_the_lms_contract_pattern_and_bound() -> None:
    assert service._LMS_COURSE_NAME.pattern == lms_contract._TEXT_PATTERN
    assert service.MAX_LMS_COURSE_NAME_LENGTH == lms_contract.MAX_LMS_NAME_LENGTH


@pytest.mark.parametrize("name", ["anatomy-101", "علم التشريح 1", "A" * 140, "x"])
def test_an_lms_course_name_is_accepted(name: str) -> None:
    assert service.ChatLibrarySelectionRequest(lms_course=name).lms_course == name


@pytest.mark.parametrize(
    "body",
    [
        {"lms_course": ""},
        {"lms_course": " anatomy"},
        {"lms_course": "anatomy "},
        {"lms_course": "ana​tomy"},
        {"lms_course": "ana\ntomy"},
        {"lms_course": "A" * 141},
        {"lms_course": 101},
        {},
        {"lms_course": "anatomy-101", "owner_user_id": STUDENT},
    ],
)
def test_a_malformed_body_is_refused(body: dict) -> None:
    with pytest.raises(ValidationError):
        service.ChatLibrarySelectionRequest.model_validate(body)


# --- the library check -------------------------------------------------------


def _library(monkeypatch: pytest.MonkeyPatch, *, offered: tuple[str, ...], allowed: frozenset[str]) -> list[str]:
    seen: list[str] = []

    async def resolve(_request, *, owner_user_id: str):
        seen.append(owner_user_id)
        actor = LibraryActor(owner_user_id, frozenset(), allowed)
        return SimpleNamespace(actor=actor, runtime=SimpleNamespace(session_factory=object()))

    class Management:
        def __init__(self, _factory) -> None:
            pass

        def list_selectable_courses(self, *, actor):
            assert actor.owner_user_id == STUDENT
            return tuple(SimpleNamespace(ref=ref) for ref in offered)

    monkeypatch.setattr(library_api, "resolve_library_actor_for_owner", resolve)
    monkeypatch.setattr(library_api, "LibraryManagementService", Management)
    return seen


def _resolve(name: str = "anatomy-101") -> str:
    return asyncio.run(library_api.resolve_lms_course_preselection(object(), owner_user_id=STUDENT, lms_course=name))


def test_an_offered_lms_course_resolves_to_its_menu_key(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _library(monkeypatch, offered=(ANATOMY,), allowed=frozenset({ANATOMY}))
    assert _resolve() == ANATOMY
    # Grants are resolved fresh for the signed owner, never cached.
    assert seen == [STUDENT]


def test_a_course_offered_through_a_programme_link_is_accepted_without_its_own_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _library(monkeypatch, offered=(ANATOMY,), allowed=frozenset({"course/" + "c" * 64}))
    assert _resolve() == ANATOMY


def test_a_granted_course_with_nothing_indexed_is_a_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    _library(monkeypatch, offered=(), allowed=frozenset({ANATOMY}))
    with pytest.raises(HTTPException) as raised:
        _resolve()
    assert (raised.value.status_code, raised.value.detail) == (409, "course_not_selectable")


def test_a_course_the_student_is_not_enrolled_in_is_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    _library(monkeypatch, offered=(canonical_lms_course_ref("physiology"),), allowed=frozenset())
    with pytest.raises(HTTPException) as raised:
        _resolve()
    assert (raised.value.status_code, raised.value.detail) == (403, "course_not_allowed")


def test_no_library_runtime_is_the_canonical_503() -> None:
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    with pytest.raises(HTTPException) as raised:
        asyncio.run(library_api.resolve_lms_course_preselection(request, owner_user_id=STUDENT, lms_course="anatomy"))
    assert (raised.value.status_code, raised.value.detail) == (503, "library_not_configured")


# --- the route -----------------------------------------------------------------


def _access(chat_id, *, channel: str | None = "dm-student") -> ResolvedChatAccess:
    return ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id=STUDENT, role="student", course_offering_ids=(), identity_epoch=IDENTITY_EPOCH),
        owner_kind="raven",
        site="lms.example",
        channel_id=channel,
        session_factory="session-factory",
        cursor_secret=b"x" * 32,
    )


def _route(monkeypatch: pytest.MonkeyPatch, *, channel: str | None = "dm-student", resolve=None, store=None):
    stored: list[dict] = []

    async def access(_request, chat_id, *, state_changing: bool):
        assert state_changing is True
        return _access(chat_id, channel=channel)

    async def resolved(_request, *, owner_user_id: str, lms_course: str) -> str:
        assert owner_user_id == STUDENT and lms_course == "anatomy-101"
        return ANATOMY

    def preselect(session_factory, **kwargs):
        assert session_factory == "session-factory"
        stored.append(kwargs)

    monkeypatch.setattr(service, "resolve_chat_access", access)
    monkeypatch.setattr(service, "resolve_lms_course_preselection", resolve or resolved)
    monkeypatch.setattr(service, "preselect_native_course", store or preselect)
    return stored


def _call(chat_id=None):
    payload = service.ChatLibrarySelectionRequest(lms_course="anatomy-101")
    return asyncio.run(service.set_chat_library_selection(chat_id or uuid4(), payload, object()))


def test_the_route_stores_the_course_for_the_signed_owner_and_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = _route(monkeypatch)
    receipt = _call()
    assert receipt.model_dump() == {"status": "selected"}
    assert stored == [{
        "owner_user_id": STUDENT, "site": "lms.example", "channel_id": "dm-student", "course_key": ANATOMY,
        "identity_epoch": IDENTITY_EPOCH,
    }]


def test_a_refused_course_stores_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def forbidden(_request, **_kwargs):
        raise HTTPException(status_code=403, detail="course_not_allowed")

    stored = _route(monkeypatch, resolve=forbidden)
    with pytest.raises(HTTPException) as raised:
        _call()
    assert raised.value.status_code == 403
    assert stored == []


def test_access_without_a_channel_claim_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = _route(monkeypatch, channel=None)
    with pytest.raises(HTTPException) as raised:
        _call()
    assert (raised.value.status_code, raised.value.detail) == (404, "not_found")
    assert stored == []


def test_a_storage_refusal_is_a_422_not_a_500(monkeypatch: pytest.MonkeyPatch) -> None:
    def invalid(_factory, **_kwargs):
        raise ValueError("course selection reference is invalid")

    _route(monkeypatch, store=invalid)
    with pytest.raises(HTTPException) as raised:
        _call()
    assert (raised.value.status_code, raised.value.detail) == (422, "invalid_library_selection")


def test_only_the_shared_app_mounts_the_route() -> None:
    import inspect

    from scr.integrations import raven_chat_app

    paths = {route.path for route in service.library_selection_router.routes}
    assert paths == {"/v1/chats/{chat_id}/library-selection"}
    # Not on the router both apps include, and never installed by the
    # standalone chat app (it has no library runtime).
    assert not paths & {route.path for route in service.raven_router.routes}
    assert "install_library_selection_routes" not in inspect.getsource(raven_chat_app)


# --- clearing (review fix: the DM's choice must be forgettable) ----------------


def _clear_route(monkeypatch: pytest.MonkeyPatch, *, channel: str | None = "dm-student", store=None):
    cleared: list[dict] = []

    async def access(_request, chat_id, *, state_changing: bool):
        assert state_changing is True
        return _access(chat_id, channel=channel)

    def clear(session_factory, **kwargs):
        assert session_factory == "session-factory"
        cleared.append(kwargs)

    async def no_library(*_args, **_kwargs):  # clearing never consults the library
        raise AssertionError("the library was consulted to clear a choice")

    monkeypatch.setattr(service, "resolve_chat_access", access)
    monkeypatch.setattr(service, "resolve_lms_course_preselection", no_library)
    monkeypatch.setattr(service, "clear_preselected_native_course", store or clear)
    return cleared


def test_the_clear_route_forgets_the_choice_for_the_signed_owner_and_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    cleared = _clear_route(monkeypatch)
    receipt = asyncio.run(service.clear_chat_library_selection(uuid4(), object()))
    assert receipt.model_dump() == {"status": "cleared"}
    assert cleared == [{"owner_user_id": STUDENT, "site": "lms.example", "channel_id": "dm-student",
                        "identity_epoch": IDENTITY_EPOCH}]


def test_the_clear_route_without_a_channel_claim_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    cleared = _clear_route(monkeypatch, channel=None)
    with pytest.raises(HTTPException) as raised:
        asyncio.run(service.clear_chat_library_selection(uuid4(), object()))
    assert (raised.value.status_code, raised.value.detail) == (404, "not_found")
    assert cleared == []


def test_a_clear_storage_refusal_is_a_422_not_a_500(monkeypatch: pytest.MonkeyPatch) -> None:
    def invalid(_factory, **_kwargs):
        raise ValueError("channel_id is invalid")

    _clear_route(monkeypatch, store=invalid)
    with pytest.raises(HTTPException) as raised:
        asyncio.run(service.clear_chat_library_selection(uuid4(), object()))
    assert (raised.value.status_code, raised.value.detail) == (422, "invalid_library_selection")


def test_both_selection_methods_share_one_path() -> None:
    methods = {(route.path, method) for route in service.library_selection_router.routes for method in route.methods}
    assert methods == {
        ("/v1/chats/{chat_id}/library-selection", "PUT"),
        ("/v1/chats/{chat_id}/library-selection", "DELETE"),
    }
