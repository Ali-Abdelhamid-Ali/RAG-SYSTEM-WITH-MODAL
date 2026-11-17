"""The standalone Raven chat app: its composition, schema and enforcement.

Moved verbatim from ``test_raven_chat_service.py`` on 2026-10-06, when
``create_raven_chat_app`` moved to the composition root
(``scr/integrations/raven_chat_app.py``).  This is that module's one-to-one
mirror.  No test here dispatches a paid call -- every app is built with an
injected ``llm`` and ``leases`` and no lifespan is entered.
"""

from __future__ import annotations

import asyncio
import json
import re as _re
from datetime import UTC, datetime

import pytest

import scr.integrations.raven_chat_app as raven_chat_app
from scr.integrations.raven_chat_service import RavenChatServiceSettings
from scr.integrations.service_auth import SignedServiceAuthMiddleware, _route_policy
from scr.shared.service_auth import (
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    sign_http_request,
)


@pytest.fixture(autouse=True)
def _pin_the_legacy_bridge_integration(monkeypatch: pytest.MonkeyPatch) -> None:
    """WS4: ``rest`` is the default; this standalone app is the bridge's own surface."""

    monkeypatch.setenv("RAVEN_INTEGRATION_MODE", "legacy_bridge")


class _Replay:
    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        return True


def _chat_settings() -> RavenChatServiceSettings:
    return RavenChatServiceSettings(
        site="raven.localhost",
        service_token="t" * 32,
        database_url="mysql+pymysql://unused",
        redis_url="redis://unused:6379/0",
        model_gateway_url="http://gateway.internal:8000",
        model_gateway_api_key="legacy-only-key",
        cursor_secret="c" * 32,
    )


# --------------------------------------------------------------------------
# The standalone app composes the identity-retirement endpoint too
# --------------------------------------------------------------------------
#
# ``create_raven_chat_app`` is the isolated process; it has its own route
# composition and does not share ``scr.main``'s.  The endpoint that acts on a
# retired identity was mounted by neither until now, so it existed, was
# tested, and was reachable from nothing.


# The runtime the standalone app is built in is pinned, never inherited from
# the developer's or CI's environment: with ``RAVEN_NATIVE_PERSISTENCE_ENABLED``
# set the composition also builds the bridge delivery settings, which refuse
# to exist without a callback token.  These are synthetic values (as in
# ``test/api_flow/_harness.py``); no real token is read or needed.
_STANDALONE_NATIVE_ENVIRONMENT = {
    "RAVEN_NATIVE_PERSISTENCE_ENABLED": "true",
    "RAVEN_BRIDGE_CALLBACK_URL": "http://raven-bridge/api/method/raven_chat_bridge.events.deliver_job_result",
    "RAVEN_BRIDGE_CALLBACK_TOKEN": "b" * 40,
    "RAVEN_BRIDGE_CALLBACK_HOST": "raven.localhost",
}


def _standalone_app():
    """Build the isolated app with every outbound dependency injected.

    Passing ``llm`` keeps ``MedMoHttpChatClient`` -- and therefore any paid
    model path -- out of the picture entirely, and passing ``leases`` keeps
    ``RedisLeaseManager`` from being constructed.  No lifespan is entered, so
    nothing is started and no dependency is contacted.  The app is composed in
    the deployed native runtime with synthetic bridge settings, whatever the
    ambient environment says.
    """

    with pytest.MonkeyPatch.context() as patch:
        for name, value in _STANDALONE_NATIVE_ENVIRONMENT.items():
            patch.setenv(name, value)
        return raven_chat_app.create_raven_chat_app(
            _chat_settings(),
            session_factory=lambda: None,
            llm=object(),
            leases=object(),
        )


def _effective_routes(routes) -> set[tuple[str | None, str]]:
    """Flatten FastAPI's deferred ``include_router`` placeholders."""

    found: set[tuple[str | None, str]] = set()
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            found |= _effective_routes(included.routes)
            continue
        for method in getattr(route, "methods", None) or ():
            found.add((getattr(route, "path", None), method))
    return found


