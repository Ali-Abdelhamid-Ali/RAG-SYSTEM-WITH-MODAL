"""Every signed Raven jobs route must authenticate before its body is parsed.

These tests drive the ASGI stack by hand instead of through
``fastapi.testclient``.  Two reasons, both deliberate:

* ``TestClient`` is an ``httpx.Client``, so the repo's blanket network guard
  below (``httpx.Client.send`` -> ``pytest.fail``) would break it.  Driving the
  app directly keeps the guard honest and still exercises the real middleware.
* Only at the ASGI level can a test observe *whether the downstream
  application was entered at all*, which is the actual property under test:
  rejection has to happen before FastAPI ever decodes the JSON body.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from pydantic import BaseModel

import scr.integrations.service_auth as service_auth_adapter
from scr.integrations.service_auth import (
    PRE_PARSE_JOBS_PATHS,
    SignedServiceAuthMiddleware,
    _route_policy,
    require_claims,
    require_service_request,
)
from scr.shared.service_auth import (
    MAX_SIGNED_BODY_BYTES,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    sign_http_request,
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Signature policy is local; it must never reach a gateway or a model."""

    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("HTTP must not run"))
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a, **k: pytest.fail("HTTP must not run"))


AUTHORITY = "rag-chat-api:8080"
SITE = "raven.localhost"

# The complete signed jobs family.  The first three were already authenticated
# before body parsing; the last four were not, which is the defect under test.
JOBS_PATHS = (
    "/v1/raven/jobs",
    "/v1/raven/jobs/status",
    "/v1/raven/jobs/cancel-uncertain",
    "/v1/raven/jobs/citations",
    "/v1/raven/jobs/citations/reply",
    "/v1/raven/jobs/relevance/reply",
    "/v1/raven/jobs/terminal/reply",
)
PREVIOUSLY_UNPROTECTED_PATHS = (
    "/v1/raven/jobs/citations",
    "/v1/raven/jobs/citations/reply",
    "/v1/raven/jobs/relevance/reply",
    "/v1/raven/jobs/terminal/reply",
)


class _Replay:
    def __init__(self) -> None:
        self.seen: list[str] = []

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        self.seen.append(key)
        return True


def _jobs_key() -> ServiceKey:
    return ServiceKey(key_id="jobs-a", purpose=ServicePurpose.JOBS, site=SITE, secret=b"j" * 32)


def _settings(key: ServiceKey) -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority=AUTHORITY,
        keys=(key,),
        replay_redis_url="redis://replay-auth:6379/0",
        allow_insecure_same_host_http=True,
    )


def _configure(app: FastAPI, key: ServiceKey) -> FastAPI:
    app.state.raven_service_auth_settings = _settings(key)
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(site=SITE, service_token="x" * 32)
    return app


def _signed_headers(key: ServiceKey, *, path: str, body: bytes, owner: str | None, channel: str | None, nonce: str) -> dict[str, str]:
    return sign_http_request(
        ServiceAuthRequest(
            method="POST",
            scheme="http",
            authority=AUTHORITY,
            path=path,
            query="",
            headers={"content-type": "application/json"},
            body=body,
        ),
        key=key,
        owner_user_id=owner,
        channel_id=channel,
        nonce=nonce,
        created=datetime.now(UTC),
    )


def _drive(app, *, path: str, body: bytes, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    """Send one request straight into an ASGI app and return (status, body)."""

    raw = [(b"host", AUTHORITY.encode("ascii")), (b"content-type", b"application/json")]
    for name, value in (headers or {}).items():
        raw.append((name.lower().encode("ascii"), value.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": raw,
        "client": ("127.0.0.1", 50000),
        "server": ("rag-chat-api", 8080),
    }
    messages: list[dict] = []
    delivered = [False]

    async def receive() -> dict:
        if delivered[0]:
            return {"type": "http.disconnect"}
        delivered[0] = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(message for message in messages if message["type"] == "http.response.start")
    payload = b"".join(
        message.get("body", b"") for message in messages if message["type"] == "http.response.body"
    )
    return start["status"], payload


class _Downstream:
    """Stand-in for FastAPI: records that it was entered and read the body."""

    def __init__(self) -> None:
        self.entered: list[str] = []
        self.bodies: list[bytes] = []
        self.purposes: list[str | None] = []

    async def __call__(self, scope, receive, send) -> None:
        self.entered.append(scope["path"])
        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        self.bodies.append(b"".join(chunks))
        self.purposes.append(scope.get("state", {}).get("raven_service_auth_purpose"))
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"{}"})


