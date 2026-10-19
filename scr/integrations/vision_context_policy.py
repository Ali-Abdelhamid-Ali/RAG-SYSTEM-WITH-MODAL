"""Bounded visual-context policy for the isolated MedMO processor.

The durable native job stores an authenticated attachment reference, never image
bytes or client-supplied dimensions. Gateway verifies decoded pixels against the
same processor ceiling before forwarding an image. The worker can therefore
reserve a worst-case visual context before retrieval and before a no-context
answer reaches MedMO.
"""

from __future__ import annotations

from dataclasses import dataclass

from scr.integrations.raven_multimodal import NativeImageAttachmentReference
from scr.prompt_budget import (
    MEDMO_QWEN_MAX_PIXELS,
    MEDMO_QWEN_MAX_VISUAL_TOKENS,
    MEDMO_QWEN_MERGE_SIZE,
    MEDMO_QWEN_PATCH_SIZE,
    MEDMO_QWEN_VISUAL_CONTEXT_RESERVE,
    MEDMO_QWEN_VISUAL_FRAMING_TOKENS,
)


# The processor-derived visual reserve is owned by ``scr.prompt_budget``, the
# single prompt-budget module.  These names are re-exported because this module
# has always published them and the job-service evidence record cites them.
__all__ = [
    "MEDMO_QWEN_MAX_PIXELS",
    "MEDMO_QWEN_MAX_VISUAL_TOKENS",
    "MEDMO_QWEN_MERGE_SIZE",
    "MEDMO_QWEN_PATCH_SIZE",
    "MEDMO_QWEN_VISUAL_CONTEXT_RESERVE",
    "MEDMO_QWEN_VISUAL_FRAMING_TOKENS",
    "MedMoVisionContextPolicy",
    "isolated_medmo_vision_context_policy",
]


@dataclass(frozen=True, slots=True)
class MedMoVisionContextPolicy:
    """Return a processor-derived worst-case reserve for one verified image."""

    max_image_bytes: int = 10 * 1024 * 1024

    def reserve_visual_context(self, reference: object) -> int:
        if not isinstance(reference, NativeImageAttachmentReference):
            raise ValueError("native image reference is required")
        if reference.media_type not in {"image/png", "image/jpeg", "image/webp"}:
            raise ValueError("native image type is unsupported")
        if not 1 <= reference.byte_size <= self.max_image_bytes:
            raise ValueError("native image byte size is invalid")
        return MEDMO_QWEN_VISUAL_CONTEXT_RESERVE


def isolated_medmo_vision_context_policy() -> MedMoVisionContextPolicy:
    """Build the sole isolated MedMO policy for native library retrieval."""

    return MedMoVisionContextPolicy()