def _standalone_asgi_post(app, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    """One request through the composed stack, driven at the ASGI level.

    Not a ``TestClient``: that is an ``httpx.Client``, and the question is
    whether this app routes and authenticates the request at all.
    """

    sent: list[dict] = []
    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.request", "body": b"", "more_body": False}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"rag-chat-api:8080")]
        + [(name.encode("ascii"), value.encode("ascii")) for name, value in headers.items()],
        "server": ("rag-chat-api", 8080),
        "client": ("10.0.0.2", 51234),
    }
    asyncio.run(app(scope, receive, send))
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    payload = b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )
    return status, payload


def _standalone_admin_posture(app, *, session_factory):
    """The signed ADMIN state a completed startup leaves on this app."""

    key = ServiceKey(
        key_id="admin-a",
        purpose=ServicePurpose.ADMIN,
        site="raven.localhost",
        secret=b"a" * 32,
    )
    app.state.raven_chat_session_factory = session_factory
    app.state.raven_analytics_admin_settings = None
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-chat-api:8080",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    return key


def test_the_standalone_app_mounts_the_identity_retirement_route() -> None:
    from scr.stores.access.identity_retirement import IDENTITY_RETIREMENT_PATH

    assert (IDENTITY_RETIREMENT_PATH, "POST") in _effective_routes(_standalone_app().routes)


def test_the_standalone_identity_retirement_route_refuses_an_unsigned_caller() -> None:
    from scr.stores.access.identity_retirement import IDENTITY_RETIREMENT_PATH

    app = _standalone_app()

    def _forbidden_session_factory():  # pragma: no cover - must never run
        raise AssertionError("an unsigned caller reached the database")

    _standalone_admin_posture(app, session_factory=_forbidden_session_factory)
    body = (
        b'{"user_id": "retired-subject@example.invalid",'
        b' "confirmation_reference": "ticket-2026-0049", "state": "retired"}'
    )

    status, payload = _standalone_asgi_post(
        app, IDENTITY_RETIREMENT_PATH, body, {"content-type": "application/json"}
    )

    # Refused on the signature.  404 would mean unmounted; 503 would mean auth
    # was never configured.
    assert status == 401
    assert b"retired-subject" not in payload


def test_a_signed_legacy_retirement_request_is_refused_in_the_standalone_app(monkeypatch) -> None:
    from contextlib import nullcontext

    from scr.stores.access.identity_retirement import IDENTITY_RETIREMENT_PATH

    monkeypatch.setattr(
        "scr.stores.access.identity_retirement.purge_retired_identity",
        lambda _session, _user_id: pytest.fail("legacy route must never purge"),
    )
    app = _standalone_app()
    key = _standalone_admin_posture(
        app,
        session_factory=lambda: nullcontext(type("_S", (), {"commit": lambda self: None})()),
    )
    body = (
        b'{"user_id": "retired-subject@example.invalid",'
        b' "confirmation_reference": "ticket-2026-0049", "state": "retired"}'
    )
    signature = sign_http_request(
        ServiceAuthRequest(
            method="POST",
            scheme="http",
            authority="rag-chat-api:8080",
            path=IDENTITY_RETIREMENT_PATH,
            query="",
            headers={},
            body=body,
        ),
        key=key,
        owner_user_id=None,
        channel_id=None,
        nonce="n" * 24,
        created=datetime.now(UTC),
    )

    status, payload = _standalone_asgi_post(
        app,
        IDENTITY_RETIREMENT_PATH,
        body,
        {"content-type": "application/json", **signature},
    )

    assert status == 410
    assert b"retirement_endpoint_disabled" in payload
    assert b"retired-subject" not in payload


# --------------------------------------------------------------------------
# The standalone app's OpenAPI told the truth about only a third of itself
# --------------------------------------------------------------------------
#
# The fourth and last instance of the documentation-truthfulness defect
# ``scr.main``'s ``_render_openapi_for_runtime`` fixes for the shared app.
# ``create_raven_chat_app`` does not use that renderer; it has its own, and
# that renderer's assignment loop was ``if not path.startswith("/v1/chats/"):
# continue``.  So 10 of its 15 operations rendered with no ``security`` block
# at all, 8 of which the signed middleware authenticates: all seven
# ``/v1/raven/jobs*`` routes, every one of them *pre-parse*, plus
# ``POST /v1/admin/identity-retirements``.  A reader took "no credential
# needed" off this schema and the middleware then answered 401.
#
# This is a presentation defect, not an enforcement one.  Enforcement lives in
# ``SignedServiceAuthMiddleware`` and does not move; the decision-map proof at
# the bottom of this section holds that surface byte-identical.

