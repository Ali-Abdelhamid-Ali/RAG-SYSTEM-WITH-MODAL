"""Every signed operation refuses what the security model says it refuses.

api-flow-marker: p15-test-security-v1

Runs without a database: each refusal happens before any handler needs one.
The operation list is the running app's rendered schema; requests are signed
with throwaway keys through the real RFC 9421 verifier.  "Never entered"
means the request did not reach the innermost user middleware -- i.e. the
signed pre-parse layer refused it before FastAPI decoded the body.

These sweeps deliberately do not count as coverage: a sweep that covers
whatever the schema says would let a new operation ship untested.
"""
from __future__ import annotations

import json
import re
from uuid import uuid4

import pytest

from scr.shared.service_auth import ServicePurpose

from ._retirement_admission import install_admission
from . import _harness as h
from . import _journey as j
from . import _schema as s

# Every runtime is signed now: the one development-auth profile
# (``legacy-local``) left the matrix with the retired local-anonymous chat.
SIGNED_RUNTIMES = h.RUNTIME_LABELS
_SCHEME_PURPOSE = {
    "RavenJobsSignature": ServicePurpose.JOBS,
    "RavenMetadataSignature": ServicePurpose.CHAT_METADATA,
    "RavenAdminSignature": ServicePurpose.ADMIN,
    "RavenLibrarySignature": ServicePurpose.LIBRARY,
    "RavenLibraryAdminSignature": ServicePurpose.LIBRARY_ADMIN,
}
_SENSITIVE_BODY = json.dumps({
    "owner_user_id": h.STUDENT_A, "channel_id": j.CHANNEL_A, "question_message_id": "m-1",
    "question": j.QUESTION_A, "query": j.QUESTION_A,
}).encode()


def purpose_for(path: str) -> ServicePurpose | None:
    """The authority each path family needs, stated independently of the code."""

    if path.startswith("/v1/raven/jobs"):
        return ServicePurpose.JOBS
    if path.startswith("/v1/admin/academic-resources"):
        return ServicePurpose.LIBRARY_ADMIN
    if path.startswith(("/v1/data/", "/v1/processes/")):
        return ServicePurpose.LIBRARY
    # M13 T13: the bridge's LMS change notice, before the administrator
    # catch-all (decision ق-R).
    if path.startswith("/v1/admin/lms-sync/"):
        return ServicePurpose.LIBRARY_ADMIN
    if path.startswith("/v1/admin/"):
        return ServicePurpose.ADMIN
    if path.startswith("/v1/chats"):
        return ServicePurpose.CHAT_METADATA
    return None


def claims_for(purpose: ServicePurpose) -> tuple[str | None, str | None]:
    if purpose in {ServicePurpose.JOBS, ServicePurpose.CHAT_METADATA}:
        return h.STUDENT_A, j.CHANNEL_A
    if purpose in {ServicePurpose.LIBRARY, ServicePurpose.LIBRARY_ADMIN}:
        return h.MODERATOR if purpose is ServicePurpose.LIBRARY_ADMIN else h.STUDENT_A, None
    return None, None


def concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", lambda _: str(uuid4()), path)


def _rendered(api) -> list[tuple[str, str]]:
    schema = api.call("GET", "/openapi.json").json()
    operations = s.operations(schema)
    # 37 since M8.2 (2026-10-12) removed the six analytics/training operations.
    s.assert_scan_matched_something(operations, minimum=37)
    return operations


def _signed_operations(api) -> list[tuple[str, str, ServicePurpose]]:
    operations = [
        (method, path, purpose)
        for method, path in _rendered(api)
        if (purpose := purpose_for(path)) is not None
    ]
    # 33 signed operations in every profile (measured 2026-10-12, after M8.2
    # removed the six analytics/training operations; 39 before it, 45 before
    # the 2026-10-11 unused-code pass); the guard keeps a sweep that silently
    # matched nothing from passing.
    s.assert_scan_matched_something(operations, minimum=33)
    return operations


def _assert_unauthorized(api, response, entered_before: int, label: str, failures: list[str], *, entered_allowed=False):
    if response.status_code != 401:
        failures.append(f"{label}: expected 401, got {response.status_code} {response.text[:120]}")
        return
    try:
        payload = response.json()
    except ValueError:
        failures.append(f"{label}: 401 body is not JSON")
        return
    if set(payload) - {"error", "detail", "request_id"} or payload.get("detail") != "unauthorized":
        failures.append(f"{label}: non-canonical 401 body {payload}")
    for value in (h.STUDENT_A, h.STUDENT_B, j.QUESTION_A, j.CHANNEL_A):
        if value in response.text:
            failures.append(f"{label}: 401 body echoed request data")
    if not entered_allowed and len(h.DownstreamProbe.entered) != entered_before:
        failures.append(f"{label}: the request reached the application before it was refused")


