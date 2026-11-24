from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from starlette.requests import Request

import scr.integrations.service_auth as service_auth_adapter
from scr.integrations.service_auth import (
    SignedServiceAuthMiddleware,
    _read_limited_body,
    initialize_service_auth,
    require_service_request,
)
from scr.shared.service_auth import (
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    ServiceAuthRequest,
    MAX_LIBRARY_SIGNED_BODY_BYTES,
    MAX_SIGNED_BODY_BYTES,
    sign_http_request,
)


class _Replay:
    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        return True


def _settings() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-chat-api:8080",
        keys=(
            ServiceKey(
                key_id="metadata-a",
                purpose=ServicePurpose.CHAT_METADATA,
                site="raven.localhost",
                secret=b"m" * 32,
            ),
        ),
        replay_redis_url="redis://replay-auth:6379/0",
        allow_insecure_same_host_http=True,
    )


def _request(headers: dict[str, str], *, raw_path: bytes = b"/v1/chats/abc", body: bytes = b"{}") -> Request:
    app = SimpleNamespace(
        state=SimpleNamespace(
            raven_service_auth_settings=_settings(),
            raven_service_auth_replay_store=_Replay(),
        )
    )
    raw_headers = [(b"host", b"rag-chat-api:8080")] + [(key.encode("ascii"), value.encode("ascii")) for key, value in headers.items()]
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "PATCH",
        "scheme": "http",
        "path": "/v1/chats/abc",
        "raw_path": raw_path,
        "query_string": b"before=a%2Bb",
        "headers": raw_headers,
        "client": ("127.0.0.1", 1234),
        "server": ("rag-chat-api", 8080),
        "app": app,
    }
    return Request(scope, receive)


def _signed_headers(*, raw_path: bytes = b"/v1/chats/abc", body: bytes = b"{}") -> dict[str, str]:
    key = _settings().keys[0]
    unsigned = ServiceAuthRequest(
        method="PATCH",
        scheme="http",
        authority="rag-chat-api:8080",
        path=raw_path.decode("ascii"),
        query="before=a%2Bb",
        headers={},
        body=body,
    )
    return sign_http_request(
        unsigned,
        key=key,
        owner_user_id="student-a",
        channel_id="channel-a",
        nonce="a" * 24,
        created=datetime.now(UTC),
    )


def test_adapter_verifies_exact_raw_target_before_framework_decodes_it() -> None:
    request = _request(_signed_headers())
    principal = asyncio.run(
        require_service_request(
            request,
            purpose=ServicePurpose.CHAT_METADATA,
            expected_site="raven.localhost",
            legacy_token=None,
            require_owner_channel=True,
        )
    )
    assert principal.owner_user_id == "student-a"


def test_adapter_rejects_duplicate_sensitive_headers_before_signature_work() -> None:
    headers = _signed_headers()
    request = _request(headers)
    request.scope["headers"].append((b"x-raven-site", b"raven.localhost"))
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            require_service_request(
                request,
                purpose=ServicePurpose.CHAT_METADATA,
                expected_site="raven.localhost",
                legacy_token=None,
                require_owner_channel=True,
            )
        )
    assert error.value.status_code == 401


def test_adapter_maps_replay_outage_to_safe_503() -> None:
    request = _request(_signed_headers())

    class _OfflineReplay:
        async def consume(self, *, key: str, ttl_seconds: int) -> bool:
            raise OSError("offline")

    request.app.state.raven_service_auth_replay_store = _OfflineReplay()
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            require_service_request(
                request,
                purpose=ServicePurpose.CHAT_METADATA,
                expected_site="raven.localhost",
                legacy_token=None,
                require_owner_channel=True,
            )
        )
    assert error.value.status_code == 503