_STANDALONE_SIGNATURE = {"RavenServiceSignature": []}

_HTTP_OPERATION_METHODS = frozenset(
    {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
)


def _standalone_schema() -> dict:
    """Render the isolated app's own OpenAPI presentation."""

    return _standalone_app().openapi()


def _standalone_operations(schema: dict) -> list[tuple[str, str]]:
    """Every published operation, taken from the rendered schema.

    From the *schema*, never from ``app.routes``.  FastAPI 0.142 defers
    ``include_router``, so a shallow walk of this application's ``app.routes``
    sees 0 operations while the rendered schema sees 15 -- measured.  A
    route-presence assertion written against ``app.routes`` here passes by
    matching nothing at all.
    """

    return sorted(
        (path, method)
        for path, methods in schema["paths"].items()
        for method, operation in methods.items()
        if method.lower() in _HTTP_OPERATION_METHODS and isinstance(operation, dict)
    )


def _assert_the_standalone_scan_matched_something(operations, *, minimum: int) -> None:
    """Fail an empty or shallow scan instead of passing it.

    The second defence behind reading the rendered schema: it asserts the scan
    actually matched operations, so if a future refactor reintroduces a shallow
    ``app.routes`` walk the proofs below fail loudly rather than becoming
    silently vacuous.  Operations are counted, not paths: this app publishes 14
    paths and 15 operations, and counting paths understates the surface.
    """

    assert len(operations) >= minimum, (
        f"scan matched {len(operations)} operations, expected at least {minimum}; "
        "an empty or shallow scan makes every assertion below vacuous"
    )


def _standalone_concrete_path(path: str) -> str:
    """Substitute every template parameter so the middleware can classify it."""

    return _re.sub(r"\{[^}]+\}", "placeholder", path)


def _standalone_policy_without_credentials(path: str):
    """What the middleware demands of a caller presenting nothing at all."""

    return _route_policy({"path": _standalone_concrete_path(path), "headers": []})


def _standalone_policy_with_a_signature(path: str):
    """What the middleware demands of a caller presenting a signature."""

    return _route_policy(
        {
            "path": _standalone_concrete_path(path),
            "headers": [(b"authorization", b"Signature x")],
        }
    )


# The 10 operations that rendered with no ``security`` block at all.  Named so
# the fix cannot silently revert to omitting these requirements; which of them
# must name the scheme is still decided by the oracle below, not by this list.
_PREVIOUSLY_UNDECLARED_STANDALONE_OPERATIONS = {
    ("/v1/admin/identity-retirements", "post"),
    ("/v1/health/chat/live", "get"),
    ("/v1/health/chat/ready", "get"),
    ("/v1/raven/jobs", "post"),
    ("/v1/raven/jobs/cancel-uncertain", "post"),
    ("/v1/raven/jobs/citations", "post"),
    ("/v1/raven/jobs/citations/reply", "post"),
    ("/v1/raven/jobs/relevance/reply", "post"),
    ("/v1/raven/jobs/status", "post"),
    ("/v1/raven/jobs/terminal/reply", "post"),
}

# The seven signed jobs routes, the sharpest case: the middleware authenticates
# every one of them before FastAPI is allowed to decode the body, and this
# schema declared nothing for any of them.
_STANDALONE_JOBS_OPERATIONS = {
    (path, method)
    for path, method in _PREVIOUSLY_UNDECLARED_STANDALONE_OPERATIONS
    if path.startswith("/v1/raven/jobs")
}


def test_the_standalone_openapi_leaves_no_operation_without_a_security_block() -> None:
    """Every operation states its requirement, and states it truthfully.

    The oracle is the enforcement surface itself, ``_route_policy``, rather
    than a hand-written expected list, so the schema and the middleware cannot
    drift and a legitimately added route is absorbed by construction.

    This app defines exactly one signed scheme, so the rule it can state is
    coarse, and the oracle is read twice to say it precisely:

    * The middleware classifies the path with no credentials at all -- this
      process mounts no local session runtime, so the signature is the only way
      in and the operation must require it and offer no alternative.
    * The middleware classifies it only once a signature is offered -- the
      operation must name a real authority rather than claiming none is
      needed.  No operation is in this branch any more: the canonical
      ``/v1/chats`` family was, until the gate began intercepting it
      unconditionally on 2026-10-06.  The branch stays so a reintroduced
      header-conditional family is still held to the rule.
    * The middleware never classifies it (the two chat health probes) -- the
      operation must say so with an empty requirement list, and must not claim
      a signature is needed.  Assigning the scheme to all 10 previously
      undeclared operations would have documented a credential requirement on
      these two, which is a lie in the opposite direction.
    """

    schema = _standalone_schema()
    operations = _standalone_operations(schema)
    # Before anything is concluded from the scan, prove the scan is real.
    _assert_the_standalone_scan_matched_something(operations, minimum=15)
    schemes = schema["components"]["securitySchemes"]
    # One signed scheme, and no cookie scheme: this process has no local-cookie
    # authority, so that is the granularity the assertions below can use.
    assert set(schemes) == {"RavenServiceSignature"}

    undeclared: list[tuple[str, str]] = []
    wrong: list[tuple[str, str, object, str]] = []
    for path, method in operations:
        operation = schema["paths"][path][method]
        if "security" not in operation:
            undeclared.append((path, method))
            continue
        security = operation["security"]
        if _standalone_policy_without_credentials(path) is not None:
            if security != [_STANDALONE_SIGNATURE]:
                wrong.append((path, method, security, "intercepted with no credentials"))
        elif _standalone_policy_with_a_signature(path) is not None:
            if not security or {} in security:
                wrong.append((path, method, security, "claims no authority is needed"))
            elif _STANDALONE_SIGNATURE not in security:
                wrong.append((path, method, security, "omits the signed scheme"))
        elif _STANDALONE_SIGNATURE in security:
            wrong.append(
                (path, method, security, "demands a signature the middleware never asks for")
            )

    assert undeclared == []
    assert wrong == []

    # The set of operations that must name the signed scheme is taken from the
    # oracle, not from a count.  A published-operation total would be a drift
    # alarm that a legitimately added route trips, and it says nothing about
    # correctness the per-operation check above has not already said; these
    # equalities say it exactly.  For the record, the defect was 10 of 15
    # operations declaring nothing at all.
    assert {
        (path, method)
        for path, method in operations
        if _standalone_policy_with_a_signature(path) is not None
    } == {
        (path, method)
        for path, method in operations
        if schema["paths"][path][method]["security"] == [_STANDALONE_SIGNATURE]
    }
    assert {
        (path, method)
        for path, method in operations
        if _standalone_policy_with_a_signature(path) is None
    } == {
        (path, method)
        for path, method in operations
        if schema["paths"][path][method]["security"] == []
    }

    # Nothing documented references a scheme the schema does not define.  The
    # canonical ``/v1/chats`` routers declare a combined cookie-or-signature
    # requirement for the shared app, and the cookie scheme is deliberately not
    # defined here, so a renderer that passed those declarations through
    # unchanged would leave a dangling reference.
    for path, method in operations:
        for requirement in schema["paths"][path][method]["security"]:
            assert set(requirement).issubset(schemes), (path, method, requirement)


def test_the_standalone_openapi_names_the_signed_scheme_on_every_enforced_route() -> None:
    """Named, so the fix cannot silently revert to omitting these requirements."""

    schema = _standalone_schema()
    _assert_the_standalone_scan_matched_something(_standalone_operations(schema), minimum=15)
    assert len(_PREVIOUSLY_UNDECLARED_STANDALONE_OPERATIONS) == 10

    enforced = 0
    for path, method in sorted(_PREVIOUSLY_UNDECLARED_STANDALONE_OPERATIONS):
        operation = schema["paths"][path][method]
        assert "security" in operation, (path, method)
        if _standalone_policy_with_a_signature(path) is not None:
            assert operation["security"] == [_STANDALONE_SIGNATURE], (path, method)
            enforced += 1
        else:
            # The two chat health probes the middleware genuinely does not
            # intercept.  They now say so explicitly instead of omitting the
            # block, and they do not claim a credential is needed.
            assert operation["security"] == [], (path, method)
    assert enforced == 8

    assert len(_STANDALONE_JOBS_OPERATIONS) == 7
    for path, method in sorted(_STANDALONE_JOBS_OPERATIONS):
        assert schema["paths"][path][method]["security"] == [_STANDALONE_SIGNATURE], (path, method)


def _standalone_signed_posture(app) -> None:
    """The signed state a completed startup leaves on this app, every purpose.

    One key per purpose, so a refusal below can only be the middleware
    declining the caller, never a keyring that happens to lack a key.
    """

    app.state.raven_analytics_admin_settings = None
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-chat-api:8080",
        keys=tuple(
            ServiceKey(
                key_id=f"standalone-{purpose.value}",
                purpose=purpose,
                site="raven.localhost",
                secret=b"a" * 32,
            )
            for purpose in ServicePurpose
        ),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()


def _record_whether_the_downstream_app_is_entered(app) -> list[bool]:
    """Wrap the signed middleware's downstream so entry can be observed.

    The question a status code cannot answer on its own is whether the request
    reached the application behind the middleware at all -- a pre-parse refusal
    means FastAPI never decoded the untrusted body.  ASGI is the only place
    that is observable, and a ``TestClient`` is an ``httpx.Client``, which this
    repository's network-proofing fixture takes apart.
    """

    stack = app.build_middleware_stack()
    app.middleware_stack = stack
    node = stack
    while node is not None and not isinstance(node, SignedServiceAuthMiddleware):
        node = getattr(node, "app", None)
    assert isinstance(node, SignedServiceAuthMiddleware), "signed middleware is not mounted"
    downstream = node.app
    entered: list[bool] = []

    async def recorder(scope, receive, send):
        entered.append(True)
        await downstream(scope, receive, send)

    node.app = recorder
    return entered


def _standalone_asgi_call(app, method: str, path: str, body: bytes, headers: dict[str, str]) -> int:
    """One request of any method through the composed stack, at ASGI level."""

    sent: list[dict] = []
    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.request", "body": b"", "more_body": False}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"rag-chat-api:8080")]
        + [(name.encode("ascii"), value.encode("ascii")) for name, value in headers.items()],
        "server": ("rag-chat-api", 8080),
        "client": ("10.0.0.2", 51234),
    }
    asyncio.run(app(scope, receive, send))
    return next(message["status"] for message in sent if message["type"] == "http.response.start")


