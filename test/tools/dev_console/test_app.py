"""The console relays signed requests the API's *real* gate accepts, and nothing else.

Every relay test runs the console and the verifier in process over
``httpx.ASGITransport`` (no socket): browser -> console -> SignedServiceAuthMiddleware
-> echo route.  An accepted request is therefore proof that the envelope the
console minted verifies with the server's own code.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any

import httpx
import pytest

from scr.shared.service_auth import ServicePurpose
from test.tools.dev_console._support import secret_forms, verifier_app, write_bridge_keyrings
from tools.dev_console.app import annotate_openapi, create_console_app
from tools.dev_console.config import DEFAULT_API_URL, SITE, ConsoleSettings, identity_by_key
from tools.dev_console.signing import ConsoleSigner

CONSOLE = "http://127.0.0.1:18090"
STUDENT = identity_by_key("student-1")
ADMIN = identity_by_key("library-admin")


def _console(tmp_path, *, skip: tuple[str, ...] = (), upstream_app=None, **seams):
    keyrings = write_bridge_keyrings(tmp_path / "keys", skip=skip)
    settings = ConsoleSettings(keyring_dir=keyrings)
    signer = ConsoleSigner.from_keyring_dir(keyrings, api_authority=settings.api_authority)
    verifier, entered = verifier_app()
    upstream = httpx.ASGITransport(app=upstream_app or verifier)
    return create_console_app(settings, signer=signer, upstream=upstream, **seams), entered


def _send(app, requests: list[dict[str, Any]]) -> list[httpx.Response]:
    async def go() -> list[httpx.Response]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=CONSOLE) as client:
            return [await client.request(**request) for request in requests]

    return asyncio.run(go())


def _as(identity_key: str | None = None, **extra: str) -> dict[str, str]:
    headers = {"X-Dev-Console-Site": SITE}
    if identity_key is not None:
        headers["X-Dev-Console-As"] = identity_key
    headers.update(extra)
    return headers


def _multipart() -> tuple[bytes, str]:
    boundary = "----dev-console-test"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\nملف تجريبي\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"notes.txt\"\r\n"
        "Content-Type: text/plain\r\n\r\nheart failure notes\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


def test_each_purpose_family_is_signed_so_the_real_server_gate_accepts_it(tmp_path) -> None:
    app, entered = _console(tmp_path)
    upload, upload_type = _multipart()
    jobs_body = json.dumps({"owner_user_id": STUDENT.user_id, "channel_id": STUDENT.default_channel}).encode()
    responses = _send(app, [
        {"method": "POST", "url": "/v1/raven/jobs/status", "content": jobs_body,
         "headers": {**_as("student-1"), "content-type": "application/json"}},
        {"method": "GET", "url": "/v1/chats/abc/messages", "params": {"limit": "5", "before": "a b"},
         "headers": _as("student-1")},
        {"method": "POST", "url": "/v1/data/documents", "content": upload,
         "headers": {**_as("student-1"), "content-type": upload_type}},
        {"method": "GET", "url": "/v1/admin/academic-resources/tree", "headers": _as("library-admin")},
        {"method": "POST", "url": "/v1/admin/identity-retirements", "content": b"{}",
         "headers": {**_as("library-admin"), "content-type": "application/json"}},
    ])

    assert [response.status_code for response in responses] == [200] * 5, [r.text for r in responses]
    seen = [(item["path"], item["purpose"], item["owner"], item["channel"]) for item in entered]
    assert seen == [
        ("/v1/raven/jobs/status", "jobs", STUDENT.user_id, STUDENT.default_channel),
        ("/v1/chats/abc/messages", "chat-metadata", STUDENT.user_id, STUDENT.default_channel),
        ("/v1/data/documents", "library", STUDENT.user_id, None),
        ("/v1/admin/academic-resources/tree", "library-admin", ADMIN.user_id, None),
        ("/v1/admin/identity-retirements", "admin", None, None),
    ]
    assert [response.headers["x-dev-console-purpose"] for response in responses] == [
        "jobs", "chat-metadata", "library", "library-admin", "admin",
    ]
    # The exact bytes and the multipart boundary survived the relay.
    assert entered[2]["sha256"] == hashlib.sha256(upload).hexdigest()
    assert entered[2]["content_type"] == upload_type
    assert entered[1]["query"] == "limit=5&before=a+b"


def test_a_signature_the_server_cannot_verify_comes_back_as_the_servers_own_401(tmp_path) -> None:
    """Mutation check of the in-process verifier: a foreign key is refused, not waved through."""

    import base64

    keyrings = write_bridge_keyrings(tmp_path / "keys")
    outbound = keyrings / "bridge-outbound.json"
    records = json.loads(outbound.read_text(encoding="utf-8"))
    for record in records:
        record["secret"] = base64.b64encode(b"f" * 32).decode("ascii")
    outbound.write_text(json.dumps(records), encoding="utf-8")
    settings = ConsoleSettings(keyring_dir=keyrings)
    verifier, entered = verifier_app()
    app = create_console_app(
        settings,
        signer=ConsoleSigner.from_keyring_dir(keyrings, api_authority=settings.api_authority),
        upstream=httpx.ASGITransport(app=verifier),
    )
    (response,) = _send(app, [{"method": "GET", "url": "/v1/chats/abc", "headers": _as("student-1")}])
    assert (response.status_code, response.json()["error"]) == (401, "unauthorized")
    assert entered == []


def test_a_custom_synthetic_user_and_an_explicit_channel_are_signed_as_given(tmp_path) -> None:
    app, entered = _console(tmp_path)
    (response,) = _send(app, [{
        "method": "PATCH", "url": "/v1/chats/abc", "content": b"{}",
        "headers": {**_as(None, **{"X-Dev-Console-User": "dev.tester@example.invalid", "X-Dev-Console-Channel": "abc123"}),
                    "content-type": "application/json"},
    }])
    assert response.status_code == 200
    assert (entered[0]["owner"], entered[0]["channel"]) == ("dev.tester@example.invalid", "abc123")


@pytest.mark.parametrize(
    ("headers", "path", "code"),
    [
        ({}, "/v1/data/my-files", "dev_console_identity_required"),
        ({"X-Dev-Console-As": "student-2"}, "/v1/raven/jobs/status", "dev_console_channel_required"),
        ({"X-Dev-Console-As": "nobody"}, "/v1/data/my-files", "dev_console_unknown_identity"),
        ({"X-Dev-Console-User": "real.student@university.edu"}, "/v1/data/my-files", "dev_console_identity_refused"),
        ({"X-Dev-Console-As": "student-1", "X-Dev-Console-Channel": "Not A Channel"}, "/v1/chats/x", "dev_console_channel_refused"),
    ],
)
def test_a_request_the_identity_cannot_sign_is_refused_before_the_api(tmp_path, headers, path, code) -> None:
    app, entered = _console(tmp_path)
    (response,) = _send(app, [{"method": "GET", "url": path, "headers": {**_as(), **headers}}])
    assert (response.status_code, response.json()["error"]) == (400, code)
    assert entered == []


@pytest.mark.parametrize("site", ["erp.university.edu", "raven.localhost.evil", ""])
def test_a_foreign_site_is_refused_and_nothing_reaches_the_api(tmp_path, site) -> None:
    app, entered = _console(tmp_path)
    (response,) = _send(app, [{
        "method": "GET", "url": "/v1/data/my-files",
        "headers": {"X-Dev-Console-As": "student-1", "X-Dev-Console-Site": site},
    }])
    assert (response.status_code, response.json()["error"]) == (400, "dev_console_site_refused")
    assert entered == []


def test_browser_credentials_and_routing_headers_are_never_relayed(tmp_path) -> None:
    app, entered = _console(tmp_path)
    (response,) = _send(app, [{
        "method": "GET", "url": "/v1/data/my-files",
        "headers": {
            **_as("student-1"),
            "X-Chat-Owner": "attacker@example.invalid",
            "X-Raven-Channel": "attacker",
            "Authorization": "Bearer stolen",
            "Cookie": "sid=stolen",
            "Signature": "forged=:AAAA:",
        },
    }])
    assert response.status_code == 200
    assert entered[0]["owner"] == STUDENT.user_id
    assert "authorization" not in entered[0]["headers"]
    assert "cookie" not in entered[0]["headers"]
    assert not any(name.startswith("x-dev-console") for name in entered[0]["headers"])


def test_every_relayed_request_carries_a_fresh_nonce(tmp_path) -> None:
    app, entered = _console(tmp_path)
    request = {"method": "GET", "url": "/v1/data/my-files", "headers": _as("student-1")}
    responses = _send(app, [request, request, request])
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert len(entered) == 3


def test_an_ungated_health_probe_is_relayed_unsigned(tmp_path) -> None:
    app, entered = _console(tmp_path)
    (response,) = _send(app, [{"method": "GET", "url": "/v1/health/live"}])
    assert response.status_code == 200
    assert response.headers["x-dev-console-purpose"] == "none"
    assert entered[0]["purpose"] is None
    assert "signature" not in entered[0]["headers"]


def test_a_purpose_whose_keyring_is_absent_is_refused_as_unavailable(tmp_path) -> None:
    app, entered = _console(tmp_path, skip=("bridge-admin.json",))
    (response,) = _send(app, [{"method": "POST", "url": "/v1/admin/identity-retirements", "content": b"{}",
                               "headers": {**_as("library-admin"), "content-type": "application/json"}}])
    assert (response.status_code, response.json()["error"]) == (503, "dev_console_signing_unavailable")
    assert entered == []


def test_an_oversized_body_is_refused_before_signing(tmp_path) -> None:
    app, entered = _console(tmp_path)
    (response,) = _send(app, [{"method": "POST", "url": "/v1/raven/jobs", "content": b"x" * 200_000,
                               "headers": {**_as("student-1"), "content-type": "application/json"}}])
    assert (response.status_code, response.json()["error"]) == (413, "dev_console_request_too_large")
    assert entered == []


def test_an_unreachable_api_is_a_fixed_502(tmp_path) -> None:
    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    keyrings = write_bridge_keyrings(tmp_path / "keys")
    settings = ConsoleSettings(keyring_dir=keyrings)
    app = create_console_app(
        settings,
        signer=ConsoleSigner.from_keyring_dir(keyrings, api_authority=settings.api_authority),
        upstream=httpx.MockTransport(refuse),
    )
    (response,) = _send(app, [{"method": "GET", "url": "/v1/data/my-files", "headers": _as("student-1")}])
    assert (response.status_code, response.json()["error"]) == (502, "dev_console_upstream_unavailable")


def test_no_key_appears_in_any_log_or_response(tmp_path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    app, _entered = _console(tmp_path, skip=("bridge-admin.json",))
    upload, upload_type = _multipart()
    responses = _send(app, [
        {"method": "GET", "url": "/v1/data/my-files", "headers": _as("student-1")},
        {"method": "POST", "url": "/v1/data/documents", "content": upload, "headers": {**_as("student-1"), "content-type": upload_type}},
        {"method": "GET", "url": "/v1/data/my-files", "headers": _as()},
        {"method": "GET", "url": "/v1/data/my-files", "headers": _as("student-1", **{"X-Dev-Console-Site": "other.site"})},
        {"method": "POST", "url": "/v1/admin/identity-retirements", "content": b"{}", "headers": _as("library-admin")},
        {"method": "GET", "url": "/dev-console/api/status"},
        {"method": "GET", "url": "/dev-console/api/identities"},
        {"method": "GET", "url": "/openapi.json"},
        {"method": "GET", "url": "/docs"},
    ])
    rendered = caplog.text + "".join(
        response.text + json.dumps(dict(response.headers)) for response in responses
    )
    assert responses[0].status_code == 200
    for form in secret_forms():
        assert form not in rendered


def test_the_status_endpoint_reports_purposes_not_keys(tmp_path) -> None:
    app, _ = _console(tmp_path, skip=("bridge-admin.json",))
    (response,) = _send(app, [{"method": "GET", "url": "/dev-console/api/status"}])
    assert response.json() == {
        "site": SITE,
        "api_url": DEFAULT_API_URL,
        "signing_purposes": ["chat-metadata", "jobs", "library", "library-admin"],
        "qdrant_configured": False,
        "database_configured": False,
        "refused_sources": [],
    }


def test_the_identities_offered_are_all_synthetic_on_the_local_site(tmp_path) -> None:
    app, _ = _console(tmp_path)
    (response,) = _send(app, [{"method": "GET", "url": "/dev-console/api/identities"}])
    payload = response.json()
    assert payload["site"] == SITE
    assert {item["role"] for item in payload["identities"]} == {"student", "library-admin"}
    assert all(item["user_id"].endswith("@example.invalid") for item in payload["identities"])


def test_swagger_is_served_with_the_identity_bar_and_points_at_the_console_spec(tmp_path) -> None:
    app, _ = _console(tmp_path)
    (docs, root) = _send(app, [{"method": "GET", "url": "/docs"}, {"method": "GET", "url": "/"}])
    assert docs.status_code == 200
    assert 'url: "/openapi.json"' in docs.text
    assert "X-Dev-Console-As" in docs.text and "requestInterceptor" in docs.text
    assert root.status_code == 307 and root.headers["location"] == "/docs"


def test_the_served_openapi_is_the_apis_own_document_annotated_with_purposes(tmp_path) -> None:
    upstream_spec = {
        "openapi": "3.1.0",
        "info": {"title": "Raven", "version": "1"},
        "servers": [{"url": "http://rag-chat-api:8080"}],
        "paths": {
            "/v1/data/my-files": {"get": {"parameters": []}},
            "/v1/chats/{chat_id}": {"get": {"parameters": [
                {"name": "chat_id", "in": "path"},
                {"name": "X-Chat-Owner", "in": "header"},
                {"name": "X-Raven-Channel", "in": "header"},
            ]}},
            "/v1/health/live": {"get": {}},
        },
    }

    def api(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/openapi.json"
        assert "signature" not in request.headers
        return httpx.Response(200, json=upstream_spec)

    keyrings = write_bridge_keyrings(tmp_path / "keys")
    settings = ConsoleSettings(keyring_dir=keyrings)
    app = create_console_app(
        settings,
        signer=ConsoleSigner.from_keyring_dir(keyrings, api_authority=settings.api_authority),
        upstream=httpx.MockTransport(api),
    )
    (response,) = _send(app, [{"method": "GET", "url": "/openapi.json"}])
    spec = response.json()
    assert "servers" not in spec
    assert spec["paths"]["/v1/data/my-files"]["get"]["x-dev-console-purpose"] == "library"
    assert spec["paths"]["/v1/chats/{chat_id}"]["get"]["x-dev-console-purpose"] == "chat-metadata"
    assert spec["paths"]["/v1/health/live"]["get"]["x-dev-console-purpose"] is None
    assert [p["name"] for p in spec["paths"]["/v1/chats/{chat_id}"]["get"]["parameters"]] == ["chat_id"]
    assert {"/dev-console/api/chunks", "/dev-console/api/versions", "/dev-console/api/identities"} <= set(spec["paths"])


def test_an_unavailable_api_still_serves_the_console_document(tmp_path) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    keyrings = write_bridge_keyrings(tmp_path / "keys")
    settings = ConsoleSettings(keyring_dir=keyrings)
    app = create_console_app(
        settings,
        signer=ConsoleSigner.from_keyring_dir(keyrings, api_authority=settings.api_authority),
        upstream=httpx.MockTransport(down),
    )
    (response,) = _send(app, [{"method": "GET", "url": "/openapi.json"}])
    assert response.status_code == 200
    assert "/dev-console/api/chunks" in response.json()["paths"]


def test_annotate_openapi_never_mutates_the_upstream_document() -> None:
    upstream = {"info": {}, "paths": {"/v1/data/my-files": {"get": {}}}}
    annotate_openapi(upstream, {"paths": {}})
    assert upstream == {"info": {}, "paths": {"/v1/data/my-files": {"get": {}}}}


def test_chunks_requires_exactly_one_selector_and_reports_unconfigured_sources(tmp_path) -> None:
    app, _ = _console(tmp_path)
    none, both, one = _send(app, [
        {"method": "GET", "url": "/dev-console/api/chunks"},
        {"method": "GET", "url": "/dev-console/api/chunks", "params": {
            "version_id": "00000000-0000-0000-0000-000000000001", "resource_id": "00000000-0000-0000-0000-000000000002"}},
        {"method": "GET", "url": "/dev-console/api/chunks", "params": {"version_id": "00000000-0000-0000-0000-000000000001"}},
    ])
    assert none.status_code == both.status_code == 422
    assert one.json()["qdrant"] == {"available": False, "error": "dev_console_qdrant_not_configured"}
    assert one.json()["database"] == {"available": False, "error": "dev_console_database_not_configured"}


def test_versions_without_a_database_is_a_fixed_503(tmp_path) -> None:
    app, _ = _console(tmp_path)
    (response,) = _send(app, [{"method": "GET", "url": "/dev-console/api/versions"}])
    assert (response.status_code, response.json()["error"]) == (503, "dev_console_database_not_configured")


def test_purpose_label_comes_from_the_gate_for_every_signed_family(tmp_path) -> None:
    """The response header names the purpose; a purpose the gate does not know is impossible."""

    app, _ = _console(tmp_path)
    responses = _send(app, [
        {"method": "GET", "url": "/v1/processes/123", "headers": _as("student-1")},
        {"method": "POST", "url": "/v1/admin/identity-retirements", "content": b"{}", "headers": _as("library-admin")},
    ])
    assert [r.headers["x-dev-console-purpose"] for r in responses] == [
        ServicePurpose.LIBRARY.value, ServicePurpose.ADMIN.value,
    ]


def test_a_non_local_chunk_source_is_reported_and_never_contacted(tmp_path) -> None:
    keyrings = write_bridge_keyrings(tmp_path / "keys")
    settings = ConsoleSettings.from_environment({
        "RAVEN_DEV_CONSOLE_KEYRING_DIR": str(keyrings),
        "RAVEN_DEV_CONSOLE_QDRANT_URL": "http://qdrant.university.edu:6333",
        "RAVEN_DEV_CONSOLE_DATABASE_URL": "mysql+pymysql://u:hunter2@db.university.edu/erp",
    })
    verifier, _ = verifier_app()
    app = create_console_app(
        settings,
        signer=ConsoleSigner.from_keyring_dir(keyrings, api_authority=settings.api_authority),
        upstream=httpx.ASGITransport(app=verifier),
    )
    chunks, status, signed = _send(app, [
        {"method": "GET", "url": "/dev-console/api/chunks", "params": {"version_id": "00000000-0000-0000-0000-000000000001"}},
        {"method": "GET", "url": "/dev-console/api/status"},
        {"method": "GET", "url": "/v1/data/my-files", "headers": _as("student-1")},
    ])
    assert chunks.json()["qdrant"] == {"available": False, "error": "dev_console_qdrant_not_local"}
    assert chunks.json()["database"] == {"available": False, "error": "dev_console_database_not_local"}
    assert status.json()["refused_sources"] == ["qdrant", "database"]
    assert signed.status_code == 200
    assert "university" not in chunks.text + status.text and "hunter2" not in chunks.text + status.text


def test_the_lifespan_closes_what_the_console_opened(tmp_path, caplog) -> None:
    caplog.set_level(logging.INFO, logger="raven.dev_console")
    app, _ = _console(tmp_path)
    state = app.state.dev_console

    async def run() -> None:
        async with app.router.lifespan_context(app):
            assert not state.client.is_closed

    asyncio.run(run())
    assert state.client.is_closed
    assert "dev console ready: 5 signing purposes loaded for raven.localhost" in caplog.text
