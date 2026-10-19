from __future__ import annotations

from hashlib import sha256

import pytest

from scr.integrations.raven_multimodal import NativeImageAttachmentReference
from scr.integrations.vision_context_policy import (
    MEDMO_QWEN_MAX_VISUAL_TOKENS,
    MEDMO_QWEN_VISUAL_CONTEXT_RESERVE,
    isolated_medmo_vision_context_policy,
)


def _reference(*, size: int = 3) -> NativeImageAttachmentReference:
    content = b"abc" if size == 3 else b"x" * size
    return NativeImageAttachmentReference(
        attachment_id="image-message",
        source_message_id="question-message",
        source_revision=1,
        server_handle="server-private-file",
        media_type="image/png",
        byte_size=size,
        sha256=sha256(content).hexdigest(),
    )


def test_isolated_medmo_policy_reserves_served_processor_maximum_plus_framing() -> None:
    policy = isolated_medmo_vision_context_policy()

    assert MEDMO_QWEN_MAX_VISUAL_TOKENS == 1_600
    assert policy.reserve_visual_context(_reference()) == MEDMO_QWEN_VISUAL_CONTEXT_RESERVE == 1_664


def test_isolated_medmo_policy_rejects_unverified_or_unbounded_references() -> None:
    policy = isolated_medmo_vision_context_policy()

    with pytest.raises(ValueError, match="reference"):
        policy.reserve_visual_context(object())
    with pytest.raises(ValueError, match="byte_size"):
        policy.reserve_visual_context(_reference(size=10 * 1024 * 1024 + 1))