# Two probes per published operation, driven at ASGI level against the
# composed app: a caller presenting nothing, and a caller presenting a
# syntactically plausible but invalid signature plus both routing claims.  The
# recorded value is ``(status, whether the downstream app was entered)``.
#
# This is the enforcement surface, and the schema fix must not move it.  These
# 30 decisions over 15 operations were measured byte-identically before and
# after the fix.  They are also the evidence for what the schema was silent
# about: every jobs route and the administrator route refuse an unsigned caller
# *without entering the downstream app at all*, while the two chat health
# probes are entered by an unsigned caller and so truthfully document ``[]``.
#
# The five ``/v1/chats*`` "nothing" rows were re-recorded on 2026-10-06, and
# that change is an enforcement change, deliberately: they were ``(422, True)``
# -- a caller presenting no credential reached FastAPI, which decoded its body
# and answered from the validation layer -- and they are now ``(401, False)``
# because the gate intercepts the chats family unconditionally
# (``test_service_auth_pre_parse.py::test_the_gap_as_it_was_and_as_it_is``).
_STANDALONE_ENFORCEMENT_DECISIONS = {
    # Completion joins the ADMIN surface; both probes must stop before routing.
    ("/v1/admin/retirement-completions", "POST", "nothing"): (401, False),
    ("/v1/admin/retirement-completions", "POST", "bogus-signature"): (401, False),
    ("/v1/admin/retirement-status", "POST", "nothing"): (401, False),
    ("/v1/admin/retirement-status", "POST", "bogus-signature"): (401, False),
    ("/v1/admin/raven-manifest", "POST", "nothing"): (401, False),
    ("/v1/admin/raven-manifest", "POST", "bogus-signature"): (401, False),
    ("/v1/admin/raven-removal-receipts", "POST", "nothing"): (401, False),
    ("/v1/admin/raven-removal-receipts", "POST", "bogus-signature"): (401, False),
    ("/v1/admin/oauth-revocations", "POST", "nothing"): (401, False),
    ("/v1/admin/oauth-revocations", "POST", "bogus-signature"): (401, False),
    ("/v1/admin/identity-retirements", "POST", "nothing"): (401, False),
    ("/v1/admin/identity-retirements", "POST", "bogus-signature"): (401, False),
    ("/v1/chats/{chat_id}", "GET", "nothing"): (401, False),
    ("/v1/chats/{chat_id}", "GET", "bogus-signature"): (401, False),
    ("/v1/chats/{chat_id}", "PATCH", "nothing"): (401, False),
    ("/v1/chats/{chat_id}", "PATCH", "bogus-signature"): (401, False),
    ("/v1/chats/{chat_id}/events", "POST", "nothing"): (401, False),
    ("/v1/chats/{chat_id}/events", "POST", "bogus-signature"): (401, False),
    ("/v1/chats/{chat_id}/messages", "GET", "nothing"): (401, False),
    ("/v1/chats/{chat_id}/messages", "GET", "bogus-signature"): (401, False),
    ("/v1/chats/{chat_id}/messages/{message_id}/feedback", "PATCH", "nothing"): (401, False),
    ("/v1/chats/{chat_id}/messages/{message_id}/feedback", "PATCH", "bogus-signature"): (401, False),
    ("/v1/health/chat/live", "GET", "nothing"): (200, True),
    ("/v1/health/chat/live", "GET", "bogus-signature"): (200, True),
    ("/v1/health/chat/ready", "GET", "nothing"): (503, True),
    ("/v1/health/chat/ready", "GET", "bogus-signature"): (503, True),
    ("/v1/raven/jobs", "POST", "nothing"): (401, False),
    ("/v1/raven/jobs", "POST", "bogus-signature"): (401, False),
    ("/v1/raven/jobs/cancel-uncertain", "POST", "nothing"): (401, False),
    ("/v1/raven/jobs/cancel-uncertain", "POST", "bogus-signature"): (401, False),
    ("/v1/raven/jobs/citations", "POST", "nothing"): (401, False),
    ("/v1/raven/jobs/citations", "POST", "bogus-signature"): (401, False),
    ("/v1/raven/jobs/citations/reply", "POST", "nothing"): (401, False),
    ("/v1/raven/jobs/citations/reply", "POST", "bogus-signature"): (401, False),
    ("/v1/raven/jobs/relevance/reply", "POST", "nothing"): (401, False),
    ("/v1/raven/jobs/relevance/reply", "POST", "bogus-signature"): (401, False),
    ("/v1/raven/jobs/status", "POST", "nothing"): (401, False),
    ("/v1/raven/jobs/status", "POST", "bogus-signature"): (401, False),
    ("/v1/raven/jobs/terminal/reply", "POST", "nothing"): (401, False),
    ("/v1/raven/jobs/terminal/reply", "POST", "bogus-signature"): (401, False),
}

