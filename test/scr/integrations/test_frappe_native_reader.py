from __future__ import annotations

import json
from base64 import b64encode
from hashlib import sha256
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from scr.integrations.frappe_native_reader import (
    FrappeNativeRavenClient,
    FrappeNativeRavenHistory,
    FrappeNativeReaderSettings,
    RavenDeliverySettings,
)
from scr.integrations.raven_native_source import RavenNativeSourceAdapter, RavenNativeSourceDenied, RavenNativeSourceUnavailable
from scr.stores.access.backend_client import StudentAccessContext


def test_native_reader_signs_exact_utf8_payload_with_effective_host() -> None:
    import asyncio
    from datetime import UTC, datetime

    from scr.integrations.frappe_native_reader import FrappeNativeReaderSettings, FrappeNativeRavenClient
    from scr.integrations.frappe_native_reader import RavenDeliverySettings
    from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, verify_http_request

    class Replay:
        async def consume(self, *, key: str, ttl_seconds: int) -> bool:
            return True

    key = ServiceKey("api-reader-a", ServicePurpose.NATIVE_READ, "raven.localhost", b"n" * 32)
    sender = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    delivery = RavenDeliverySettings(
        callback_url="http://raven-bridge:8000/api/method/raven_chat_bridge.events.deliver_job_result",
        callback_token="legacy-only-token" * 2,
        callback_host="raven.localhost",
    )
    settings = FrappeNativeReaderSettings.from_delivery_settings(
        delivery, service_auth_settings=sender, site="raven.localhost"
    )
    client = FrappeNativeRavenClient(settings)
    try:
        import json
        payload = {"owner_user_id": "student-a", "channel_id": "channel-a", "message_id": "source-a", "expected_role": "user"}
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = client._headers(url=settings.source_url, payload=payload, body=body)
    finally:
        client.close()
    receiver = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="raven.localhost", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    principal = asyncio.run(
        verify_http_request(
            ServiceAuthRequest("POST", "http", "raven.localhost", "/api/method/raven_chat_bridge.native_reader.resolve_native_source", "", headers, body),
            settings=receiver, purpose=ServicePurpose.NATIVE_READ, expected_site="raven.localhost",
            replay_store=Replay(), require_owner_channel=True, now=datetime.now(UTC),
        )
    )
    assert headers["host"] == "raven.localhost"
    assert principal.owner_user_id == "student-a"


# The following reader tests use httpx.MockTransport only. They exercise the
# API-side bridge client and adapter boundary without a Frappe site or network.

def _enable_legacy_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "development")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "development")


def _reader_settings() -> FrappeNativeReaderSettings:
    delivery = RavenDeliverySettings(
        callback_url="http://raven-bridge.invalid/api/method/raven_chat_bridge.events.deliver_job_result",
        callback_token="x" * 32,
        callback_host="raven.localhost",
    )
    return FrappeNativeReaderSettings.from_delivery_settings(delivery)


def _source_payload(
    *,
    owner: str = "student-a",
    site: str = "raven.localhost",
    channel: str = "thread-a",
    message_id: str = "source-a",
    role: str = "user",
    revision: int = 1,
    created_at: datetime | None = None,
) -> dict[str, object]:
    timestamp = (created_at or datetime(2026, 9, 30, tzinfo=UTC)).isoformat().replace("+00:00", "Z")
    return {
        "owner_user_id": owner,
        # The API reader has a configured site; the bridge response does not
        # claim authority over it. Keeping this optional key out of validation
        # proves the client uses its own site-bound adapter.
        "site": site,
        "assigned_bot_id": "bot-a",
        "conversation_channel_id": channel,
        "message_channel_id": channel,
        "source_title": None,
        "channel_created_at": timestamp,
        "channel_last_activity_at": timestamp,
        "message_id": message_id,
        "content": f"synthetic {message_id}",
        "content_type": "plain",
        "message_created_at": timestamp,
        "role": role,
        "source_revision": revision,
    }


def _mock_reader(handler) -> FrappeNativeRavenClient:
    return FrappeNativeRavenClient(_reader_settings(), client=httpx.Client(transport=httpx.MockTransport(handler)))


def _access() -> StudentAccessContext:
    return StudentAccessContext(user_id="student-a", role="student", course_offering_ids=())


