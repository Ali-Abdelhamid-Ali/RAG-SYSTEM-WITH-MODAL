from __future__ import annotations

from datetime import UTC, datetime

import pytest

from scr.integrations.raven_native_source import (
    RavenNativeJobLifecycle,
    RavenNativeSourceAdapter,
    RavenNativeSourceCandidate,
    RavenNativeSourceConflict,
    RavenNativeSourceDenied,
    deterministic_native_conversation_state_id,
)
from scr.stores.access.backend_client import StudentAccessContext


_NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
_ACCESS = StudentAccessContext(user_id="student-a", role="student", course_offering_ids=())


def _candidate(**changes) -> RavenNativeSourceCandidate:
    values = {
        "owner_user_id": "student-a",
        "assigned_bot_id": "bot-a",
        "conversation_channel_id": "thread-a",
        # A parent-channel root source is valid only because the resolver has
        # already proven its relationship to the AI thread.
        "message_channel_id": "parent-a",
        "source_title": None,
        "channel_created_at": _NOW,
        "channel_last_activity_at": None,
        "message_id": "source-a",
        "content": "Explain renal physiology.",
        "content_type": "plain",
        "message_created_at": _NOW,
        "role": "user",
        "source_revision": 1,
    }
    values.update(changes)
    return RavenNativeSourceCandidate(**values)


class _Resolver:
    def __init__(self, candidate: RavenNativeSourceCandidate) -> None:
        self.candidate = candidate
        self.calls = []

    def resolve(self, **kwargs) -> RavenNativeSourceCandidate:
        self.calls.append(kwargs)
        return self.candidate


def test_source_adapter_preserves_verified_parent_root_and_nullable_thread_title() -> None:
    resolver = _Resolver(_candidate())
    adapter = RavenNativeSourceAdapter(site="raven.localhost", resolver=resolver)

    source = adapter.resolve(access=_ACCESS, channel_id="thread-a", message_id="source-a", expected_role="user")

    assert source.owner_user_id == "student-a"
    assert source.conversation_channel_id == "thread-a"
    assert source.message_channel_id == "parent-a"
    assert source.source_title is None
    assert source.last_activity_is_creation_fallback is True
    assert source.channel_last_activity_at == _NOW
    assert source.source_revision == 1
    assert len(source.source_key) == 64
    assert resolver.calls == [
        {
            "access": _ACCESS,
            "site": "raven.localhost",
            "channel_id": "thread-a",
            "message_id": "source-a",
        }
    ]


def test_source_adapter_rejects_wrong_owner_role_or_non_plain_transcript() -> None:
    adapter = RavenNativeSourceAdapter(site="raven.localhost", resolver=_Resolver(_candidate(owner_user_id="student-b")))
    with pytest.raises(RavenNativeSourceDenied):
        adapter.resolve(access=_ACCESS, channel_id="thread-a", message_id="source-a")

    adapter = RavenNativeSourceAdapter(site="raven.localhost", resolver=_Resolver(_candidate(role="assistant")))
    with pytest.raises(RavenNativeSourceDenied):
        adapter.resolve(access=_ACCESS, channel_id="thread-a", message_id="source-a", expected_role="user")

    adapter = RavenNativeSourceAdapter(site="raven.localhost", resolver=_Resolver(_candidate(content_type="html")))
    with pytest.raises(RavenNativeSourceDenied):
        adapter.resolve(access=_ACCESS, channel_id="thread-a", message_id="source-a")


def test_native_lifecycle_revalidation_rejects_a_true_edit_but_not_same_revision() -> None:
    resolver = _Resolver(_candidate())
    lifecycle = RavenNativeJobLifecycle(
        source_adapter=RavenNativeSourceAdapter(site="raven.localhost", resolver=resolver),
        job_service=object(),
    )
    accepted = lifecycle.resolve_question(access=_ACCESS, channel_id="thread-a", message_id="source-a")
    replay = lifecycle.revalidate_delivery_source(
        access=_ACCESS,
        channel_id="thread-a",
        message_id="source-a",
        expected_digest=accepted.question_digest,
        expected_revision=1,
    )
    assert replay.source_key == accepted.source_key

    resolver.candidate = _candidate(content="Edited question.", source_revision=2)
    with pytest.raises(RavenNativeSourceConflict):
        lifecycle.revalidate_delivery_source(
            access=_ACCESS,
            channel_id="thread-a",
            message_id="source-a",
            expected_digest=accepted.question_digest,
            expected_revision=1,
        )


def test_conversation_state_identity_is_stable_and_site_scoped() -> None:
    assert deterministic_native_conversation_state_id("raven.localhost", "thread-a") == deterministic_native_conversation_state_id(
        "raven.localhost", "thread-a"
    )
    assert deterministic_native_conversation_state_id("raven.localhost", "thread-a") != deterministic_native_conversation_state_id(
        "other.localhost", "thread-a"
    )