_STANDALONE_PROBES = {
    "nothing": {"content-type": "application/json"},
    "bogus-signature": {
        "content-type": "application/json",
        "authorization": "Signature sig1=:AAAA:",
        "signature": "sig1=:AAAA:",
        "signature-input": 'sig1=("@method");created=1',
        "x-chat-owner": "owner@example.invalid",
        "x-raven-channel": "channel-1",
    },
}


def test_the_standalone_app_enforcement_is_unchanged_by_the_documented_schema() -> None:
    """The accept/reject map over every published operation, pinned.

    The schema fix is documentation only: it edits ``app.openapi``, which the
    request path never consults.  This proof is what makes that claim checkable
    rather than asserted -- the full decision map, measured at ASGI level with
    no ``httpx`` anywhere, recorded before the fix and required to stay
    identical after it.
    """

    operations = _standalone_operations(_standalone_schema())
    _assert_the_standalone_scan_matched_something(operations, minimum=15)

    observed: dict[tuple[str, str, str], tuple[object, bool]] = {}
    for path, method in operations:
        for label, headers in _STANDALONE_PROBES.items():
            app = _standalone_app()
            _standalone_signed_posture(app)
            entered = _record_whether_the_downstream_app_is_entered(app)
            status = _standalone_asgi_call(
                app,
                method.upper(),
                _standalone_concrete_path(path),
                b"" if method.upper() in {"GET", "HEAD"} else b'{"probe": "synthetic"}',
                headers,
            )
            observed[(path, method.upper(), label)] = (status, bool(entered))

    assert observed == _STANDALONE_ENFORCEMENT_DECISIONS
    assert len(observed) == 40  # Includes both probes for the new completion operation.

    # The sharpest property the map carries, stated separately so it cannot be
    # lost in a wholesale re-record: every operation the schema now documents
    # as requiring the signed scheme refuses an unsigned caller, and the seven
    # jobs routes and the administrator route do it *pre-parse* -- the
    # downstream app is never entered, so FastAPI never decodes the body.
    schema = _standalone_schema()
    for path, method in operations:
        if schema["paths"][path][method]["security"] != [_STANDALONE_SIGNATURE]:
            continue
        status, entered = observed[(path, method.upper(), "bogus-signature")]
        assert status == 401, (path, method)
        assert entered is False, (path, method)
    for path, method in sorted(_STANDALONE_JOBS_OPERATIONS) + [
        ("/v1/admin/identity-retirements", "post")
    ]:
        assert observed[(path, method.upper(), "nothing")] == (401, False), (path, method)
    # Every operation that names the signed scheme now refuses a caller that
    # presents nothing without entering the app, the chats family included.
    for path, method in operations:
        if schema["paths"][path][method]["security"] == [_STANDALONE_SIGNATURE]:
            assert observed[(path, method.upper(), "nothing")] == (401, False), (path, method)