def test_asgi_middleware_verifies_signed_raw_body_before_typed_handler_runs() -> None:
    """A signed body is verified once, then replayed unchanged to FastAPI."""

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from scr.integrations.service_auth import SignedServiceAuthMiddleware
    from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES

    app = FastAPI()
    app.state.raven_service_auth_settings = _settings()
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(site="raven.localhost", service_token="x" * 32)
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    handled: list[int] = []

    @app.post("/v1/raven/jobs")
    async def handler(payload: dict[str, int]) -> dict[str, int]:
        handled.append(payload["value"])
        return {"value": payload["value"]}

    body = b'{"value":7}'
    key = _settings().keys[0]
    # JOBS uses a purpose-scoped key, so make the app keyring purpose-correct.
    app.state.raven_service_auth_settings.keys = (
        ServiceKey(key_id="jobs-a", purpose=ServicePurpose.JOBS, site="raven.localhost", secret=b"j" * 32),
    )
    signed = sign_http_request(
        ServiceAuthRequest(
            method="POST",
            scheme="http",
            authority="rag-chat-api:8080",
            path="/v1/raven/jobs",
            query="",
            headers={"content-type": "application/json"},
            body=body,
        ),
        key=app.state.raven_service_auth_settings.keys[0],
        owner_user_id="student-a",
        channel_id="channel-a",
        nonce="m" * 24,
        created=datetime.now(UTC),
    )
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        response = client.post("/v1/raven/jobs", content=body, headers=signed)
        assert response.status_code == 200
        assert response.json() == {"value": 7}
        assert handled == [7]
        # The unsigned request is rejected by middleware; malformed JSON never
        # reaches FastAPI's Pydantic decoder or the handler.
        rejected = client.post("/v1/raven/jobs", content=b"not-json")
    assert rejected.status_code == 401


def test_library_multipart_envelope_has_a_larger_scoped_cap_without_raising_other_routes() -> None:
    """A library upload can exceed the JSON cap only under the library key."""

    assert MAX_LIBRARY_SIGNED_BODY_BYTES == (50 * 1024 * 1024) + (64 * 1024)

    app = FastAPI()
    key = ServiceKey(
        key_id="library-a", purpose=ServicePurpose.LIBRARY, site="raven.localhost", secret=b"l" * 32
    )
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-chat-api:8080",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(site="raven.localhost", service_token="x" * 32)
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)

    @app.post("/v1/data/documents")
    async def library_upload(request: Request) -> dict[str, str]:
        return {"purpose": request.state.raven_service_auth_purpose}

    body = b"x" * (MAX_SIGNED_BODY_BYTES + 1)
    headers = sign_http_request(
        ServiceAuthRequest(
            method="POST",
            scheme="http",
            authority="rag-chat-api:8080",
            path="/v1/data/documents",
            query="",
            headers={"content-type": "multipart/form-data; boundary=unit"},
            body=body,
        ),
        key=key,
        owner_user_id="student-a",
        channel_id=None,
        nonce="u" * 24,
        created=datetime.now(UTC),
    )
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        accepted = client.post("/v1/data/documents", content=body, headers=headers)
        rejected = client.post("/v1/data/documents", content=b"x" * (MAX_LIBRARY_SIGNED_BODY_BYTES + 1), headers=headers)

    assert accepted.status_code == 200
    assert accepted.json() == {"purpose": ServicePurpose.LIBRARY.value}
    assert rejected.status_code == 413