@pytest.mark.parametrize("label", SIGNED_RUNTIMES)
def test_documented_scheme_names_the_purpose_the_gate_enforces(start_api, label):
    api = start_api(label)
    schema = api.call("GET", "/openapi.json").json()
    mismatched = []
    for method, path in s.operations(schema):
        security = schema["paths"][path][method.lower()].get("security")
        assert security is not None, f"{method} {path} renders no security block"
        expected = purpose_for(path)
        documented = {_SCHEME_PURPOSE[name] for requirement in security for name in requirement}
        if documented != ({expected} if expected else set()):
            mismatched.append((method, path, security))
    assert mismatched == []


@pytest.mark.parametrize("label", SIGNED_RUNTIMES)
def test_unsigned_requests_are_refused_before_the_body_is_parsed(start_api, label):
    api = start_api(label)
    failures: list[str] = []
    for method, path, purpose in _signed_operations(api):
        target = concrete(path)
        # Every family, /v1/chats included, is gated on its path alone: a
        # request with no header at all is refused exactly like one carrying
        # an (unsigned) routing claim.  Until 2026-10-06 the chats family let
        # the header-free request through to FastAPI, which parsed its body.
        variants = [{}]
        if purpose is ServicePurpose.CHAT_METADATA:
            variants.append({"x-chat-owner": h.STUDENT_A})
        for headers in variants:
            before = len(h.DownstreamProbe.entered)
            # Deliberately malformed JSON: a 422 here would prove the body was parsed.
            response = api.call(method, target, body=_SENSITIVE_BODY[:-1] + b",,", sign=False, headers=headers)
            _assert_unauthorized(api, response, before, f"{method} {path} {sorted(headers)}", failures)
    assert failures == [], "\n".join(failures)


def test_all_seven_signed_jobs_routes_authenticate_before_parsing(start_api):
    """The specific promise: the seven /v1/raven/jobs* routes never parse unsigned bodies."""

    api = start_api("native+library")
    jobs_paths = sorted(path for method, path in _rendered(api) if path.startswith("/v1/raven/jobs"))
    assert jobs_paths == [
        "/v1/raven/jobs", "/v1/raven/jobs/cancel-uncertain", "/v1/raven/jobs/citations",
        "/v1/raven/jobs/citations/reply", "/v1/raven/jobs/relevance/reply", "/v1/raven/jobs/status",
        "/v1/raven/jobs/terminal/reply",
    ]
    for path in jobs_paths:
        before = len(h.DownstreamProbe.entered)
        response = api.call("POST", path, body=b"{\"owner_user_id\": [unterminated", sign=False)
        assert response.status_code == 401, (path, response.status_code)
        assert response.json() == j.envelope_of(response, error="unauthorized", detail="unauthorized")
        assert len(h.DownstreamProbe.entered) == before, f"{path}: the downstream app was entered"
        # Even a well-formed but unsigned body never reaches the handler.
        response = api.call("POST", path, body=_SENSITIVE_BODY, sign=False)
        assert response.status_code == 401 and len(h.DownstreamProbe.entered) == before


