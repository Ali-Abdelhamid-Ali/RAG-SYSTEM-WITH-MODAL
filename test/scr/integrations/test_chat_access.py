from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from scr.integrations.chat_access import resolve_chat_access
from scr.integrations.retirement_http_barrier import RetirementHttpAdmission
from test.scr.integrations.test_chat_bearer_auth import _RecordingBarrier
from scr.shared.service_auth import (
    ServicePrincipal,
    ServicePurpose,
)


def _signed_request(*, principal: ServicePrincipal, chat_id, mapped_chat_id) -> Request:
    adapter = SimpleNamespace(site="raven.localhost", chat_id_for_channel=lambda _: mapped_chat_id)
    app = SimpleNamespace(
        state=SimpleNamespace(
            raven_chat_settings=SimpleNamespace(site="raven.localhost", service_token="legacy-only" * 4, cursor_secret="c" * 32),
            retirement_http_configured=True, retirement_http_barrier=_RecordingBarrier(),
            retirement_http_admission=RetirementHttpAdmission(),
            account_epoch_evidence=SimpleNamespace(account_evidence=lambda owner: SimpleNamespace(epoch="a" * 64)),
            chat_service=SimpleNamespace(_adapter=adapter),
            raven_chat_session_factory=lambda: None,
            raven_service_auth_settings=SimpleNamespace(mode="signed"),
        )
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/v1/chats/{chat_id}",
        "raw_path": f"/v1/chats/{chat_id}".encode(),
        "query_string": b"",
        # No Authorization header: RFC 9421 metadata requests use the signed
        # principal carried by middleware, not a browser bearer token.
        "headers": [(b"host", b"rag-chat-api:8080")],
        "client": ("127.0.0.1", 1),
        "server": ("rag-chat-api", 8080),
        "app": app,
        "retirement_http_leases": [],
        "state": {
            "raven_service_auth_principal": principal,
            "raven_service_auth_purpose": ServicePurpose.CHAT_METADATA.value,
        },
    }
    return Request(scope)


def test_signed_metadata_principal_without_authorization_never_falls_back_to_cookie() -> None:
    chat_id = uuid4()
    request = _signed_request(
        principal=ServicePrincipal(
            key_id="metadata-a",
            purpose=ServicePurpose.CHAT_METADATA,
            site="raven.localhost",
            owner_user_id="student-a",
            channel_id="channel-a",
        ),
        chat_id=chat_id,
        mapped_chat_id=chat_id,
    )
    access = asyncio.run(resolve_chat_access(request, chat_id, state_changing=False))
    assert request.app.state.retirement_http_barrier.calls == [("raven.localhost", "student-a", "a" * 64)]
    assert access.owner_kind == "raven"
    assert access.owner.user_id == "student-a"
    assert access.channel_id == "channel-a"
    assert access.cursor_secret == b"c" * 32