def test_lifespan_fails_closed_and_closes_the_replay_client_when_durability_check_fails(monkeypatch) -> None:
    """A signed app cannot start if its dedicated nonce store is not durable."""

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from scr.shared.service_auth import ServiceAuthConfigurationError

    settings = _settings()
    closed: list[bool] = []

    class _UndurableReplay:
        async def verify_durable_configuration(self) -> None:
            raise ServiceAuthConfigurationError("not durable")

        async def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(
        service_auth_adapter.ServiceAuthSettings,
        "from_environment",
        classmethod(lambda cls: settings),
    )
    monkeypatch.setattr(
        service_auth_adapter.RedisReplayStore,
        "from_url",
        classmethod(lambda cls, url, **_settings: _UndurableReplay()),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await initialize_service_auth(app)
        yield

    app = FastAPI(lifespan=lifespan)
    with pytest.raises(ServiceAuthConfigurationError):
        with TestClient(app):
            pass
    assert closed == [True]


@pytest.mark.parametrize(
    ("path", "purpose", "requires_identity", "includes_channel"),
    [
        ("/v1/raven/jobs/status", ServicePurpose.JOBS, True, True),
        ("/v1/chats/11111111-1111-1111-1111-111111111111", ServicePurpose.CHAT_METADATA, True, True),
        ("/v1/chats/11111111-1111-1111-1111-111111111111/memory/facts", ServicePurpose.CHAT_METADATA, True, True),
        ("/v1/data/documents", ServicePurpose.LIBRARY, True, False),
        ("/v1/processes/library-job", ServicePurpose.LIBRARY, True, False),
        ("/v1/admin/academic-resources", ServicePurpose.LIBRARY_ADMIN, True, False),
        ("/v1/admin/analytics/report", ServicePurpose.ADMIN, False, False),
    ],
)
def test_signed_middleware_classifies_each_service_route_by_its_exact_scope(
    path: str,
    purpose: ServicePurpose,
    requires_identity: bool,
    includes_channel: bool,
) -> None:
    """Library calls have their own purpose and may omit a Raven channel."""

    key = ServiceKey(key_id=f"{purpose.value}-a", purpose=purpose, site="raven.localhost", secret=b"k" * 32)
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-chat-api:8080",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(site="raven.localhost", service_token="x" * 32)
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)

    @app.post(path)
    async def classified(request: Request) -> dict[str, str]:
        return {"purpose": request.state.raven_service_auth_purpose}

    body = b"{}"
    signed = sign_http_request(
        ServiceAuthRequest(
            method="POST", scheme="http", authority="rag-chat-api:8080", path=path, query="",
            headers={"content-type": "application/json"}, body=body,
        ),
        key=key,
        owner_user_id="student-a" if requires_identity else None,
        channel_id="channel-a" if includes_channel else None,
        nonce=(purpose.value[0] * 24),
        created=datetime.now(UTC),
    )
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        accepted = client.post(path, content=body, headers=signed)
        # Canonical metadata also has a local-cookie route.  A caller that
        # asserts bridge routing identity without its signature is S2S intent
        # and must fail here rather than falling through to the cookie path.
        rejected_headers = ({"X-Chat-Owner": "student-a", "X-Raven-Channel": "channel-a"}
                            if requires_identity else {})
        rejected = client.post(path, content=body, headers=rejected_headers)
    assert accepted.status_code == 200
    assert accepted.json() == {"purpose": purpose.value}
    assert rejected.status_code == 401


def test_signed_body_read_uses_one_total_deadline_for_empty_slow_trickle(monkeypatch) -> None:
    """Empty ASGI fragments cannot refresh the signed-body deadline indefinitely."""

    class Clock:
        def __init__(self) -> None:
            self._values = iter((0.0, 0.0, 0.01, 0.03))

        def time(self) -> float:
            return next(self._values)

    clock = Clock()
    waits: list[float] = []
    calls = 0

    async def receive():
        nonlocal calls
        calls += 1
        # The old per-fragment implementation would accept this third final
        # empty chunk after resetting the full timeout twice.
        return {"type": "http.request", "body": b"", "more_body": calls < 3}

    async def controlled_wait(awaitable, *, timeout: float):
        waits.append(timeout)
        return await awaitable

    monkeypatch.setattr(service_auth_adapter.asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(service_auth_adapter.asyncio, "wait_for", controlled_wait)
    monkeypatch.setattr(service_auth_adapter, "SIGNED_BODY_READ_TIMEOUT_SECONDS", 0.03)

    with pytest.raises(TimeoutError):
        asyncio.run(_read_limited_body({"headers": ()}, receive, MAX_SIGNED_BODY_BYTES))
    assert calls == 2
    assert waits == pytest.approx([0.03, 0.02])


def test_service_route_policy_is_the_gate_own_decision_for_a_path(monkeypatch) -> None:
    """The published policy is the middleware's, not a copy that could drift."""

    paths = (
        "/v1/raven/jobs", "/v1/raven/jobs/terminal/reply", "/v1/chats", "/v1/chats/x/messages",
        "/v1/data/documents", "/v1/processes/1", "/v1/admin/academic-resources/tree",
        "/v1/admin/analytics/report", "/v1/health/live", "/v1/raven/stream", "/openapi.json",
    )
    for path in paths:
        assert service_auth_adapter.service_route_policy(path) == service_auth_adapter._route_policy({"path": path})
    assert service_auth_adapter.service_route_policy("/v1/data/documents").purpose is ServicePurpose.LIBRARY
    assert service_auth_adapter.service_route_policy("/v1/health/live") is None

    sentinel = object()
    monkeypatch.setattr(service_auth_adapter, "_route_policy", lambda scope: sentinel)
    assert service_auth_adapter.service_route_policy("/anything") is sentinel