@pytest.mark.parametrize("case", ["wrong_purpose", "foreign_key", "tampered", "missing_channel", "replayed"])
@pytest.mark.parametrize("label", SIGNED_RUNTIMES)
def test_forged_signatures_are_refused_on_every_signed_operation(start_api, label, case):
    api = start_api(label)
    failures: list[str] = []
    for method, path, purpose in _signed_operations(api):
        target = concrete(path)
        owner, channel = claims_for(purpose)
        body = _SENSITIVE_BODY if method in {"POST", "PATCH"} else b""
        content_type = "application/json" if body else None
        if case == "wrong_purpose":
            wrong = ServicePurpose.CHAT_METADATA if purpose is not ServicePurpose.CHAT_METADATA else ServicePurpose.JOBS
            headers = h.signed_headers(purpose=wrong, method=method, path=target, body=body, owner=owner or h.STUDENT_A,
                                       channel=channel or j.CHANNEL_A, content_type=content_type)
            sent = body
        elif case == "foreign_key":
            foreign = h.FOREIGN_KEY.__class__(h.FOREIGN_KEY.key_id, purpose, h.SITE, h.FOREIGN_KEY.secret)
            headers = h.signed_headers(purpose=None, key=foreign, method=method, path=target, body=body, owner=owner,
                                       channel=channel, content_type=content_type)
            sent = body
        elif case == "tampered":
            headers = h.signed_headers(purpose=purpose, method=method, path=target, body=body, owner=owner,
                                       channel=channel, content_type=content_type)
            sent = body.replace(h.STUDENT_A.encode(), h.STUDENT_B.encode()) if body else b"x"
            if not body:
                headers.pop("content-length", None)
        elif case == "missing_channel":
            if purpose not in {ServicePurpose.JOBS, ServicePurpose.CHAT_METADATA}:
                continue
            headers = h.signed_headers(purpose=purpose, method=method, path=target, body=body, owner=owner, channel=None,
                                       content_type=content_type)
            sent = body
        else:  # replayed
            headers = h.signed_headers(purpose=purpose, method=method, path=target, body=body, owner=owner,
                                       channel=channel, content_type=content_type)
            api.client.request(method, target, content=body, headers=headers)
            sent = body
        before = len(h.DownstreamProbe.entered)
        response = api.client.request(method, target, content=sent, headers=headers)
        _assert_unauthorized(api, response, before, f"{case} {method} {path}", failures)
    assert failures == [], "\n".join(failures)


def test_signed_claims_must_match_the_body_on_jobs_routes(start_api, monkeypatch, tmp_path):
    """A valid signature for student B cannot speak for student A's body."""

    api = start_api("native+library")
    install_admission(api, monkeypatch=monkeypatch, tmp_path=tmp_path)
    for path in ("/v1/raven/jobs", "/v1/raven/jobs/status", "/v1/raven/jobs/cancel-uncertain", "/v1/raven/jobs/citations"):
        body = {"owner_user_id": h.STUDENT_A, "channel_id": j.CHANNEL_A, "question_message_id": "m-1", "source_revision": 0}
        if path == "/v1/raven/jobs":
            body["question"] = j.QUESTION_A
        response = api.call("POST", path, purpose=ServicePurpose.JOBS, owner=h.STUDENT_B, channel=j.CHANNEL_B, json_body=body)
        assert response.status_code == 401, (path, response.status_code, response.text[:200])
        assert h.STUDENT_A not in response.text and j.QUESTION_A not in response.text
    for path in ("/v1/raven/jobs/citations/reply", "/v1/raven/jobs/relevance/reply", "/v1/raven/jobs/terminal/reply"):
        body = {"owner_user_id": h.STUDENT_A, "channel_id": j.CHANNEL_A, "reply_message_id": "r-1"}
        response = api.call("POST", path, purpose=ServicePurpose.JOBS, owner=h.STUDENT_B, channel=j.CHANNEL_A, json_body=body)
        assert response.status_code == 401, (path, response.status_code)


def test_a_student_signature_never_carries_moderator_or_admin_authority(start_api):
    api = start_api("native+library")
    # Library-admin purpose signed for a student: the API re-checks the role.
    response = api.call("GET", "/v1/admin/academic-resources/tree", purpose=ServicePurpose.LIBRARY_ADMIN, owner=h.STUDENT_A)
    assert response.status_code in {403, 503}, response.text[:200]
    # The library purpose cannot reach an administrator route at all.
    for path in ("/v1/admin/identity-retirements",):
        response = api.call("POST", path, purpose=ServicePurpose.LIBRARY, owner=h.STUDENT_A, json_body={})
        assert response.status_code == 401, (path, response.status_code)


@pytest.mark.parametrize("label", h.RUNTIME_LABELS)
def test_unauthenticated_operations_need_no_credential_and_never_500(start_api, label):
    api = start_api(label)
    for method, path in _rendered(api):
        if purpose_for(path) is not None:
            continue
        response = api.call(method, path, json_body={"chat_id": "c-1", "text": "hello"} if method == "POST" else None, sign=False)
        assert response.status_code != 401, (method, path)
        assert response.status_code != 500, (method, path, response.text[:200])
        assert response.status_code in {200, 503}, (method, path, response.status_code)


def test_an_oversized_signed_body_is_refused_before_parsing(start_api):
    api = start_api("native+library")
    body = b'{"question":"' + b"x" * 100_000 + b'"}'
    before = len(h.DownstreamProbe.entered)
    response = api.client.request("POST", "/v1/raven/jobs", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 413
    assert len(h.DownstreamProbe.entered) == before