def _middleware_stack(downstream: _Downstream) -> tuple[object, FastAPI, ServiceKey]:
    """Mount the real middleware with the real ``scope['app']`` wiring."""

    key = _jobs_key()
    holder = _configure(FastAPI(), key)
    middleware = SignedServiceAuthMiddleware(downstream, maximum_bytes=MAX_SIGNED_BODY_BYTES)

    async def app(scope, receive, send):
        scope["app"] = holder
        await middleware(scope, receive, send)

    return app, holder, key


@pytest.mark.parametrize("path", JOBS_PATHS)
def test_every_signed_jobs_route_is_rejected_before_its_body_is_read(path: str) -> None:
    """An unsigned call to any jobs route never reaches the body decoder.

    The body here is not JSON at all.  If the route were missing from the
    pre-parse set the middleware would hand the request straight through, the
    downstream application would be entered and would read those bytes, and
    both assertions below would fail.
    """

    downstream = _Downstream()
    app, _holder, _key = _middleware_stack(downstream)

    status, _payload = _drive(app, path=path, body=b"not-json-at-all{{{")

    assert status == 401
    assert downstream.entered == []
    assert downstream.bodies == []


@pytest.mark.parametrize("path", JOBS_PATHS)
def test_every_signed_jobs_route_uses_the_unchanged_shared_jobs_policy(path: str) -> None:
    """Adding a path to the set extends it; it does not invent a new policy."""

    assert path in PRE_PARSE_JOBS_PATHS
    policy = _route_policy({"path": path, "headers": []})
    assert policy is not None
    assert policy.purpose is ServicePurpose.JOBS
    # Both routing claims required, no owner-without-channel exemption, and the
    # ordinary JSON body cap -- identical to the three pre-existing jobs routes.
    assert policy.require_owner_channel is True
    assert policy.require_owner is False
    assert policy.allow_owner_without_channel is False
    assert policy.maximum_bytes == MAX_SIGNED_BODY_BYTES


def test_pre_parse_set_is_exactly_the_signed_jobs_family() -> None:
    assert set(PRE_PARSE_JOBS_PATHS) == set(JOBS_PATHS)


@pytest.mark.parametrize("path", PREVIOUSLY_UNPROTECTED_PATHS)
def test_newly_protected_routes_still_accept_a_correctly_signed_call(path: str) -> None:
    """The fix is a set extension: a signed call is replayed through unchanged."""

    downstream = _Downstream()
    app, _holder, key = _middleware_stack(downstream)
    body = json.dumps({"owner_user_id": "student-a", "channel_id": "channel-a"}).encode()
    headers = _signed_headers(
        key, path=path, body=body, owner="student-a", channel="channel-a", nonce="n" * 24
    )

    status, _payload = _drive(app, path=path, body=body, headers=headers)

    assert status == 200
    assert downstream.entered == [path]
    # The verified bytes reach FastAPI byte-for-byte, with the purpose cached.
    assert downstream.bodies == [body]
    assert downstream.purposes == [ServicePurpose.JOBS.value]


@pytest.mark.parametrize("path", PREVIOUSLY_UNPROTECTED_PATHS)
def test_newly_protected_routes_reject_a_signature_missing_a_routing_claim(path: str) -> None:
    """The jobs policy still demands both claims, so neither may be dropped."""

    downstream = _Downstream()
    app, _holder, key = _middleware_stack(downstream)
    body = json.dumps({"owner_user_id": "student-a", "channel_id": "channel-a"}).encode()
    headers = _signed_headers(key, path=path, body=body, owner="student-a", channel=None, nonce="o" * 24)

    status, _payload = _drive(app, path=path, body=body, headers=headers)

    assert status == 401
    assert downstream.entered == []


class _JobsPayload(BaseModel):
    owner_user_id: str
    channel_id: str


def _handler_app(key: ServiceKey, parsed: list[str]) -> FastAPI:
    """Mirror the real arrangement: Pydantic body plus a signed dependency.

    FastAPI decodes the request body *before* it solves dependencies, so this
    app records a parse the moment a body reaches it, whichever way the request
    is finally resolved.
    """

    app = _configure(FastAPI(), key)
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)

    def _register(path: str) -> None:
        @app.post(path)
        async def handler(payload: _JobsPayload, request: Request) -> dict[str, str]:
            parsed.append(path)
            principal = await require_service_request(
                request,
                purpose=ServicePurpose.JOBS,
                expected_site=SITE,
                legacy_token=None,
                require_owner_channel=True,
            )
            require_claims(principal, owner_user_id=payload.owner_user_id, channel_id=payload.channel_id)
            return {"path": path}

    for path in PREVIOUSLY_UNPROTECTED_PATHS:
        _register(path)
    return app


