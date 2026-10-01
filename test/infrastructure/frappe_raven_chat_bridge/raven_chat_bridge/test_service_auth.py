"""Bridge adapter tests for the canonical RFC 9421 service-auth contract."""

from __future__ import annotations

import base64
import importlib
import json
import os
from pathlib import Path
import sys
import types

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


class _Request:
    method = "POST"
    is_secure = False
    path = "/api/method/raven_chat_bridge.native_reader.resolve_native_source"
    query_string = b""

    def __init__(self) -> None:
        self.headers = {"Host": "raven.localhost", "Content-Type": "application/json"}

    def get_data(self, *, cache: bool) -> bytes:
        assert cache
        return b'{"owner_user_id":"\xd8\xb9\xd9\x84\xd9\x8a"}'


def _adapter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {
        "raven_service_auth_mode": "signed",
        "raven_service_auth_environment": "isolated",
        "raven_service_auth_api_authority": "rag-chat-api:8080",
        "raven_service_auth_bridge_authority": "raven.localhost",
        "raven_service_auth_replay_redis_url": "redis://replay:6379/0",
        "raven_service_auth_allow_insecure_same_host_http": True,
        "raven_service_auth_outbound_keyring_file": str(tmp_path / "outbound.json"),
        "raven_service_auth_result_keyring_file": str(tmp_path / "result.json"),
        "raven_service_auth_read_keyring_file": str(tmp_path / "read.json"),
        "raven_service_auth_stream_keyring_file": str(tmp_path / "stream.json"),
    }
    frappe.local = types.SimpleNamespace(site="raven.localhost")
    frappe.request = _Request()
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    return importlib.import_module("raven_chat_bridge.service_auth")


def _keyring(path: Path, *, purpose: str, site: str = "raven.localhost") -> None:
    payload = [{
        "key_id": f"{purpose}-key", "purpose": purpose, "site": site,
        "secret": base64.b64encode(b"x" * 32).decode("ascii"), "status": "active", "not_after": None,
    }]
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)


def test_signed_outbound_uses_exact_unicode_bytes_and_hides_replay_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    _keyring(tmp_path / "outbound.json", purpose="jobs")
    body = adapter.json_bytes({"question": "القلب والرئتان"})

    headers = adapter.signed_headers(
        method="POST", url="http://rag-chat-api:8080/v1/raven/jobs",
        purpose=adapter.service_purpose("jobs"), site="raven.localhost",
        owner_user_id="علي@example.invalid", channel_id="native-thread", body=body,
    )

    assert headers["x-raven-purpose"] == "jobs"
    assert headers["content-digest"]
    assert "Signature" in headers
    assert "redis://replay" not in repr(adapter._configuration())
    # This is the exact request shape handed to requests; neither claims nor
    # Arabic payload bytes are rebuilt after the shared signer hashes them.
    import httpx

    wire = httpx.Request("POST", "http://rag-chat-api:8080/v1/raven/jobs", headers=headers, content=body)
    assert wire.content == body
    assert wire.headers["signature"] == headers["Signature"]


def test_callback_unicode_claims_compare_as_utf8_and_replay_outage_is_distinct(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    core = adapter._core()
    _keyring(tmp_path / "read.json", purpose="native-read")

    async def verified(*_args, **_kwargs):
        return core.ServicePrincipal(
            key_id="read-key", purpose=core.ServicePurpose.NATIVE_READ, site="raven.localhost",
            owner_user_id="علي@example.invalid", channel_id="native-thread",
        )

    monkeypatch.setattr(adapter, "_verify", verified)
    assert adapter.verify_frappe_request(
        purpose=core.ServicePurpose.NATIVE_READ, owner_user_id="علي@example.invalid", channel_id="native-thread",
    ).key_id == "read-key"

    async def unavailable(*_args, **_kwargs):
        raise core.ServiceAuthUnavailable("offline")

    monkeypatch.setattr(adapter, "_verify", unavailable)
    with pytest.raises(adapter.BridgeServiceAuthUnavailable):
        adapter.verify_frappe_request(
            purpose=core.ServicePurpose.NATIVE_READ, owner_user_id="علي@example.invalid", channel_id="native-thread",
        )


def test_result_signature_is_rejected_when_presented_as_native_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    core = adapter._core()
    _keyring(tmp_path / "result.json", purpose="result-write")
    settings = adapter._settings(str(tmp_path / "result.json"), "raven.localhost")
    body = b'{"owner_user_id":"owner","channel_id":"thread"}'
    headers = core.sign_http_request(
        core.ServiceAuthRequest(
            method="POST", scheme="http", authority="raven.localhost",
            path="/api/method/raven_chat_bridge.native_reader.resolve_native_source", query="", headers={}, body=body,
        ),
        key=settings.signing_key(purpose=core.ServicePurpose.RESULT_WRITE, site="raven.localhost"),
        owner_user_id="owner", channel_id="thread", nonce="z" * 24,
    )

    class Replay:
        async def consume(self, **_kwargs) -> bool:
            return True

    request = core.ServiceAuthRequest(
        method="POST", scheme="http", authority="raven.localhost",
        path="/api/method/raven_chat_bridge.native_reader.resolve_native_source", query="", headers=headers, body=body,
    )
    import asyncio

    with pytest.raises(core.ServiceAuthError):
        asyncio.run(core.verify_http_request(
            request, settings=settings, purpose=core.ServicePurpose.NATIVE_READ,
            expected_site="raven.localhost", replay_store=Replay(), require_owner_channel=True,
        ))


def test_plain_websocket_is_rejected_before_stream_signing_outside_isolated_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    adapter.frappe.conf["raven_service_auth_environment"] = "production"
    adapter.frappe.conf["raven_service_auth_allow_insecure_same_host_http"] = False

    with pytest.raises(adapter.BridgeServiceAuthError, match="unencrypted"):
        adapter.signed_stream_headers(stream_url="ws://rag-chat-api:8080/v1/raven/stream", site="raven.localhost")
