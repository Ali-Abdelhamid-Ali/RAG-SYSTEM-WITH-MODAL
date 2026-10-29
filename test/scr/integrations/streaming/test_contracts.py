from __future__ import annotations

import pytest

from scr.integrations.streaming.contracts import MIN_STREAM_FRAME_BYTES, RavenStreamSettings

def test_stream_settings_reject_too_small_frame_and_uses_signed_keyring_without_legacy_bearer(monkeypatch) -> None:
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "signed")
    settings = RavenStreamSettings(
        enabled=True,
        redis_url="redis://127.0.0.1:6379/15",
        service_token="",
        site="stream.test",
    )
    settings.validate()
    assert "redis://" not in repr(settings)
    too_small = RavenStreamSettings(
        enabled=True,
        redis_url="redis://127.0.0.1:6379/15",
        service_token="",
        site="stream.test",
        max_frame_bytes=MIN_STREAM_FRAME_BYTES - 1,
    )
    with pytest.raises(ValueError, match="frame limit"):
        too_small.validate()


from uuid import uuid4

from pydantic import ValidationError

from scr.integrations.streaming.contracts import MAX_STREAM_TEXT_BYTES, RavenStreamEvent


def _event_payload(**overrides):
    value = {
        "type": "delta",
        "seq": 1,
        "epoch": "epoch-a",
        "job_id": uuid4(),
        "site": "raven.localhost",
        "owner_user_id": "student-a",
        "channel_id": "thread-a",
        "question_message_id": "source-a",
        "source_revision": 1,
        "question_digest": "a" * 64,
        "reply_message_id": uuid4(),
        "state": "generating",
        "text": "synthetic delta",
    }
    value.update(overrides)
    return value


def test_stream_event_accepts_complete_native_binding_and_rejects_unknown_or_extra_fields() -> None:
    event = RavenStreamEvent(**_event_payload())
    assert event.source_revision == 1
    assert event.model_dump(mode="json")["question_message_id"] == "source-a"
    with pytest.raises(ValidationError, match="unknown stream event type"):
        RavenStreamEvent(**_event_payload(type="provider_debug"))
    with pytest.raises(ValidationError):
        RavenStreamEvent(**_event_payload(extra_claim="not allowed"))