@pytest.mark.parametrize("path", PREVIOUSLY_UNPROTECTED_PATHS)
def test_pre_parse_move_changes_no_accept_or_reject_outcome(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A/B the identical app with and without the pre-parse policy.

    ``without`` reproduces the pre-fix arrangement exactly: ``_route_policy``
    returns ``None`` for these paths, the middleware passes the request
    through, and the route's own dependency is the only authenticator.  The
    accept/reject outcome must be the same in both arrangements -- the fix
    moves *when* authentication happens, never *whether* a call is allowed.
    """

    key = _jobs_key()
    body = json.dumps({"owner_user_id": "student-a", "channel_id": "channel-a"}).encode()
    good = _signed_headers(key, path=path, body=body, owner="student-a", channel="channel-a", nonce="a" * 24)
    other_owner = _signed_headers(key, path=path, body=body, owner="student-b", channel="channel-a", nonce="b" * 24)

    def outcomes() -> dict[str, int]:
        results: dict[str, int] = {}
        for label, headers in (
            ("signed_matching_claims", good),
            ("signed_mismatched_owner", other_owner),
            ("unsigned", {}),
        ):
            parsed: list[str] = []
            app = _handler_app(key, parsed)
            status, _payload = _drive(app, path=path, body=body, headers=headers)
            results[label] = status
        return results

    with_pre_parse = outcomes()

    real_policy = service_auth_adapter._route_policy
    monkeypatch.setattr(
        service_auth_adapter,
        "_route_policy",
        lambda scope: None if scope.get("path") in PREVIOUSLY_UNPROTECTED_PATHS else real_policy(scope),
    )
    without_pre_parse = outcomes()

    assert with_pre_parse == {
        "signed_matching_claims": 200,
        "signed_mismatched_owner": 401,
        "unsigned": 401,
    }
    assert without_pre_parse == with_pre_parse


@pytest.mark.parametrize("path", PREVIOUSLY_UNPROTECTED_PATHS)
def test_only_the_parse_order_differs_for_an_unauthenticated_caller(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The one behaviour that does change is strictly a hardening.

    Without the pre-parse policy an unsigned caller's body is decoded first, so
    a malformed body is answered by the validation layer and the handler's own
    parse is reached.  With it, the same caller is refused at 401 and nothing
    downstream ever sees the bytes.
    """

    key = _jobs_key()
    malformed = b'{"owner_user_id": '

    parsed_with: list[str] = []
    status_with, _ = _drive(_handler_app(key, parsed_with), path=path, body=malformed)

    real_policy = service_auth_adapter._route_policy
    monkeypatch.setattr(
        service_auth_adapter,
        "_route_policy",
        lambda scope: None if scope.get("path") in PREVIOUSLY_UNPROTECTED_PATHS else real_policy(scope),
    )
    parsed_without: list[str] = []
    status_without, _ = _drive(_handler_app(key, parsed_without), path=path, body=malformed)

    assert status_with == 401
    assert parsed_with == []
    # Pre-fix: the untrusted body was decoded and answered by validation, which
    # is exactly the information leak the pre-parse set closes.
    assert status_without == 422
    assert parsed_without == []


# --- every gate refusal is the canonical error envelope --------------------
#
# The gate answers before the body is parsed, so its refusal is built from
# constants and the correlation id ``RequestObservabilityMiddleware`` already
# placed in ``scope['state']`` -- the same three keys a domain, validation or
# route ``HTTPException`` error carries.


def _drive_with_state(app, *, path: str, body: bytes, headers: list[tuple[bytes, bytes]] | None = None,
                      request_id: str = "req-gate-0001") -> tuple[int, dict[str, str], bytes]:
    raw = [(b"host", AUTHORITY.encode("ascii")), (b"content-type", b"application/json"), *(headers or [])]
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode("ascii"),
        "query_string": b"student=api.flow.student.a@example.invalid", "root_path": "", "headers": raw,
        "client": ("127.0.0.1", 50000), "server": ("rag-chat-api", 8080), "state": {"request_id": request_id},
    }
    messages: list[dict] = []
    delivered = [False]

    async def receive() -> dict:
        if delivered[0]:
            return {"type": "http.disconnect"}
        delivered[0] = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(message for message in messages if message["type"] == "http.response.start")
    response_headers = {key.decode("latin-1"): value.decode("latin-1") for key, value in start["headers"]}
    payload = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
    return start["status"], response_headers, payload