def test_reader_resolve_posts_compact_utf8_and_accepts_bridge_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_legacy_reader(monkeypatch)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"message": _source_payload()})

    reader = _mock_reader(handler)
    try:
        candidate = reader.resolve(access=_access(), site="raven.localhost", channel_id="thread-a", message_id="source-a")
    finally:
        reader._client.close()

    assert candidate.owner_user_id == "student-a"
    assert candidate.source_revision == 1
    assert captured[0].headers["host"] == "raven.localhost"
    assert json.loads(captured[0].content) == {
        "owner_user_id": "student-a",
        "channel_id": "thread-a",
        "message_id": "source-a",
        "expected_role": "user",
    }


@pytest.mark.parametrize("status", [401, 403, 404])
def test_reader_denies_bridge_status_failures_without_leaking_response(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _enable_legacy_reader(monkeypatch)
    reader = _mock_reader(lambda _request: httpx.Response(status, text="untrusted response"))
    try:
        with pytest.raises(RavenNativeSourceDenied):
            reader.resolve(access=_access(), site="raven.localhost", channel_id="thread-a", message_id="source-a")
    finally:
        reader._client.close()


def test_reader_denies_invalid_json_and_malformed_source_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_legacy_reader(monkeypatch)
    responses = iter(
        [
            httpx.Response(200, content=b"not-json"),
            httpx.Response(200, json={"message": {"owner_user_id": "student-a"}}),
        ]
    )
    reader = _mock_reader(lambda _request: next(responses))
    try:
        with pytest.raises(RavenNativeSourceDenied):
            reader.resolve(access=_access(), site="raven.localhost", channel_id="thread-a", message_id="source-a")
        with pytest.raises(RavenNativeSourceDenied):
            reader.resolve(access=_access(), site="raven.localhost", channel_id="thread-a", message_id="source-a")
    finally:
        reader._client.close()


def test_history_accepts_verified_chronological_window_and_denies_owner_or_revision_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_legacy_reader(monkeypatch)
    early = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
    terminal = early + timedelta(seconds=1)
    accepted = {
        "sources": [
            _source_payload(message_id="source-0", created_at=early, revision=1),
            _source_payload(message_id="source-a", created_at=terminal, revision=1),
        ],
        "has_more_before": True,
    }
    denied_owner = _source_payload(owner="student-b", revision=1)
    denied_revision = _source_payload(revision=True)  # bool must not cross the source boundary.
    responses = iter([httpx.Response(200, json=accepted), httpx.Response(200, json=denied_owner), httpx.Response(200, json=denied_revision)])
    reader = _mock_reader(lambda _request: next(responses))
    adapter = RavenNativeSourceAdapter(site="raven.localhost", resolver=reader)
    history = FrappeNativeRavenHistory(adapter=adapter, resolver=reader)
    try:
        window = history.history_through_source(
            access=_access(), channel_id="thread-a", message_id="source-a", limit=2
        )
        assert [source.message_id for source in window] == ["source-0", "source-a"]
        assert window.has_more_before is True
        with pytest.raises(RavenNativeSourceDenied):
            history.resolve_verified_message(
                access=_access(), channel_id="thread-a", message_id="source-a", expected_role="user"
            )
        with pytest.raises(RavenNativeSourceDenied):
            history.resolve_verified_message(
                access=_access(), channel_id="thread-a", message_id="source-a", expected_role="user"
            )
    finally:
        reader._client.close()


def test_conversation_reader_denies_cross_site_or_channel_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_legacy_reader(monkeypatch)
    timestamp = "2026-09-30T12:00:00Z"
    payload = {
        "owner_user_id": "student-a",
        "site": "other.site",
        "conversation_channel_id": "thread-b",
        "assigned_bot_id": "bot-a",
        "created_at": timestamp,
        "last_activity_at": timestamp,
        "last_activity_is_creation_fallback": False,
    }
    reader = _mock_reader(lambda _request: httpx.Response(200, json=payload))
    history = FrappeNativeRavenHistory(adapter=RavenNativeSourceAdapter(site="raven.localhost", resolver=reader), resolver=reader)
    try:
        with pytest.raises(RavenNativeSourceDenied):
            history.get_conversation(access=_access(), channel_id="thread-a")
    finally:
        reader._client.close()


@pytest.mark.parametrize("status", [429, 500, 503])
def test_reader_classifies_transient_bridge_status_as_unavailable(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _enable_legacy_reader(monkeypatch)
    reader = _mock_reader(
        lambda _request: httpx.Response(status, headers={"Retry-After": "7" if status == 429 else "invalid"})
    )
    try:
        with pytest.raises(RavenNativeSourceUnavailable) as raised:
            reader.resolve(access=_access(), site="raven.localhost", channel_id="thread-a", message_id="source-a")
    finally:
        reader._client.close()
    assert raised.value.retry_after_seconds == (7 if status == 429 else 1)


def test_reader_classifies_transport_error_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_legacy_reader(monkeypatch)

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("synthetic", request=_request)

    reader = _mock_reader(handler)
    try:
        with pytest.raises(RavenNativeSourceUnavailable):
            reader.resolve(access=_access(), site="raven.localhost", channel_id="thread-a", message_id="source-a")
    finally:
        reader._client.close()


def test_reader_resolves_then_rechecks_server_verified_image_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_legacy_reader(monkeypatch)
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (64, 64), (30, 60, 200)).save(buffer, format="PNG")
    content = buffer.getvalue()
    attachment = {
        "attachment_id": "image-message", "source_message_id": "source-a", "source_revision": 1,
        "server_handle": "private-file-a", "media_type": "image/png", "byte_size": len(content),
        "sha256": sha256(content).hexdigest(),
    }
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path.endswith("resolve_native_image_reference"):
            return httpx.Response(200, json={"attachment": attachment})
        return httpx.Response(200, json={"attachment": attachment, "content_base64": b64encode(content).decode("ascii")})

    reader = _mock_reader(handler)
    try:
        reference = reader.resolve_image_reference(
            access=_access(), channel_id="thread-a", question_message_id="source-a",
            question_source_revision=1, attachment_id="image-message",
        )
        verified = reader.read_verified_image(access=_access(), channel_id="thread-a", reference=reference)
    finally:
        reader._client.close()

    # The bridge proved the original bytes; the model reads their prepared JPEG.
    from scr.shared.image_input import prepare_question_image
    assert verified.content == prepare_question_image(content)
    assert verified.reference.media_type == "image/jpeg"
    assert [request.url.path.rsplit(".", 1)[-1] for request in captured] == [
        "resolve_native_image_reference", "read_native_image",
    ]
    assert json.loads(captured[1].content)["sha256"] == attachment["sha256"]


def test_reader_rejects_changed_image_metadata_or_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_legacy_reader(monkeypatch)
    content = b"\x89PNG\r\n\x1a\nverified-image"
    attachment = {
        "attachment_id": "image-message", "source_message_id": "source-a", "source_revision": 1,
        "server_handle": "private-file-a", "media_type": "image/png", "byte_size": len(content),
        "sha256": sha256(content).hexdigest(),
    }
    responses = iter((
        httpx.Response(200, json={"attachment": attachment}),
        httpx.Response(200, json={"attachment": {**attachment, "server_handle": "replaced-file"}, "content_base64": b64encode(content).decode("ascii")}),
    ))
    reader = _mock_reader(lambda _request: next(responses))
    try:
        reference = reader.resolve_image_reference(
            access=_access(), channel_id="thread-a", question_message_id="source-a",
            question_source_revision=1, attachment_id="image-message",
        )
        with pytest.raises(RavenNativeSourceDenied, match="evidence changed"):
            reader.read_verified_image(access=_access(), channel_id="thread-a", reference=reference)
    finally:
        reader._client.close()


def test_the_bridge_callback_settings_have_one_home() -> None:
    """The callback destination is the Frappe reader's; the job contract reuses it.

    ``RavenDeliverySettings`` and ``CALLBACK_TOKEN_HEADER`` moved here from
    ``raven_job_contract`` (``answering``) on 2026-10-06 so that the ``raven``
    slice imports no business slice.  The contract imports both names rather
    than declaring a copy, so existing importers get the very same objects.
    """

    import scr.integrations.frappe_native_reader as reader
    import scr.integrations.raven_job_contract as contract

    assert contract.RavenDeliverySettings is reader.RavenDeliverySettings
    assert reader.RavenDeliverySettings.__module__ == reader.__name__
    assert contract.CALLBACK_TOKEN_HEADER == reader.CALLBACK_TOKEN_HEADER == "X-Raven-Callback-Token"
