"""The signed LMS bridge client, driven through ``httpx.MockTransport`` only.

Nothing here opens a socket.  This file declares no autouse fixture that
replaces ``httpx.Client.send`` (CLAUDE.md section 5.5), because every test
drives a real ``httpx.Client`` over a mock transport.  Every signature is
verified with the shared core's own ``verify_http_request``, the same check
the bridge makes, so "signed" means "accepted by the verifier", not "has a
header".
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
import pytest

from scr.integrations.frappe_native_reader import RavenDeliverySettings
from scr.integrations.lms_contract import MAX_LMS_FILE_BYTES, MAX_LMS_FILE_CHUNK_BYTES, LmsCatalogPage, LmsLessonContent
from scr.integrations.lms_reader import (
    DEFAULT_MAX_JSON_RESPONSE_BYTES,
    FrappeLmsReader,
    LmsReaderRejected,
    LmsReaderSettings,
    LmsReaderUnavailable,
    lms_method_url,
)
from scr.shared.service_auth import (
    ServiceAuthError,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    verify_http_request,
)
from scr.stores.library.lms_ports import LmsContentReader

SITE = "raven.localhost"
PRINCIPAL = "lms-sync@service.invalid"
CALLBACK = "http://raven-bridge:8000/api/method/raven_chat_bridge.events.deliver_job_result"
METHOD_PREFIX = "/api/method/raven_chat_bridge.lms_read."
KEY = ServiceKey("api-reader-a", ServicePurpose.NATIVE_READ, SITE, b"n" * 32)
MODIFIED = "2026-10-12T09:00:00Z"


def _sender() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(KEY,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )


def _receiver() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority=SITE,
        keys=(KEY,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )


def _delivery() -> RavenDeliverySettings:
    return RavenDeliverySettings(callback_url=CALLBACK, callback_token="t" * 32, callback_host=SITE)


def _settings(**overrides: object) -> LmsReaderSettings:
    values: dict[str, object] = {
        "catalog_url": lms_method_url(CALLBACK, "lms_catalog"),
        "lesson_content_url": lms_method_url(CALLBACK, "lms_lesson_content"),
        "file_url": lms_method_url(CALLBACK, "lms_file"),
        "site": SITE,
        "principal": PRINCIPAL,
        "service_auth_settings": _sender(),
        "bridge_host": SITE,
    }
    values.update(overrides)
    return LmsReaderSettings(**values)  # type: ignore[arg-type]


class _Replay:
    def __init__(self) -> None:
        self.seen: set[str] = set()

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        if key in self.seen:
            return False
        self.seen.add(key)
        return True


class Bridge:
    """A mock bridge that verifies every signature the way the bench does."""

    def __init__(self, respond: Callable[[str, dict], httpx.Response]) -> None:
        self._respond = respond
        self._replay = _Replay()
        self.calls: list[tuple[str, dict]] = []
        self.principals: list[object] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        url = urlsplit(str(request.url))
        principal = asyncio.run(
            verify_http_request(
                ServiceAuthRequest("POST", url.scheme, request.headers["host"], url.path, url.query, dict(request.headers), body),
                settings=_receiver(),
                purpose=ServicePurpose.NATIVE_READ,
                expected_site=SITE,
                replay_store=self._replay,
                require_owner_channel=False,
                require_owner=True,
                allow_owner_without_channel=True,
                now=datetime.now(UTC),
            )
        )
        self.principals.append(principal)
        method = url.path.removeprefix(METHOD_PREFIX)
        payload = json.loads(body)
        self.calls.append((method, payload))
        return self._respond(method, payload)


def _reader(bridge: Callable[[httpx.Request], httpx.Response], **overrides: object) -> FrappeLmsReader:
    return FrappeLmsReader(_settings(**overrides), client=httpx.Client(transport=httpx.MockTransport(bridge)))


def _node(kind: str, name: str, parent: str | None = None) -> dict[str, object]:
    doctype = {"course": "LMS Course", "chapter": "Course Chapter", "lesson": "Course Lesson"}[kind]
    return {
        "doctype": doctype,
        "name": name,
        "kind": kind,
        "parent": parent,
        "title": f"عنوان {name}",
        "title_ar": None,
        "sort_order": 0,
        "published": True if kind == "course" else None,
        "modified": MODIFIED,
        "digest": hashlib.sha256(name.encode()).hexdigest(),
        "education_course": None,
        "programs": [],
    }


def _page(items: list[dict[str, object]], next_cursor: str | None) -> dict[str, object]:
    return {"contract_version": "lms-read-v1", "items": items, "next_cursor": next_cursor}


def _ok(message: object) -> httpx.Response:
    return httpx.Response(200, json={"message": message})


BODY = "<p>القلب يضخ الدم</p>"


def _lesson(lesson: str = "lesson-1", **overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "contract_version": "lms-read-v1",
        "lesson": lesson,
        "course": "course-1",
        "chapter": "chapter-1",
        "modified": MODIFIED,
        "body_html": BODY,
        "body_format": "html",
        "body_digest": hashlib.sha256(BODY.encode("utf-8")).hexdigest(),
        "attachments": [
            {
                "file": "file-1",
                "file_name": "slides.pdf",
                "content_type": "application/pdf",
                "size": 10,
                "modified": MODIFIED,
                "digest": None,
            }
        ],
    }
    value.update(overrides)
    return value


# --- signing, purpose and owner -----------------------------------------


def test_every_read_is_signed_native_read_owner_only_by_the_sync_principal() -> None:
    data = b"0123456789"

    def respond(method: str, payload: dict) -> httpx.Response:
        if method == "lms_catalog":
            return _ok(_page([_node("course", "course-1")], None))
        if method == "lms_lesson_content":
            return _ok(_lesson())
        start, length = payload["offset"], payload["length"]
        return httpx.Response(200, content=data[start : start + length], headers={"content-type": "application/octet-stream"})

    bridge = Bridge(respond)
    reader = _reader(bridge)
    pages = list(reader.catalog_pages())
    lesson = reader.lesson_content("lesson-1")
    content = reader.file_bytes("file-1", len(data), digest=hashlib.sha256(data).hexdigest())

    assert [page.items[0].name for page in pages] == ["course-1"]
    assert isinstance(lesson, LmsLessonContent) and lesson.body_html == BODY
    assert content == data
    assert [method for method, _ in bridge.calls] == ["lms_catalog", "lms_lesson_content", "lms_file"]
    assert all(payload["owner_user_id"] == PRINCIPAL for _, payload in bridge.calls)
    for principal in bridge.principals:
        assert principal.purpose is ServicePurpose.NATIVE_READ
        assert principal.owner_user_id == PRINCIPAL
        assert principal.channel_id is None
        assert principal.site == SITE


def test_a_signature_for_one_method_does_not_verify_at_another() -> None:
    captured: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _ok(_page([], None))

    list(_reader(transport).catalog_pages())
    request = captured[0]
    body = request.read()

    def verify(method: str) -> object:
        # A fresh replay store each time, so a nonce refusal can never be
        # the reason the negative case fails.
        return asyncio.run(
            verify_http_request(
                ServiceAuthRequest("POST", "http", SITE, METHOD_PREFIX + method, "", dict(request.headers), body),
                settings=_receiver(),
                purpose=ServicePurpose.NATIVE_READ,
                expected_site=SITE,
                replay_store=_Replay(),
                require_owner_channel=False,
                require_owner=True,
                allow_owner_without_channel=True,
                now=datetime.now(UTC),
            )
        )

    # Positive control: the hand-built request verifies at the signed target,
    # so the refusal below is the @target-uri binding, not a construction slip.
    assert verify("lms_catalog").owner_user_id == PRINCIPAL  # type: ignore[attr-defined]
    with pytest.raises(ServiceAuthError):
        verify("lms_file")


def test_the_method_urls_sit_beside_the_callback_destination() -> None:
    assert lms_method_url(CALLBACK, "lms_file") == "http://raven-bridge:8000/api/method/raven_chat_bridge.lms_read.lms_file"
    with pytest.raises(ValueError):
        lms_method_url("https://raven.example/api/method/raven_chat_bridge.events.other", "lms_file")
    with pytest.raises(ValueError):
        lms_method_url(CALLBACK, "native_history_window")


def test_settings_refuse_an_unsigned_mode_a_bad_principal_and_a_foreign_url() -> None:
    development = ServiceAuthSettings(mode="development", environment="development", authority=None, keys=(), replay_redis_url=None)
    with pytest.raises(ValueError):
        _settings(service_auth_settings=development)
    for principal in ("student@example.com", "lms-sync@service.invalid\n", "", "Lms-sync@service.invalid"):
        with pytest.raises(ValueError):
            _settings(principal=principal)
    with pytest.raises(ValueError):
        _settings(file_url="https://raven.example/api/method/raven_chat_bridge.native_reader.read_native_image")
    with pytest.raises(ValueError):
        _settings(file_url=lms_method_url(CALLBACK, "lms_file") + "?x=1")
    with pytest.raises(ValueError):
        _settings(file_chunk_bytes=MAX_LMS_FILE_CHUNK_BYTES + 1)
    with pytest.raises(ValueError):
        _settings(max_file_bytes=MAX_LMS_FILE_BYTES + 1)
    assert "service_auth_settings" not in repr(_settings())


def test_from_environment_derives_every_url_from_the_callback_and_never_echoes_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAVEN_CHAT_SITE", SITE)
    monkeypatch.setenv("RAVEN_LMS_SYNC_PRINCIPAL", PRINCIPAL)
    for name in (
        "RAVEN_LMS_READ_CONNECT_TIMEOUT_SECONDS",
        "RAVEN_LMS_READ_TIMEOUT_SECONDS",
        "RAVEN_LMS_READ_DEADLINE_SECONDS",
        "RAVEN_LMS_READ_MAX_RESPONSE_BYTES",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = LmsReaderSettings.from_environment(service_auth_settings=_sender(), delivery_settings=_delivery())
    assert settings.catalog_url == "http://raven-bridge:8000/api/method/raven_chat_bridge.lms_read.lms_catalog"
    assert settings.lesson_content_url.endswith("raven_chat_bridge.lms_read.lms_lesson_content")
    assert settings.file_url.endswith("raven_chat_bridge.lms_read.lms_file")
    assert settings.bridge_host == SITE and settings.principal == PRINCIPAL
    assert settings.max_json_response_bytes == DEFAULT_MAX_JSON_RESPONSE_BYTES
    assert settings.max_file_bytes <= MAX_LMS_FILE_BYTES

    monkeypatch.setenv("RAVEN_LMS_SYNC_PRINCIPAL", "secret-student@example.com")
    with pytest.raises(RuntimeError) as refused:
        LmsReaderSettings.from_environment(service_auth_settings=_sender(), delivery_settings=_delivery())
    assert "secret-student" not in str(refused.value)

    monkeypatch.setenv("RAVEN_LMS_SYNC_PRINCIPAL", PRINCIPAL)
    monkeypatch.setenv("RAVEN_LMS_READ_TIMEOUT_SECONDS", "0")
    with pytest.raises(RuntimeError):
        LmsReaderSettings.from_environment(service_auth_settings=_sender(), delivery_settings=_delivery())
    monkeypatch.delenv("RAVEN_LMS_READ_TIMEOUT_SECONDS")
    monkeypatch.setenv("RAVEN_LMS_READ_MAX_RESPONSE_BYTES", str(1024))
    with pytest.raises(RuntimeError):
        LmsReaderSettings.from_environment(service_auth_settings=_sender(), delivery_settings=_delivery())
    monkeypatch.delenv("RAVEN_LMS_READ_MAX_RESPONSE_BYTES")
    development = ServiceAuthSettings(mode="development", environment="development", authority=None, keys=(), replay_redis_url=None)
    with pytest.raises(RuntimeError):
        LmsReaderSettings.from_environment(service_auth_settings=development, delivery_settings=_delivery())


def test_from_environment_refuses_an_empty_site(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAVEN_CHAT_SITE", "   ")
    monkeypatch.setenv("RAVEN_LMS_SYNC_PRINCIPAL", PRINCIPAL)
    with pytest.raises(RuntimeError) as refused:
        LmsReaderSettings.from_environment(service_auth_settings=_sender(), delivery_settings=_delivery())
    assert "RAVEN_CHAT_SITE" in str(refused.value)


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("RAVEN_BRIDGE_CALLBACK_URL", "ftp://secret-host.example/api/method/raven_chat_bridge.events.deliver_job_result"),
        ("RAVEN_BRIDGE_CALLBACK_TOKEN", "short-secret-token"),
        ("RAVEN_BRIDGE_CALLBACK_HOST", "secret-host.example/path"),
    ],
)
def test_from_environment_turns_a_bad_bridge_destination_into_a_runtime_error_naming_the_variable(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    monkeypatch.setenv("RAVEN_CHAT_SITE", SITE)
    monkeypatch.setenv("RAVEN_LMS_SYNC_PRINCIPAL", PRINCIPAL)
    monkeypatch.setenv("RAVEN_BRIDGE_CALLBACK_URL", CALLBACK)
    monkeypatch.setenv("RAVEN_BRIDGE_CALLBACK_TOKEN", "t" * 32)
    monkeypatch.delenv("RAVEN_BRIDGE_CALLBACK_HOST", raising=False)
    monkeypatch.setenv(variable, value)
    with pytest.raises(RuntimeError) as refused:
        LmsReaderSettings.from_environment(service_auth_settings=_sender())
    assert not isinstance(refused.value, ValueError)
    assert variable in str(refused.value)
    assert "secret" not in str(refused.value)


# --- signing configuration ----------------------------------------------


def _production_sender() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="production",
        authority="api.internal:8080",
        keys=(KEY,),
        replay_redis_url="redis://replay:6379/0",
    )


def test_a_signing_configuration_the_signer_refuses_fails_at_construction() -> None:
    # Plain HTTP outside the isolated stack, and a Host override production
    # does not allow: both permanent, so they fail when the reader is built.
    with pytest.raises(ValueError):
        _settings(service_auth_settings=_production_sender())
    https = {
        "catalog_url": lms_method_url(CALLBACK.replace("http://raven-bridge:8000", "https://bridge.example"), "lms_catalog"),
        "lesson_content_url": lms_method_url(
            CALLBACK.replace("http://raven-bridge:8000", "https://bridge.example"), "lms_lesson_content"
        ),
        "file_url": lms_method_url(CALLBACK.replace("http://raven-bridge:8000", "https://bridge.example"), "lms_file"),
    }
    with pytest.raises(ValueError):
        _settings(service_auth_settings=_production_sender(), bridge_host="other.example", **https)
    assert _settings(service_auth_settings=_production_sender(), bridge_host=None, **https).site == SITE


def test_a_signing_refusal_that_retrying_cannot_fix_is_rejected_as_misconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    import scr.integrations.lms_reader as module
    from scr.shared.service_auth import ServiceAuthConfigurationError

    bridge = Bridge(lambda method, payload: _ok(_lesson()))
    reader = _reader(bridge)

    def refuse(*args: object, **kwargs: object) -> dict[str, str]:
        raise ServiceAuthConfigurationError("insecure service transport is not allowed")

    monkeypatch.setattr(module, "sign_service_request", refuse)
    with pytest.raises(LmsReaderRejected) as refused:
        reader.lesson_content("lesson-1")
    assert refused.value.code == "misconfigured"
    assert bridge.calls == []


def test_a_missing_signing_key_is_a_transient_signing_outage_and_sends_nothing() -> None:
    # The keyring is reloadable (a rotation can fix it), so this is not
    # ``misconfigured``: construction accepts it and each call is unavailable.
    other_site_key = ServiceKey("api-reader-b", ServicePurpose.NATIVE_READ, "other.localhost", b"o" * 32)
    no_key = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(other_site_key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    bridge = Bridge(lambda method, payload: _ok(_lesson()))
    with pytest.raises(LmsReaderUnavailable) as unavailable:
        _reader(bridge, service_auth_settings=no_key).lesson_content("lesson-1")
    assert unavailable.value.code == "signing"
    assert bridge.calls == []


# --- redirects and encodings --------------------------------------------


def test_an_injected_client_that_follows_redirects_is_refused() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: _ok(_page([], None))), follow_redirects=True)
    with pytest.raises(ValueError):
        FrappeLmsReader(_settings(), client=client)
    client.close()


def test_a_redirect_is_never_followed_even_if_the_client_is_switched_to_follow_after_construction() -> None:
    seen: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if len(seen) == 1:
            return httpx.Response(308, headers={"location": "https://elsewhere.example/steal"})
        return _ok(_page([], None))

    client = httpx.Client(transport=httpx.MockTransport(transport))
    reader = FrappeLmsReader(_settings(), client=client)
    client.follow_redirects = True
    with pytest.raises(LmsReaderRejected) as refused:
        list(reader.catalog_pages())
    assert refused.value.code == "unexpected_status"
    assert seen == [lms_method_url(CALLBACK, "lms_catalog")]


def test_every_request_asks_for_an_identity_encoding() -> None:
    seen: list[str | None] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("accept-encoding"))
        return _ok(_page([], None))

    list(_reader(transport).catalog_pages())
    assert seen == ["identity"]


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br", "GZIP"])
def test_an_encoded_answer_is_refused_before_it_is_expanded(encoding: str) -> None:
    import gzip
    import zlib

    # A small compressed body that would expand far past the cap.
    expanded = b'{"message":' + b" " * (4 * 1024 * 1024) + b"{}}"
    compressed = zlib.compress(expanded) if encoding == "deflate" else gzip.compress(expanded)
    assert len(compressed) < 64 * 1024
    reads = []

    class TrackedStream(httpx.SyncByteStream):
        def __iter__(self):
            reads.append(True)
            yield compressed

    def respond(method: str, payload: dict) -> httpx.Response:
        return httpx.Response(200, stream=TrackedStream(), headers={"content-encoding": encoding})

    with pytest.raises(LmsReaderRejected) as refused:
        list(_reader(Bridge(respond), max_json_response_bytes=1024).catalog_pages())
    assert refused.value.code == "invalid_response"
    assert not reads


def test_an_encoded_file_range_is_refused() -> None:
    import gzip

    data = b"0123456789"

    def respond(method: str, payload: dict) -> httpx.Response:
        return httpx.Response(
            200,
            content=gzip.compress(data),
            headers={"content-type": "application/octet-stream", "content-encoding": "gzip"},
        )

    with pytest.raises(LmsReaderRejected) as refused:
        _reader(Bridge(respond)).file_bytes("file-1", len(data), digest=hashlib.sha256(b"0123456789").hexdigest())
    assert refused.value.code == "invalid_response"


# --- pagination ---------------------------------------------------------


def test_the_catalogue_follows_next_cursor_until_it_is_null() -> None:
    pages = {
        None: _page([_node("course", "course-1"), _node("chapter", "chapter-1", "course-1")], "c1"),
        "c1": _page([_node("lesson", "lesson-1", "chapter-1")], "c2"),
        "c2": _page([_node("lesson", "lesson-2", "chapter-1")], None),
    }
    bridge = Bridge(lambda method, payload: _ok(pages[payload["cursor"]]))
    result = list(_reader(bridge).catalog_pages())

    assert all(isinstance(page, LmsCatalogPage) for page in result)
    assert [item.name for page in result for item in page.items] == ["course-1", "chapter-1", "lesson-1", "lesson-2"]
    assert [payload["cursor"] for _, payload in bridge.calls] == [None, "c1", "c2"]


@pytest.mark.parametrize(
    "pages",
    [
        {None: _page([_node("course", "a")], "c1"), "c1": _page([_node("course", "b")], "c1")},
        {None: _page([_node("course", "a")], "c1"), "c1": _page([_node("course", "b")], "c2"), "c2": _page([_node("course", "c")], "c1")},
    ],
    ids=["same-cursor", "cursor-cycle"],
)
def test_a_cursor_that_does_not_advance_raises_instead_of_stopping(pages: dict) -> None:
    bridge = Bridge(lambda method, payload: _ok(pages[payload["cursor"]]))
    seen: list[LmsCatalogPage] = []
    with pytest.raises(LmsReaderRejected) as refused:
        for page in _reader(bridge).catalog_pages():
            seen.append(page)
    assert refused.value.code == "cursor_not_advancing"
    assert len(bridge.calls) == len(pages)


def test_the_catalogue_stops_after_its_page_cap() -> None:
    counter = iter(range(10_000))

    def respond(method: str, payload: dict) -> httpx.Response:
        index = next(counter)
        return _ok(_page([_node("course", f"course-{index}")], f"cursor-{index}"))

    bridge = Bridge(respond)
    with pytest.raises(LmsReaderRejected) as refused:
        list(_reader(bridge, max_catalog_pages=3).catalog_pages())
    assert refused.value.code == "too_many_pages"
    assert len(bridge.calls) == 3


def test_an_empty_page_with_a_cursor_is_refused_by_the_contract() -> None:
    bridge = Bridge(lambda method, payload: _ok(_page([], "c1")))
    with pytest.raises(LmsReaderRejected) as refused:
        list(_reader(bridge).catalog_pages())
    assert refused.value.code == "invalid_response"


# --- response validation ------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        lambda: _ok({**_page([_node("course", "a")], None), "extra": 1}),
        lambda: _ok(_page([{**_node("course", "a"), "body": "x"}], None)),
        lambda: httpx.Response(200, json={"message": _page([], None), "exc": "Traceback"}),
        lambda: httpx.Response(200, json=_page([], None)),
        lambda: httpx.Response(200, content=b'{"message": {"contract_version": "lms-read-v1", "items": [], "next_cursor": null}, "message": {"contract_version": "lms-read-v1", "items": [], "next_cursor": null}}'),
        lambda: httpx.Response(200, content=b"not json"),
        lambda: httpx.Response(200, content=b"\xff\xfe"),
        lambda: _ok(_page([{**_node("course", "a"), "modified": "2026-10-12T09:00:00"}], None)),
    ],
    ids=["extra-page-field", "extra-node-field", "frappe-extra-key", "unwrapped", "duplicate-key", "not-json", "not-utf8", "naive-time"],
)
def test_an_answer_outside_the_contract_is_refused_without_quoting_it(response: Callable[[], httpx.Response]) -> None:
    bridge = Bridge(lambda method, payload: response())
    with pytest.raises(LmsReaderRejected) as refused:
        list(_reader(bridge).catalog_pages())
    assert refused.value.code == "invalid_response"
    assert "Traceback" not in str(refused.value) and "body" not in str(refused.value)


def test_a_lesson_answer_with_an_extra_field_or_a_wrong_digest_or_another_lesson_is_refused() -> None:
    for answer in (
        {**_lesson(), "teacher_notes": "x"},
        _lesson(body_digest="0" * 64),
        _lesson(lesson="lesson-2"),
        _lesson(attachments=[{**_lesson()["attachments"][0], "url": "/private/files/slides.pdf"}]),  # type: ignore[index]
    ):
        bridge = Bridge(lambda method, payload, answer=answer: _ok(answer))
        with pytest.raises(LmsReaderRejected) as refused:
            _reader(bridge).lesson_content("lesson-1")
        assert refused.value.code == "invalid_response"
        assert BODY not in str(refused.value)


@pytest.mark.parametrize(
    ("status", "error", "code"),
    [
        (401, LmsReaderRejected, "denied"),
        (403, LmsReaderRejected, "denied"),
        (404, LmsReaderRejected, "denied"),
        (308, LmsReaderRejected, "unexpected_status"),
        (400, LmsReaderRejected, "unexpected_status"),
        (429, LmsReaderUnavailable, "busy"),
        (503, LmsReaderUnavailable, "busy"),
    ],
)
def test_statuses_map_to_the_two_fixed_errors(status: int, error: type[Exception], code: str) -> None:
    bridge = Bridge(lambda method, payload: httpx.Response(status, text="Traceback: secret lesson text", headers={"Retry-After": "7"}))
    with pytest.raises(error) as raised:
        _reader(bridge).lesson_content("lesson-1")
    assert raised.value.code == code  # type: ignore[attr-defined]
    assert "secret" not in str(raised.value)
    if error is LmsReaderUnavailable:
        assert raised.value.retry_after_seconds == 7  # type: ignore[attr-defined]


def test_a_lesson_name_outside_the_contract_is_refused_before_any_call() -> None:
    bridge = Bridge(lambda method, payload: _ok(_lesson()))
    for lesson in ("lesson-1\n", " lesson-1", "", "x" * 141):
        with pytest.raises(LmsReaderRejected) as refused:
            _reader(bridge).lesson_content(lesson)
        assert refused.value.code == "invalid_request"
    assert bridge.calls == []


# --- size limits --------------------------------------------------------


def test_a_json_answer_past_the_cap_is_abandoned() -> None:
    big = _page([_node("course", f"course-{index}") for index in range(50)], None)
    bridge = Bridge(lambda method, payload: _ok(big))
    with pytest.raises(LmsReaderRejected) as refused:
        list(_reader(bridge, max_json_response_bytes=2048).catalog_pages())
    assert refused.value.code == "response_too_large"


def test_a_streamed_json_answer_past_the_cap_is_abandoned_without_a_content_length() -> None:
    def respond(method: str, payload: dict) -> httpx.Response:
        return httpx.Response(200, content=iter([b'{"message":', b" " * 4096, b"{}}"]))

    with pytest.raises(LmsReaderRejected) as refused:
        list(_reader(Bridge(respond), max_json_response_bytes=1024).catalog_pages())
    assert refused.value.code == "response_too_large"


def test_a_declared_length_past_the_cap_is_refused_before_the_body_is_read() -> None:
    octet = {"content-type": "application/octet-stream"}
    bridge = Bridge(lambda method, payload: httpx.Response(200, content=b"0123456789", headers={**octet, "Content-Length": "99999999"}))
    with pytest.raises(LmsReaderRejected) as refused:
        _reader(bridge).file_bytes("file-1", 10, digest=hashlib.sha256(b"0123456789").hexdigest())
    assert refused.value.code == "response_too_large"
    bridge = Bridge(lambda method, payload: httpx.Response(200, content=b"0123456789", headers={**octet, "Content-Length": "ten"}))
    with pytest.raises(LmsReaderRejected) as refused:
        _reader(bridge).file_bytes("file-1", 10, digest=hashlib.sha256(b"0123456789").hexdigest())
    assert refused.value.code == "invalid_response"


def test_a_short_range_followed_by_a_long_one_is_refused_even_when_the_total_matches() -> None:
    data = b"0123456789"

    def mutate(start: int, chunk: bytes) -> bytes:
        return chunk[:-1] if start == 0 else chunk + b"!"

    with pytest.raises(LmsReaderRejected) as refused:
        _reader(_file_bridge(data, mutate=mutate), file_chunk_bytes=5).file_bytes("file-1", 10, digest=hashlib.sha256(b"0123456789").hexdigest())
    assert refused.value.code == "file_size_mismatch"


def test_a_file_larger_than_the_cap_is_refused_before_any_call() -> None:
    bridge = Bridge(lambda method, payload: httpx.Response(200, content=b"x"))
    for size, code in ((MAX_LMS_FILE_BYTES + 1, "file_too_large"), (101, "file_too_large"), (0, "invalid_request"), (True, "invalid_request")):
        with pytest.raises(LmsReaderRejected) as refused:
            _reader(bridge, max_file_bytes=100).file_bytes("file-1", size, digest=hashlib.sha256(b"0123456789").hexdigest())  # type: ignore[arg-type]
        assert refused.value.code == code
    with pytest.raises(LmsReaderRejected) as refused:
        _reader(bridge).file_bytes("file-1", 10, digest="ABC")
    assert refused.value.code == "invalid_request"
    assert bridge.calls == []


def test_the_default_file_cap_is_the_smaller_of_the_contract_and_the_upload_limit() -> None:
    from scr.helper import MAX_UPLOAD_BYTES

    assert _settings().max_file_bytes == min(MAX_LMS_FILE_BYTES, MAX_UPLOAD_BYTES)
    assert _settings().file_chunk_bytes == MAX_LMS_FILE_CHUNK_BYTES


# --- byte ranges and digest ---------------------------------------------


def _file_bridge(data: bytes, *, mutate: Callable[[int, bytes], bytes] | None = None) -> Bridge:
    def respond(method: str, payload: dict) -> httpx.Response:
        assert method == "lms_file"
        start, length = payload["offset"], payload["length"]
        chunk = data[start : start + length]
        if mutate is not None:
            chunk = mutate(start, chunk)
        return httpx.Response(200, content=chunk, headers={"content-type": "application/octet-stream"})

    return Bridge(respond)


def test_byte_ranges_are_requested_in_order_and_reassembled_exactly() -> None:
    data = bytes(range(256)) * 4 + b"tail"
    bridge = _file_bridge(data)
    content = _reader(bridge, file_chunk_bytes=100).file_bytes("file-1", len(data), digest=hashlib.sha256(data).hexdigest())

    assert content == data
    ranges = [(payload["offset"], payload["length"]) for _, payload in bridge.calls]
    assert ranges[0] == (0, 100) and ranges[-1] == (1000, 28)
    assert all(length <= 100 for _, length in ranges)
    assert [offset for offset, _ in ranges] == list(range(0, len(data), 100))
    assert all(payload["file"] == "file-1" for _, payload in bridge.calls)


def test_a_wrong_digest_is_refused() -> None:
    data = b"lecture slides"
    with pytest.raises(LmsReaderRejected) as refused:
        _reader(_file_bridge(data)).file_bytes("file-1", len(data), digest=hashlib.sha256(b"other").hexdigest())
    assert refused.value.code == "file_digest_mismatch"


def test_a_digest_bound_transfer_retains_length_checks() -> None:
    data = b"0123456789"
    assert _reader(_file_bridge(data), file_chunk_bytes=4).file_bytes("file-1", 10, digest=hashlib.sha256(b"0123456789").hexdigest()) == data


@pytest.mark.parametrize(
    "mutate",
    [lambda start, chunk: chunk[:-1], lambda start, chunk: chunk + b"!", lambda start, chunk: chunk if start == 0 else b""],
    ids=["short", "long", "empty"],
)
def test_a_range_of_the_wrong_length_is_refused(mutate: Callable[[int, bytes], bytes]) -> None:
    data = b"0123456789"
    with pytest.raises(LmsReaderRejected) as refused:
        _reader(_file_bridge(data, mutate=mutate), file_chunk_bytes=4).file_bytes("file-1", 10, digest=hashlib.sha256(b"0123456789").hexdigest())
    assert refused.value.code in {"file_size_mismatch", "response_too_large"}


def test_a_file_that_is_shorter_than_its_listing_is_refused() -> None:
    data = b"01234"
    with pytest.raises(LmsReaderRejected) as refused:
        _reader(_file_bridge(data), file_chunk_bytes=4).file_bytes("file-1", 10, digest=hashlib.sha256(b"0123456789").hexdigest())
    assert refused.value.code == "file_size_mismatch"


@pytest.mark.parametrize(
    "content_type",
    [None, "text/html; charset=utf-8", "text/plain", "application/octet-streamx", "application/pdf"],
)
def test_a_file_range_that_is_not_an_octet_stream_is_refused_even_at_the_right_length(content_type: str | None) -> None:
    page = b"<html>login</html>"
    headers = {} if content_type is None else {"content-type": content_type}
    bridge = Bridge(lambda method, payload: httpx.Response(200, content=page, headers=headers))
    with pytest.raises(LmsReaderRejected) as refused:
        _reader(bridge).file_bytes("file-1", len(page), digest=hashlib.sha256(b"0123456789").hexdigest())
    assert refused.value.code == "invalid_response"


def test_an_octet_stream_with_parameters_is_accepted() -> None:
    data = b"0123456789"
    bridge = Bridge(
        lambda method, payload: httpx.Response(
            200, content=data, headers={"content-type": "Application/Octet-Stream; name=x"}
        )
    )
    assert _reader(bridge).file_bytes("file-1", len(data), digest=hashlib.sha256(b"0123456789").hexdigest()) == data


def test_a_json_answer_to_a_file_range_is_refused() -> None:
    bridge = Bridge(lambda method, payload: httpx.Response(200, content=b'{"a":1}'.ljust(10), headers={"content-type": "application/json"}))
    with pytest.raises(LmsReaderRejected) as refused:
        _reader(bridge).file_bytes("file-1", 10, digest=hashlib.sha256(b"0123456789").hexdigest())
    assert refused.value.code == "invalid_response"


# --- timeouts and transport ---------------------------------------------


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (httpx.ConnectTimeout("connect"), "timeout"),
        (httpx.ReadTimeout("read"), "timeout"),
        (httpx.ConnectError("refused"), "transport"),
    ],
)
def test_transport_failures_are_unavailable(raised: Exception, code: str) -> None:
    def transport(request: httpx.Request) -> httpx.Response:
        raise raised

    with pytest.raises(LmsReaderUnavailable) as unavailable:
        _reader(transport).lesson_content("lesson-1")
    assert unavailable.value.code == code


def test_the_configured_timeouts_reach_the_request() -> None:
    seen: list[dict] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return _ok(_page([], None))

    list(_reader(transport, connect_timeout_seconds=2.5, request_timeout_seconds=7.0, request_deadline_seconds=8.0).catalog_pages())
    assert seen[0]["connect"] == 2.5 and seen[0]["read"] == 7.0


def test_a_trickling_answer_past_the_deadline_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import scr.integrations.lms_reader as module

    clock = iter([0.0, 0.0, 50.0, 100.0, 200.0, 400.0])
    monkeypatch.setattr(module, "monotonic", lambda: next(clock))

    def respond(method: str, payload: dict) -> httpx.Response:
        return httpx.Response(200, content=iter([b"0123", b"4567", b"89"]), headers={"content-type": "application/octet-stream"})

    with pytest.raises(LmsReaderUnavailable) as unavailable:
        _reader(Bridge(respond), request_timeout_seconds=30.0, request_deadline_seconds=60.0).file_bytes("file-1", 10, digest=hashlib.sha256(b"0123456789").hexdigest())
    assert unavailable.value.code == "timeout"


def test_settings_refuse_a_deadline_shorter_than_the_read_timeout() -> None:
    with pytest.raises(ValueError):
        _settings(request_timeout_seconds=30.0, request_deadline_seconds=10.0)


# --- the library port ---------------------------------------------------


def test_the_reader_satisfies_the_library_port() -> None:
    reader = _reader(lambda request: _ok(_page([], None)))
    assert isinstance(reader, LmsContentReader)
    reader.close()


def test_missing_digest_requires_a_manifest_before_any_byte_request() -> None:
    bridge = _file_bridge(b"0123456789")
    with pytest.raises(LmsReaderUnavailable) as error:
        _reader(bridge).file_bytes("file-1", 10)
    assert error.value.code == "file_digest_unavailable" and bridge.calls == []


def test_missing_digest_refresh_prioritizes_exact_attachment_before_transfer() -> None:
    data = b"0123456789"
    digest = hashlib.sha256(data).hexdigest()
    def respond(method, payload):
        if method == "lms_lesson_content":
            lesson = _lesson()
            if payload.get("digest_file") == "file-1":
                lesson["attachments"][0]["digest"] = digest
            return _ok(lesson)
        assert payload["expected_digest"] == digest and payload["expected_size"] == len(data)
        return httpx.Response(200, content=data[payload["offset"]:payload["offset"] + payload["length"]], headers={"content-type": "application/octet-stream"})
    bridge = Bridge(respond)
    reader = _reader(bridge, file_chunk_bytes=4)
    reader.lesson_content("lesson-1")
    assert reader.file_bytes("file-1", len(data)) == data
    assert [method for method, _ in bridge.calls] == ["lms_lesson_content", "lms_lesson_content", "lms_file", "lms_file", "lms_file"]
    assert bridge.calls[1][1]["digest_file"] == "file-1"


def test_a_file_rewritten_at_the_same_size_between_chunks_is_never_accepted() -> None:
    original = b"0123456789"
    changed = b"abcdefghij"
    bridge = _file_bridge(original, mutate=lambda offset, chunk: chunk if offset == 0 else changed[offset:offset + len(chunk)])
    with pytest.raises(LmsReaderRejected) as error:
        _reader(bridge, file_chunk_bytes=4).file_bytes("file-1", 10, digest=hashlib.sha256(original).hexdigest())
    assert error.value.code == "file_digest_mismatch"