def test_an_unsigned_refusal_is_the_canonical_envelope_and_echoes_nothing() -> None:
    downstream = _Downstream()
    app, _holder, _key = _middleware_stack(downstream)
    status, headers, payload = _drive_with_state(app, path="/v1/raven/jobs", body=b'{"owner_user_id": "student-a"}')
    assert status == 401 and headers["content-type"] == "application/json"
    assert json.loads(payload) == {"error": "unauthorized", "detail": "unauthorized", "request_id": "req-gate-0001"}
    assert b"student" not in payload and b"/v1/raven" not in payload
    assert downstream.entered == []


def test_an_oversized_body_is_413_in_the_envelope_before_the_app_is_entered() -> None:
    downstream = _Downstream()
    app, _holder, _key = _middleware_stack(downstream)
    declared = str(MAX_SIGNED_BODY_BYTES + 1).encode("ascii")
    status, _headers, payload = _drive_with_state(
        app, path="/v1/raven/jobs", body=b"{}", headers=[(b"content-length", declared)]
    )
    assert status == 413
    assert json.loads(payload) == {"error": "payload_too_large", "detail": "request_too_large", "request_id": "req-gate-0001"}
    assert downstream.entered == []


def test_a_body_read_timeout_is_408_in_the_envelope_before_the_app_is_entered(monkeypatch: pytest.MonkeyPatch) -> None:
    async def times_out(_scope, _receive, _maximum_bytes):
        raise TimeoutError

    monkeypatch.setattr(service_auth_adapter, "_read_limited_body", times_out)
    downstream = _Downstream()
    app, _holder, _key = _middleware_stack(downstream)
    # The body is read only for a caller that presents a credential (a caller
    # that presents none is refused 401 before ``receive`` is awaited), so the
    # read deadline is reachable only past the presence check.
    presented = [(b"signature", b"sig1=:AAAA:"), (b"signature-input", b'sig1=("@method");created=1')]
    status, _headers, payload = _drive_with_state(app, path="/v1/raven/jobs", body=b"{}", headers=presented)
    assert status == 408
    assert json.loads(payload) == {"error": "request_timeout", "detail": "request_timeout", "request_id": "req-gate-0001"}
    assert downstream.entered == []