def test_signed_metadata_cross_channel_locator_is_concealed() -> None:
    chat_id = uuid4()
    request = _signed_request(
        principal=ServicePrincipal(
            key_id="metadata-a",
            purpose=ServicePurpose.CHAT_METADATA,
            site="raven.localhost",
            owner_user_id="student-a",
            channel_id="channel-a",
        ),
        chat_id=chat_id,
        mapped_chat_id=uuid4(),
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(resolve_chat_access(request, chat_id, state_changing=False))
    assert error.value.status_code == 404


def test_signed_access_uses_verified_owner_and_channel_claims_not_spoofable_headers() -> None:
    chat_id = uuid4()
    request = _signed_request(
        principal=ServicePrincipal(
            key_id="metadata-a",
            purpose=ServicePurpose.CHAT_METADATA,
            site="raven.localhost",
            owner_user_id="student-a",
            channel_id="channel-a",
        ),
        chat_id=chat_id,
        mapped_chat_id=chat_id,
    )
    # The adapter resolves the path from signed claims. Browser/header values
    # are not an alternate owner or channel identity path.
    request.scope["headers"].extend(
        [(b"x-chat-owner", b"student-b"), (b"x-raven-channel", b"thread-b")]
    )

    access = asyncio.run(resolve_chat_access(request, chat_id, state_changing=True))

    assert access.owner.user_id == "student-a"
    assert access.channel_id == "channel-a"


def test_signed_access_fails_closed_without_the_rotation_stable_cursor_secret() -> None:
    chat_id = uuid4()
    request = _signed_request(
        principal=ServicePrincipal(
            key_id="metadata-a",
            purpose=ServicePurpose.CHAT_METADATA,
            site="raven.localhost",
            owner_user_id="student-a",
            channel_id="channel-a",
        ),
        chat_id=chat_id,
        mapped_chat_id=chat_id,
    )
    request.app.state.raven_chat_settings.cursor_secret = "short"

    with pytest.raises(HTTPException) as error:
        asyncio.run(resolve_chat_access(request, chat_id, state_changing=False))
    assert error.value.status_code == 503
    assert error.value.detail == "cursor_secret_not_configured"


def test_local_access_is_unavailable_in_a_production_profile_without_local_runtime() -> None:
    chat_id = uuid4()
    app = SimpleNamespace(state=SimpleNamespace())
    request = Request(
        {
            "type": "http", "method": "GET", "scheme": "http", "path": f"/v1/chats/{chat_id}",
            "raw_path": f"/v1/chats/{chat_id}".encode(), "query_string": b"",
            "headers": [(b"host", b"localhost")], "client": ("127.0.0.1", 1), "server": ("localhost", 80),
            "app": app,
        }
    )

    with pytest.raises(HTTPException) as error:
        asyncio.run(resolve_chat_access(request, chat_id, state_changing=False))
    assert error.value.status_code == 404


def test_a_loopback_cookie_request_is_the_same_404_now_that_local_access_is_retired() -> None:
    """The local-anonymous resolver went with the legacy projection.

    Before, an app that had the local runtime mounted resolved this request
    to a cookie-digest owner.  No runtime can mount it any more, so the
    request -- loopback peer, loopback Host, a cookie, local state on the app
    -- gets exactly the 404 every signed deployment always gave a request
    with no bridge credential.  Nothing on the request is consulted.
    """

    chat_id = uuid4()
    app = SimpleNamespace(
        state=SimpleNamespace(
            local_dev_analytics_session_factory=lambda: pytest.fail("no session may open"),
            local_dev_chat=(object(), object(), object(), object()),
        )
    )
    request = Request(
        {
            "type": "http", "method": "GET", "scheme": "http", "path": f"/v1/chats/{chat_id}",
            "raw_path": f"/v1/chats/{chat_id}".encode(), "query_string": b"",
            "headers": [(b"host", b"localhost"), (b"cookie", b"raven_local_chat_session=valid")],
            "client": ("127.0.0.1", 1), "server": ("localhost", 80), "app": app,
        }
    )

    for state_changing in (False, True):
        with pytest.raises(HTTPException) as error:
            asyncio.run(resolve_chat_access(request, chat_id, state_changing=state_changing))
        assert (error.value.status_code, error.value.detail) == (404, "not_found")


@pytest.mark.parametrize(
    "channel", [" channel-a", "channel-a ", "c" * 256, "ﻻ" * 256], ids=["leading", "trailing", "256-ascii", "256-arabic"]
)
def test_a_signed_channel_claim_persistence_would_refuse_is_401_not_a_500(channel: str) -> None:
    """The channel claim goes through the native provenance rule, as the owner
    claim goes through the ERP identity rule: a claim the native state rows
    would refuse is a bad claim (401), never a ValueError behind the route."""

    chat_id = uuid4()
    request = _signed_request(
        principal=ServicePrincipal(
            key_id="metadata-a",
            purpose=ServicePurpose.CHAT_METADATA,
            site="raven.localhost",
            owner_user_id="student-a",
            channel_id=channel,
        ),
        chat_id=chat_id,
        mapped_chat_id=chat_id,
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(resolve_chat_access(request, chat_id, state_changing=False))
    assert (error.value.status_code, error.value.detail) == (401, "unauthorized")


def test_an_at_limit_arabic_channel_claim_is_still_accepted() -> None:
    chat_id = uuid4()
    channel = "ﻻ" * 255  # 255 characters, 765 bytes
    request = _signed_request(
        principal=ServicePrincipal(
            key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA, site="raven.localhost",
            owner_user_id="student-a", channel_id=channel,
        ),
        chat_id=chat_id,
        mapped_chat_id=chat_id,
    )
    assert asyncio.run(resolve_chat_access(request, chat_id, state_changing=False)).channel_id == channel
