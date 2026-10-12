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


# ---------------------------------------------------------------------------
# M5.3 (decision ق-ت): the bridge accepts ``outside_sources`` from the API and
# projects it for the frozen Raven UI, whose patches know three outcomes only.
# ---------------------------------------------------------------------------

_PATCH_0007 = next((Path(__file__).resolve().parents[4] / "infrastructure/raven_frontend/patches").glob("0007-*.patch"))
# The exact lines of the frozen realtime predicate this mirror reproduces.  If
# the patch changes, these disappear and the mirror below must be revisited.
_FROZEN_REALTIME_PREDICATE_LINES = (
    "+    if ((outcome === \"no_context\" || outcome === \"clarification\") && finishReason === undefined "
    "&& fallbackStatus === outcome) {",
    "     if (outcome === \"model\" && [\"stop\", \"length\", \"content_filter\", \"unknown\"].includes(finishReason ?? \"\")",
    "         && [\"none\", \"reranker_fallback\", \"rewrite_fallback\"].includes(fallbackStatus ?? \"\")) {",
)


def _frozen_ui_realtime_predicate(event: dict) -> bool:
    """Python mirror of ``terminalAnswerMetadata`` in patch 0007 (``null`` = dropped)."""
    outcome, finish, fallback = event.get("answer_outcome"), event.get("finish_reason"), event.get("fallback_status")
    observation = event.get("observation_kind")
    if observation is not None and (observation != "visual_observation" or outcome != "model"):
        return False
    if outcome is None and finish is None and fallback is None:
        return True
    if event["type"] not in {"generation_finished", "snapshot"}:
        return False
    if outcome in {"no_context", "clarification"} and finish is None and fallback == outcome:
        return True
    return (
        outcome == "model"
        and finish in {"stop", "length", "content_filter", "unknown"}
        and fallback in {"none", "reranker_fallback", "rewrite_fallback"}
    )


def test_the_frozen_ui_predicate_mirror_still_matches_patch_0007() -> None:
    text = _PATCH_0007.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert all(line in lines for line in _FROZEN_REALTIME_PREDICATE_LINES)
    # The frozen UI does not know the new outcome: without the projection
    # the preview would be dropped.
    assert "outside_sources" not in text
    assert not _frozen_ui_realtime_predicate({
        "type": "generation_finished", "answer_outcome": "outside_sources", "finish_reason": "stop",
        "fallback_status": "none",
    })


def _outside_sources_raw(**override) -> dict:
    raw = dict(
        version=1, type="generation_finished", seq=3, epoch="epoch-a",
        job_id="00000000-0000-4000-8000-000000000001", site="raven.localhost",
        owner_user_id="student-a", channel_id="thread-a", question_message_id="question-a",
        question_digest="a" * 64, source_revision=1, state="answered",
        text="Note: This answer is not from the selected sources; it comes from general medical knowledge. "
             "Check it against your course references.\n\nGeneral answer.",
        answer_outcome="outside_sources", finish_reason="length", fallback_status="no_context",
    )
    return raw | override


@pytest.mark.parametrize("fallback,projected", (
    ("no_context", "none"), ("none", "none"), ("reranker_fallback", "reranker_fallback"),
    ("rewrite_fallback", "rewrite_fallback"),
))
@pytest.mark.parametrize("event_type", ("generation_finished", "snapshot"))
def test_relay_accepts_outside_sources_and_projects_it_for_the_frozen_ui(
    monkeypatch, fallback, projected, event_type,
) -> None:
    module = _relay_module(monkeypatch)
    raw = _outside_sources_raw(fallback_status=fallback, type=event_type)

    event = module.StreamEvent.from_wire(raw)
    assert (event.answer_outcome, event.finish_reason, event.fallback_status) == ("outside_sources", "length", fallback)
    published = module._realtime_event(event)
    assert (published["answer_outcome"], published["finish_reason"], published["fallback_status"]) == (
        "model", "length", projected,
    )
    # The declaration travels in the text, unchanged.
    assert published["text"] == raw["text"]
    assert "observation_kind" not in published
    assert _frozen_ui_realtime_predicate(published)


def test_relay_projection_leaves_every_earlier_outcome_unchanged(monkeypatch) -> None:
    module = _relay_module(monkeypatch)
    for triple in (
        ("model", "stop", "none"), ("model", "length", "reranker_fallback"),
        ("no_context", None, "no_context"), ("clarification", None, "clarification"),
    ):
        assert module.raven_ui_terminal(*triple) == triple


@pytest.mark.parametrize("override", (
    {"type": "delta"},
    {"finish_reason": None},
    {"finish_reason": "provider_debug"},
    {"fallback_status": "clarification"},
    {"observation_kind": "visual_observation"},
    {"answer_outcome": "outside_source"},
))
def test_relay_refuses_a_broken_outside_sources_event(monkeypatch, override) -> None:
    module = _relay_module(monkeypatch)
    with pytest.raises(module.StreamRelayError):
        module.StreamEvent.from_wire(_outside_sources_raw(**override))