def test_an_unconfigured_gate_is_503_in_the_envelope() -> None:
    downstream = _Downstream()
    middleware = SignedServiceAuthMiddleware(downstream, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    holder = _configure(FastAPI(), _jobs_key())
    holder.state.raven_chat_settings = None  # the chat site is not configured

    async def app(scope, receive, send):
        scope["app"] = holder
        await middleware(scope, receive, send)

    status, _headers, payload = _drive_with_state(app, path="/v1/raven/jobs", body=b"{}")
    assert status == 503
    assert json.loads(payload) == {
        "error": "service_unavailable", "detail": "service_auth_not_configured", "request_id": "req-gate-0001",
    }
    assert downstream.entered == []


def test_the_envelope_vocabulary_is_fixed_and_keyed_on_status_alone() -> None:
    assert service_auth_adapter.error_code_for_status(401) == "unauthorized"
    assert service_auth_adapter.error_code_for_status(418) == "http_error"
    assert service_auth_adapter.error_envelope(error="forbidden", detail="forbidden", request_id=None) == {
        "error": "forbidden", "detail": "forbidden", "request_id": None,
    }


# --- the canonical /v1/chats family is gated whatever the caller presents ---
#
# The gate used to intercept ``/v1/chats*`` only when the request carried a
# signature header, ``Authorization`` or an owner/channel routing header.  A
# request with none of those passed straight through, so FastAPI read and
# decoded its body (a malformed body was answered 422 by the validation layer)
# before the handler's resolver refused it with 404.  The carve-out existed for
# the loopback local-cookie caller, which was retired with the legacy
# persistence mode (CLAUDE.md section 5.7), so nothing legitimate can arrive
# without a credential any more.
#
# The oracle is the ASGI ``receive`` callable itself: it records every call,
# so "no body byte was read" is observed directly instead of being inferred
# from a status code.

UUID_A = "00000000-0000-4000-8000-00000000000a"

# Every operation the canonical chat routers publish; ``test/scr/test_main.py``
# pins this list against the rendered schema of the shipped app.
CHAT_OPERATIONS = (
    ("GET", f"/v1/chats/{UUID_A}"),
    ("PATCH", f"/v1/chats/{UUID_A}"),
    ("GET", f"/v1/chats/{UUID_A}/messages"),
    ("POST", f"/v1/chats/{UUID_A}/events"),
    ("PATCH", f"/v1/chats/{UUID_A}/messages/m-1/feedback"),
    ("GET", f"/v1/chats/{UUID_A}/memory/facts"),
    ("POST", f"/v1/chats/{UUID_A}/memory/facts"),
    ("PATCH", f"/v1/chats/{UUID_A}/memory/facts/{UUID_A}"),
    ("DELETE", f"/v1/chats/{UUID_A}/memory/facts/{UUID_A}"),
    # The bare collection path has no route any more; it is still the family.
    ("POST", "/v1/chats"),
)

# Credential-free header sets.  ``nothing`` is the case the old rule passed
# through; the others are what a browser or a stray client might carry, none
# of which is a credential.
CREDENTIAL_FREE_HEADERS = {
    "nothing": [],
    "cookie": [(b"cookie", b"raven_local_chat_session=valid")],
    "origin": [(b"origin", b"http://localhost:8080")],
}


def _metadata_key() -> ServiceKey:
    return ServiceKey(key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA, site=SITE, secret=b"m" * 32)


def _drive_recording_receive(app, *, method: str, path: str, body: bytes,
                             headers: list[tuple[bytes, bytes]] | None = None) -> tuple[int, dict, int]:
    """Drive one request and return (status, JSON body, number of receive() calls)."""

    raw = [(b"host", AUTHORITY.encode("ascii")), (b"content-type", b"application/json"), *(headers or [])]
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode("ascii"),
        "query_string": b"", "root_path": "", "headers": raw,
        "client": ("127.0.0.1", 50000), "server": ("rag-chat-api", 8080), "state": {"request_id": "req-chat-0001"},
    }
    messages: list[dict] = []
    calls = [0]

    async def receive() -> dict:
        calls[0] += 1
        if calls[0] > 1:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(message for message in messages if message["type"] == "http.response.start")
    payload = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
    return start["status"], (json.loads(payload) if payload else {}), calls[0]


def _chat_middleware_stack(downstream: _Downstream) -> tuple[object, ServiceKey]:
    key = _metadata_key()
    holder = FastAPI()
    holder.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority=AUTHORITY, keys=(_jobs_key(), key),
        replay_redis_url="redis://replay-auth:6379/0", allow_insecure_same_host_http=True,
    )
    holder.state.raven_service_auth_replay_store = _Replay()
    holder.state.raven_chat_settings = SimpleNamespace(site=SITE, service_token="x" * 32)
    middleware = SignedServiceAuthMiddleware(downstream, maximum_bytes=MAX_SIGNED_BODY_BYTES)

    async def app(scope, receive, send):
        scope["app"] = holder
        await middleware(scope, receive, send)

    return app, key


def _old_conditional_chats_rule(scope):
    """The pre-fix ``_route_policy``: /v1/chats* only with a routing signal."""

    path = scope.get("path", "")
    if path == "/v1/chats" or path.startswith("/v1/chats/"):
        signal = any(
            service_auth_adapter._header_from_scope(scope, name) is not None
            for name in ("authorization", "signature", "signature-input", "x-chat-owner", "x-raven-channel")
        )
        if not signal:
            return None
    return _REAL_ROUTE_POLICY(scope)


_REAL_ROUTE_POLICY = _route_policy


@pytest.mark.parametrize("label", sorted(CREDENTIAL_FREE_HEADERS))
@pytest.mark.parametrize(("method", "path"), CHAT_OPERATIONS)
def test_every_chats_operation_is_refused_before_a_body_byte_is_read(method: str, path: str, label: str) -> None:
    downstream = _Downstream()
    app, _key = _chat_middleware_stack(downstream)

    status, payload, receive_calls = _drive_recording_receive(
        app, method=method, path=path, body=b'{"title": [unterminated', headers=CREDENTIAL_FREE_HEADERS[label]
    )

    assert status == 401
    # The same canonical envelope every other signed family refuses with.
    assert payload == {"error": "unauthorized", "detail": "unauthorized", "request_id": "req-chat-0001"}
    assert receive_calls == 0, "the request body was read before the caller was authenticated"
    assert downstream.entered == []