def test_stream_event_uses_utf8_byte_bound_and_requires_strict_native_revision_type() -> None:
    # 30,001 Arabic characters exceed 60,000 bytes even though their character
    # count looks smaller than the public transport budget.
    with pytest.raises(ValidationError, match="stream text exceeds byte limit"):
        RavenStreamEvent(**_event_payload(text="أ" * (MAX_STREAM_TEXT_BYTES // 2 + 1)))
    # A revision is lineage, not an HTTP coercion field: booleans and strings
    # must be rejected just as the native-source validator rejects them.
    for invalid in (True, False, "1"):
        with pytest.raises(ValidationError):
            RavenStreamEvent(**_event_payload(source_revision=invalid))


def test_stream_event_allows_only_complete_server_terminal_metadata() -> None:
    length = RavenStreamEvent(
        **_event_payload(
            type="generation_finished",
            state="answered",
            answer_outcome="model",
            finish_reason="length",
            fallback_status="none",
        )
    )
    assert length.finish_reason == "length"

    no_context = RavenStreamEvent(
        **_event_payload(
            type="generation_finished",
            state="answered",
            answer_outcome="no_context",
            finish_reason=None,
            fallback_status="no_context",
        )
    )
    assert no_context.answer_outcome == "no_context"

    for invalid in (
        {"type": "delta", "answer_outcome": "model", "finish_reason": "stop", "fallback_status": "none"},
        {"type": "generation_finished", "answer_outcome": "model", "finish_reason": None, "fallback_status": "none"},
        {"type": "generation_finished", "answer_outcome": "no_context", "finish_reason": "stop", "fallback_status": "no_context"},
        {"type": "generation_finished", "answer_outcome": "model", "finish_reason": "provider_debug", "fallback_status": "none"},
    ):
        with pytest.raises(ValidationError):
            RavenStreamEvent(**_event_payload(**invalid))


def test_clarification_terminal_is_distinct_and_cannot_claim_model_finish():
    payload=_event_payload(type='generation_finished',answer_outcome='clarification',finish_reason=None,fallback_status='clarification')
    assert RavenStreamEvent(**payload).answer_outcome == 'clarification'
    for update in ({'fallback_status':'no_context'},{'finish_reason':'stop'}):
        with pytest.raises(ValidationError):RavenStreamEvent(**(payload|update))


def test_stream_visual_observation_is_model_terminal_only() -> None:
    event = RavenStreamEvent(**_event_payload(
        type="generation_finished", state="answered", answer_outcome="model",
        finish_reason="stop", fallback_status="none", observation_kind="visual_observation",
    ))
    assert event.observation_kind == "visual_observation"
    for invalid in (
        {"type": "delta", "observation_kind": "visual_observation"},
        {"type": "generation_finished", "answer_outcome": "clarification", "finish_reason": None,
         "fallback_status": "clarification", "observation_kind": "visual_observation"},
    ):
        with pytest.raises(ValidationError):
            RavenStreamEvent(**_event_payload(**invalid))


@pytest.mark.parametrize("event_type", ("generation_finished", "snapshot"))
@pytest.mark.parametrize("fallback_status", ("none", "reranker_fallback", "rewrite_fallback", "no_context"))
def test_stream_accepts_outside_sources_on_a_terminal_preview(event_type, fallback_status) -> None:
    from scr.integrations.streaming.contracts import RavenStreamEvent

    event = RavenStreamEvent(**_event_payload(
        type=event_type, state="answered", answer_outcome="outside_sources",
        finish_reason="length", fallback_status=fallback_status,
    ))
    assert (event.answer_outcome, event.finish_reason, event.fallback_status) == (
        "outside_sources", "length", fallback_status,
    )


@pytest.mark.parametrize("invalid", (
    {"type": "delta"},
    {"finish_reason": None},
    {"finish_reason": "provider_debug"},
    {"fallback_status": "clarification"},
    {"observation_kind": "visual_observation"},
))
def test_stream_refuses_broken_outside_sources_metadata(invalid) -> None:
    from pydantic import ValidationError

    from scr.integrations.streaming.contracts import RavenStreamEvent

    payload = _event_payload(
        type="generation_finished", state="answered", answer_outcome="outside_sources",
        finish_reason="stop", fallback_status="none",
    )
    with pytest.raises(ValidationError):
        RavenStreamEvent(**(payload | invalid))


def test_ws5_the_stream_reads_the_one_declared_auth_mode_and_keeps_requiring_a_bearer_when_it_is_unset(monkeypatch) -> None:
    """WS5: one variable and default (``scr.shared.service_auth``); unchanged behaviour.

    Only an *explicitly declared* signed mode exempts the relay from the legacy
    bearer.  Applying the ``signed`` default here would stop requiring it for
    an unset mode, which is a behaviour change WS5 deliberately did not make.
    """

    from scr.shared.service_auth import DEFAULT_SERVICE_AUTH_MODE, declared_service_auth_mode

    settings = RavenStreamSettings(enabled=True, redis_url="redis://127.0.0.1:6379/15", service_token="", site="stream.test")
    monkeypatch.delenv("RAVEN_SERVICE_AUTH_MODE", raising=False)
    assert declared_service_auth_mode() is None and DEFAULT_SERVICE_AUTH_MODE == "signed"
    with pytest.raises(ValueError, match="RAVEN_STREAM_SERVICE_TOKEN"):
        settings.validate()
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "  ")
    assert declared_service_auth_mode() == ""
    with pytest.raises(ValueError, match="RAVEN_STREAM_SERVICE_TOKEN"):
        settings.validate()
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", " Signed ")
    settings.validate()
