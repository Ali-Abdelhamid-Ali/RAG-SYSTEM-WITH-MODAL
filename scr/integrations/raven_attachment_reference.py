"""Run the yes/no attachment-reference question for a text message (2026-11-10).

``scr/shared/prompts/attachment.py`` holds the prompt and why it exists. This
module only calls the model port and turns the first token's ``logprobs`` into
P(yes). Like the turn analysis it is an aid, never a gate: a failed, slow,
refused or unscored call returns no score, so the turn is answered as before.
Cancellation still propagates. Nothing here reads the environment.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Any, Literal, Protocol

from scr.integrations.model_telemetry import ModelInvocation
from scr.shared.prompts import attachment as attachment_prompts

__all__ = [
    "AttachmentReferenceClient",
    "AttachmentReferenceOutcome",
    "AttachmentReferenceStatus",
    "run_attachment_reference",
]

LOGGER = logging.getLogger("raven.job_service")

#: ``scored``: ``probability`` holds P(yes). Every other value means "no score".
AttachmentReferenceStatus = Literal["scored", "disabled", "unsupported", "failed", "timeout", "unscored"]


class AttachmentReferenceClient(Protocol):
    async def complete_attachment_reference(
        self, *, messages: list[Any], top_logprobs: int, timeout_seconds: float,
        invocation: ModelInvocation | None = None,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class AttachmentReferenceOutcome:
    status: AttachmentReferenceStatus
    probability: float | None = None

    def refers(self, threshold: float) -> bool:
        """The message points to an image or file of the student's own: P(yes) at or above ``threshold``."""

        return self.probability is not None and self.probability >= threshold


async def run_attachment_reference(
    client: object,
    *,
    question: str,
    message_factory: Any,
    top_logprobs: int,
    timeout_seconds: float,
    invocation: ModelInvocation | None = None,
) -> AttachmentReferenceOutcome:
    """Ask the question once and score it; ``message_factory(role=, content=)`` builds the client's message."""

    complete = getattr(client, "complete_attachment_reference", None)
    if not callable(complete):
        return AttachmentReferenceOutcome(status="unsupported")
    messages = [message_factory(role="user", content=attachment_prompts.user_message(question))]
    try:
        result = await asyncio.wait_for(
            complete(
                messages=messages, top_logprobs=top_logprobs,
                timeout_seconds=timeout_seconds, invocation=invocation,
            ),
            timeout=timeout_seconds,
        )
    except asyncio.CancelledError:
        raise
    except (asyncio.TimeoutError, TimeoutError):
        LOGGER.info("raven_attachment_reference status=timeout")
        return AttachmentReferenceOutcome(status="timeout")
    except Exception as error:  # noqa: BLE001 - the check is optional by design
        LOGGER.info("raven_attachment_reference status=failed error_class=%s", type(error).__name__)
        return AttachmentReferenceOutcome(status="failed")
    probability = attachment_prompts.yes_probability(getattr(result, "first_token_top_logprobs", ()) or ())
    if probability is None:
        LOGGER.info("raven_attachment_reference status=unscored")
        return AttachmentReferenceOutcome(status="unscored")
    return AttachmentReferenceOutcome(status="scored", probability=probability)