@pytest.mark.parametrize(("method", "path"), CHAT_OPERATIONS)
def test_every_chats_path_takes_the_metadata_policy_with_no_header_at_all(method: str, path: str) -> None:
    policy = _route_policy({"path": path, "headers": []})
    assert policy is not None, path
    assert policy.purpose is ServicePurpose.CHAT_METADATA
    assert policy.require_owner_channel is True
    assert policy.require_owner is False and policy.allow_owner_without_channel is False
    assert policy.maximum_bytes == MAX_SIGNED_BODY_BYTES
    # Unchanged for a caller that does present a signal: one policy, not two.
    signalled = _route_policy({"path": path, "headers": [(b"x-chat-owner", b"student-a")]})
    assert signalled == policy


@pytest.mark.parametrize("path", ["/v1/chat", "/v1/chatsx", "/v1/chats-export", "/v1/health/chat/live"])
def test_the_chats_family_is_matched_exactly_not_by_a_bare_prefix(path: str) -> None:
    assert _route_policy({"path": path, "headers": []}) is None


def test_a_signed_bridge_chats_call_still_passes_with_its_bytes_intact() -> None:
    """The bridge always signs with both routing claims; that call is unchanged."""

    downstream = _Downstream()
    app, key = _chat_middleware_stack(downstream)
    path = f"/v1/chats/{UUID_A}"
    body = json.dumps({"title": "مراجعة علم التشريح"}, ensure_ascii=False).encode()
    signed = sign_http_request(
        ServiceAuthRequest(method="PATCH", scheme="http", authority=AUTHORITY, path=path, query="",
                           headers={"content-type": "application/json"}, body=body),
        key=key, owner_user_id="student-a", channel_id="channel-a", nonce="c" * 24, created=datetime.now(UTC),
    )
    headers = [(name.lower().encode("ascii"), value.encode("latin-1")) for name, value in signed.items()]

    status, _payload, receive_calls = _drive_recording_receive(app, method="PATCH", path=path, body=body, headers=headers)

    assert status == 200
    assert receive_calls == 1  # read once by the gate, to check the digest
    assert downstream.entered == [path]
    assert downstream.bodies == [body]
    assert downstream.purposes == [ServicePurpose.CHAT_METADATA.value]


def test_a_signed_chats_call_missing_the_channel_claim_is_still_refused() -> None:
    downstream = _Downstream()
    app, key = _chat_middleware_stack(downstream)
    path = f"/v1/chats/{UUID_A}/messages"
    signed = sign_http_request(
        ServiceAuthRequest(method="GET", scheme="http", authority=AUTHORITY, path=path, query="",
                           headers={}, body=b""),
        key=key, owner_user_id="student-a", channel_id=None, nonce="d" * 24, created=datetime.now(UTC),
    )
    headers = [(name.lower().encode("ascii"), value.encode("latin-1")) for name, value in signed.items()]
    status, payload, _calls = _drive_recording_receive(app, method="GET", path=path, body=b"", headers=headers)
    assert (status, payload["detail"]) == (401, "unauthorized")
    assert downstream.entered == []


class _TitlePatch(BaseModel):
    title: str


def _chat_handler_app(parsed: list[str]) -> FastAPI:
    """The real arrangement: a Pydantic body, then the resolver's own refusal."""

    from fastapi import HTTPException

    app = FastAPI()
    app.state.raven_service_auth_settings = _settings(_metadata_key())
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(site=SITE, service_token="x" * 32)
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)

    @app.patch("/v1/chats/{chat_id}")
    async def rename(chat_id: str, payload: _TitlePatch, request: Request) -> dict[str, str]:
        parsed.append(payload.title)
        if getattr(request.state, "raven_service_auth_principal", None) is None:
            raise HTTPException(status_code=404, detail="not_found")  # the resolver's no-credential answer
        return {"title": payload.title}

    return app


