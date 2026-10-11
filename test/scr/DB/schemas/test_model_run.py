"""Mirrors the strict ``model_runs`` payload contracts.

``schemas/model_run.py`` (``answering``) holds them since 2026-10-11; these
tests moved here unchanged from ``test_analytics.py``.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
from scr.DB.schemas.raven_provenance import RavenMessageRef


def _native_ref() -> RavenMessageRef:
    return RavenMessageRef(
        owner_user_id="student@example.invalid",
        site="raven.localhost",
        channel_id="thread-abcdef12",
        message_id="question-abcdef12",
    )


def test_model_run_start_requires_one_complete_identity_and_coherent_snapshot() -> None:
    payload = dict(
        run_id=uuid4(),
        native_ref=_native_ref(),
        native_source_revision=1,
        invocation_kind="answer",
        provider="gateway",
        configured_model="medmo-8b",
        prompt_messages=[{"role": "user", "content": "synthetic question"}],
        request_parameters={"model": "medmo-8b", "max_tokens": 64},
    )
    started = ModelRunStart(**payload)
    assert started.native_ref == payload["native_ref"]
    assert started.prompt_messages and started.prompt_messages[0].content == "synthetic question"

    with pytest.raises(ValidationError, match="exactly one"):
        ModelRunStart(**{**payload, "chat_id": uuid4()})
    with pytest.raises(ValidationError, match="recorded together"):
        ModelRunStart(**{key: value for key, value in payload.items() if key != "request_parameters"})
    with pytest.raises(ValidationError, match="projected"):
        ModelRunStart(**{**payload, "triggering_message_id": uuid4()})
    with pytest.raises(ValidationError):
        ModelRunStart(**{**payload, "unexpected": "not accepted"})


def test_model_run_start_accepts_a_native_query_rewrite_without_reply_binding() -> None:
    started = ModelRunStart(
        run_id=uuid4(), native_ref=_native_ref(), native_source_revision=2,
        invocation_kind="query_rewrite", provider="gateway", configured_model="medmo-8b",
        logical_request_id=str(uuid4()), prompt_version="raven-library-query-rewrite-v1",
    )

    assert (started.invocation_kind, started.native_ref, started.logical_request_id) == (
        "query_rewrite", _native_ref(), started.logical_request_id,
    )


def test_model_run_finish_never_invents_usage_and_rejects_impossible_usage_source() -> None:
    unknown = ModelRunFinish(outcome="uncertain", latency_ms=2)
    assert (unknown.input_tokens, unknown.output_tokens, unknown.total_tokens, unknown.usage_source) == (None, None, None, None)

    known = ModelRunFinish(
        outcome="succeeded",
        latency_ms=9,
        input_tokens=3,
        output_tokens=4,
        total_tokens=7,
        usage_source="upstream_reported",
    )
    assert (known.input_tokens, known.output_tokens, known.total_tokens, known.usage_source) == (3, 4, 7, "upstream_reported")

    with pytest.raises(ValidationError, match="usage_source is required"):
        ModelRunFinish(outcome="succeeded", total_tokens=7)
    with pytest.raises(ValidationError, match="cannot carry token"):
        ModelRunFinish(outcome="succeeded", total_tokens=7, usage_source="unavailable")
    with pytest.raises(ValidationError, match="HTTP status"):
        ModelRunFinish(outcome="failed", upstream_http_status=99)
