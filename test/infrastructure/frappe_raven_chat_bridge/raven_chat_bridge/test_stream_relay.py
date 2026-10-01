"""Relay service-auth handshake and bounded revalidation coverage."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def _relay_module(monkeypatch: pytest.MonkeyPatch):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    return importlib.import_module("raven_chat_bridge.stream_relay")


class _Authorizer:
    async def verify(self, _subscription):
        return True


class _Publisher:
    async def publish(self, **_kwargs):
        return None


async def _connector(_url, _headers):
    raise AssertionError("connection is not needed for this unit test")


def test_relay_uses_fresh_header_provider_and_limits_authorization_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _relay_module(monkeypatch)
    generated = iter(({"Signature": "first"}, {"Signature": "second"}))
    relay = module.RavenStreamRelay(
        stream_url="ws://rag-chat-api:8080/v1/raven/stream", service_token=None, site="raven.localhost",
        connector=_connector, authorizer=_Authorizer(), publisher=_Publisher(),
        header_provider=lambda: next(generated), auth_ttl_seconds=60,
    )
    assert relay._connection_headers() == {"Signature": "first"}
    assert relay._connection_headers() == {"Signature": "second"}
    with pytest.raises(module.StreamRelayError, match="15..60"):
        module.RavenStreamRelay(
            stream_url="ws://rag-chat-api:8080/v1/raven/stream", service_token="x" * 32, site="raven.localhost",
            connector=_connector, authorizer=_Authorizer(), publisher=_Publisher(), auth_ttl_seconds=61,
        )


def test_relay_frame_limit_accepts_a_complete_escaped_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _relay_module(monkeypatch)

    # FastAPI permits a 60 KiB answer plus its JSON envelope.  The relay must
    # retain the corresponding 128 KiB ceiling for reconnect snapshots.
    assert module.MAX_FRAME_BYTES == 131_072
    assert module.MAX_EVENT_TEXT_BYTES < module.MAX_FRAME_BYTES
