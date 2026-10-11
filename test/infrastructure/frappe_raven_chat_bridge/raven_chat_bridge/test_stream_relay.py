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


def test_relay_carries_only_complete_terminal_answer_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _relay_module(monkeypatch)
    raw = {
        "version": 1,
        "type": "generation_finished",
        "seq": 3,
        "epoch": "epoch-a",
        "job_id": "00000000-0000-4000-8000-000000000001",
        "site": "raven.localhost",
        "owner_user_id": "student-a",
        "channel_id": "thread-a",
        "question_message_id": "question-a",
        "question_digest": "a" * 64,
        "source_revision": 1,
        "text": "bounded answer",
        "state": "answered",
        "answer_outcome": "model",
        "finish_reason": "length",
        "fallback_status": "none",
    }
    event = module.StreamEvent.from_wire(raw)
    assert module._realtime_event(event)["finish_reason"] == "length"

    for overrides in (
        {"type": "delta"},
        {"finish_reason": "provider_debug"},
        {"answer_outcome": "no_context", "finish_reason": "stop", "fallback_status": "no_context"},
    ):
        invalid = {**raw, **overrides}
        with pytest.raises(module.StreamRelayError, match="terminal answer metadata"):
            module.StreamEvent.from_wire(invalid)


def test_clarification_terminal_metadata_roundtrip_and_mismatch(monkeypatch):
    relay=_relay_module(monkeypatch)
    raw={'answer_outcome':'clarification','finish_reason':None,'fallback_status':'clarification'}
    assert relay._terminal_answer_metadata(raw,'generation_finished') == ('clarification',None,'clarification')
    with pytest.raises(relay.StreamRelayError):
        relay._terminal_answer_metadata(raw|{'fallback_status':'no_context'},'generation_finished')


def test_visual_stream_metadata_roundtrip_and_rejected_nonmodel(monkeypatch):
    module = _relay_module(monkeypatch)
    raw = dict(version=1, type='generation_finished', seq=3, epoch='epoch-a',
               job_id='00000000-0000-4000-8000-000000000001', site='raven.localhost',
               owner_user_id='student-a', channel_id='thread-a', question_message_id='question-a',
               question_digest='a'*64, source_revision=1, text='Observation', state='answered',
               answer_outcome='model', finish_reason='stop', fallback_status='none')
    assert 'observation_kind' not in module._realtime_event(module.StreamEvent.from_wire(raw))
    visual = raw | {'observation_kind': 'visual_observation'}
    assert module._realtime_event(module.StreamEvent.from_wire(visual))['observation_kind'] == 'visual_observation'
    for invalid in (
        visual | {'type': 'delta'},
        visual | {'observation_kind': 'diagnosis'},
        visual | {'answer_outcome': 'clarification', 'finish_reason': None, 'fallback_status': 'clarification'},
    ):
        with pytest.raises(module.StreamRelayError):
            module.StreamEvent.from_wire(invalid)