def test_the_gap_as_it_was_and_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """A/B the identical app under the old and the new chats rule.

    This is also the mutation check: restoring the old conditional rule makes
    every assertion of the "now" half fail, because the body is read and
    decoded before anything refuses the caller.
    """

    path = f"/v1/chats/{UUID_A}"
    malformed = b'{"title": [unterminated'
    wellformed = json.dumps({"title": "student-a private title"}).encode()

    parsed_now: list[str] = []
    now_malformed = _drive_recording_receive(_chat_handler_app(parsed_now), method="PATCH", path=path, body=malformed)
    now_wellformed = _drive_recording_receive(_chat_handler_app(parsed_now), method="PATCH", path=path, body=wellformed)

    monkeypatch.setattr(service_auth_adapter, "_route_policy", _old_conditional_chats_rule)
    parsed_then: list[str] = []
    then_malformed = _drive_recording_receive(_chat_handler_app(parsed_then), method="PATCH", path=path, body=malformed)
    then_wellformed = _drive_recording_receive(_chat_handler_app(parsed_then), method="PATCH", path=path, body=wellformed)

    # Then: the unauthenticated body was read and decoded.  A malformed body
    # was answered by the validation layer; a well-formed one reached the
    # handler, which refused only after Pydantic had parsed it.
    assert (then_malformed[0], then_malformed[2]) == (422, 1)
    assert (then_wellformed[0], then_wellformed[2]) == (404, 1)
    assert parsed_then == ["student-a private title"]
    # Now: refused at the gate in the canonical envelope, no byte read.
    for status, payload, receive_calls in (now_malformed, now_wellformed):
        assert (status, payload["detail"], receive_calls) == (401, "unauthorized", 0)
    assert parsed_now == []


# --- no credential at all means no body read, on every intercepted family ---

INTERCEPTED_SAMPLES = (
    *(("POST", path) for path in JOBS_PATHS),
    ("POST", "/v1/nlp/search"),
    ("POST", "/v1/data/web"),
    ("GET", f"/v1/processes/{UUID_A}"),
    ("POST", "/v1/admin/academic-resources"),
    ("POST", "/v1/admin/analytics/report"),
    ("POST", "/v1/admin/identity-retirements"),
    ("PATCH", f"/v1/chats/{UUID_A}"),
)


@pytest.mark.parametrize(("method", "path"), INTERCEPTED_SAMPLES)
def test_a_credential_free_request_is_refused_without_reading_its_body(method: str, path: str) -> None:
    """A request that cannot possibly authenticate never gets its body read.

    Before, the gate read up to the purpose's body cap (and waited up to the
    read deadline) for a caller that presented no signature at all, and only
    then refused it.
    """

    downstream = _Downstream()
    app, _key = _chat_middleware_stack(downstream)
    status, payload, receive_calls = _drive_recording_receive(app, method=method, path=path, body=b"{}")
    assert (status, payload["detail"], receive_calls) == (401, "unauthorized", 0)
    assert downstream.entered == []


def test_the_credential_presence_check_is_load_bearing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation check: without the presence check the body is read first."""

    monkeypatch.setattr(service_auth_adapter, "_require_credential_headers", lambda scope, settings: None)
    downstream = _Downstream()
    app, _key = _chat_middleware_stack(downstream)
    status, _payload, receive_calls = _drive_recording_receive(
        app, method="PATCH", path=f"/v1/chats/{UUID_A}", body=b"{}"
    )
    assert status == 401  # still refused by the verifier ...
    assert receive_calls == 1  # ... but only after the body was read


def test_a_development_mode_gate_demands_the_bearer_before_reading() -> None:
    downstream = _Downstream()
    holder = FastAPI()
    holder.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="development", environment="development", authority=AUTHORITY, keys=(), replay_redis_url=None,
    )
    holder.state.raven_chat_settings = SimpleNamespace(site=SITE, service_token="x" * 32)
    middleware = SignedServiceAuthMiddleware(downstream, maximum_bytes=MAX_SIGNED_BODY_BYTES)

    async def app(scope, receive, send):
        scope["app"] = holder
        await middleware(scope, receive, send)

    path = f"/v1/chats/{UUID_A}"
    refused = _drive_recording_receive(app, method="PATCH", path=path, body=b"{}")
    assert (refused[0], refused[2]) == (401, 0)
    accepted = _drive_recording_receive(
        app, method="PATCH", path=path, body=b"{}",
        headers=[(b"authorization", b"Bearer " + b"x" * 32), (b"x-chat-owner", b"student-a"),
                 (b"x-raven-channel", b"channel-a")],
    )
    assert (accepted[0], accepted[2]) == (200, 1)
    assert downstream.entered == [path]
