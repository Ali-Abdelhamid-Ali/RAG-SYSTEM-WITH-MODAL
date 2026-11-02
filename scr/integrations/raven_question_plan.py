"""Call 1 of a v10 library answer: the question plan (``RAVEN_PROMPT_SYSTEM=v10``).

One short ``json_schema`` call returns a ``QuestionPlan`` (sub-questions with
their source labels, a diagnosis, a strategy and the grounding).  The answer
call then carries it as ``<plan_json>`` before the question.  The plan is an
aid, never a gate: a failed, refused, invalid or slow plan call returns no
plan and the answer goes on with the v10 prompt alone, so the student is never
failed because of it.  The outcome is returned (and recorded by the caller).

The model client is a port: anything with ``complete_question_plan`` (the
Gateway client implements it).  Nothing here reads the environment.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Any, Literal, Protocol, Sequence

from scr.integrations.model_telemetry import ModelInvocation
from scr.shared.prompts import plan as plan_prompts

__all__ = [
    "QuestionPlanClient",
    "QuestionPlanOutcome",
    "QuestionPlanStatus",
    "run_question_plan",
]

#: The worker's logger: the plan call is a step of the answer job.
LOGGER = logging.getLogger("raven.job_service")

#: ``planned``: a valid plan is used.  Every other value means "no plan".
QuestionPlanStatus = Literal["planned", "unsupported", "failed", "timeout", "invalid"]


class QuestionPlanClient(Protocol):
    """The model port of the plan call."""

    async def complete_question_plan(
        self,
        *,
        messages: list[Any],
        max_tokens: int,
        response_format: dict[str, Any],
        timeout_seconds: float,
        invocation: ModelInvocation | None = None,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class QuestionPlanOutcome:
    """The plan (or none) and why."""

    status: QuestionPlanStatus
    plan: plan_prompts.QuestionPlan | None = None


async def run_question_plan(
    client: object,
    *,
    messages: Sequence[Any],
    sent_labels: Sequence[str],
    max_tokens: int,
    timeout_seconds: float,
    invocation: ModelInvocation | None = None,
) -> QuestionPlanOutcome:
    """Run one plan call; any failure is a plan-less outcome, never an error.

    ``messages`` are the client's own message objects (the caller renders
    the prompt's ``plan_messages``).  Cancellation still propagates: a
    cancelled job must not continue.
    """
    complete = getattr(client, "complete_question_plan", None)
    if not callable(complete):
        return QuestionPlanOutcome(status="unsupported")
    try:
        result = await asyncio.wait_for(
            complete(
                messages=list(messages),
                max_tokens=max_tokens,
                response_format=plan_prompts.response_format(),
                timeout_seconds=timeout_seconds,
                invocation=invocation,
            ),
            timeout=timeout_seconds,
        )
    except asyncio.CancelledError:
        raise
    except (asyncio.TimeoutError, TimeoutError):
        LOGGER.info("raven_question_plan status=timeout")
        return QuestionPlanOutcome(status="timeout")
    except Exception as error:  # noqa: BLE001 - the plan is optional by design
        LOGGER.info("raven_question_plan status=failed error_class=%s", type(error).__name__)
        return QuestionPlanOutcome(status="failed")
    text = getattr(result, "text", result)
    try:
        plan = plan_prompts.parse_question_plan(text, sent_labels=sent_labels)
    except plan_prompts.QuestionPlanError:
        LOGGER.info("raven_question_plan status=invalid")
        return QuestionPlanOutcome(status="invalid")
    return QuestionPlanOutcome(status="planned", plan=plan)