def test_wake_on_open_is_installed_by_the_composition_root_and_can_be_switched_off(monkeypatch) -> None:
    """The conversation slice only sees an ``app.state`` callable; this root owns it."""

    import asyncio
    from types import SimpleNamespace

    from scr.integrations.model_gateway_readiness import ModelGatewayWarmer

    settings = _chat_settings()
    monkeypatch.delenv("RAVEN_CHAT_WAKE_ON_OPEN", raising=False)
    app = SimpleNamespace(state=SimpleNamespace())
    warmer = raven_chat_app.install_model_wake_on_open(app, settings)
    assert isinstance(warmer, ModelGatewayWarmer)
    assert app.state.chat_conversation_opened == warmer.wake
    asyncio.run(raven_chat_app.close_model_wake_on_open(app))
    assert app.state.chat_conversation_opened is None and app.state.chat_model_warmer is None
    # Closing twice, or with nothing installed, is safe.
    asyncio.run(raven_chat_app.close_model_wake_on_open(app))

    monkeypatch.setenv("RAVEN_CHAT_WAKE_ON_OPEN", "false")
    disabled = SimpleNamespace(state=SimpleNamespace())
    assert raven_chat_app.install_model_wake_on_open(disabled, settings) is None
    assert disabled.state.chat_conversation_opened is None


def test_the_standalone_terminal_outcome_enum_is_the_answer_outcome_literal() -> None:
    """M5.3: the isolated app publishes the same terminal enum as the API."""
    from typing import get_args

    from scr.DB.validation import AnswerOutcome

    components = _standalone_schema()["components"]["schemas"]
    assert "RavenTerminalAnswerMetadata" in components
    assert set(components["RavenTerminalAnswerMetadata"]["properties"]["outcome"]["enum"]) == set(
        get_args(AnswerOutcome)
    )
