"""Run the turn analysis before retrieval (2026-11-05, plan C1).

One short ``json_schema`` call returns a ``TurnAnalysis`` (``scr/shared/prompts/turn.py``).
It is an aid, never a gate: a failed, refused, invalid or slow call returns no
analysis and the turn is answered as a ``study_question`` -- exactly as before
the call existed -- so a student is never failed because of it.  Cancellation
still propagates.  The model client is a port (``complete_turn_analysis``);
nothing here reads the environment.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Any, Literal, Protocol, Sequence

from scr.integrations.model_telemetry import ModelInvocation
from scr.shared.prompts import turn as turn_prompts

__all__ = ["TurnAnalysisClient", "TurnAnalysisOutcome", "TurnAnalysisStatus", "run_turn_analysis"]

LOGGER = logging.getLogger("raven.job_service")

#: ``analyzed``: a valid analysis is used.  Every other value means "study question".
TurnAnalysisStatus = Literal["analyzed", "disabled", "unsupported", "failed", "timeout", "invalid"]


class TurnAnalysisClient(Protocol):
    async def complete_turn_analysis(
        self, *, messages: list[Any], max_tokens: int, response_format: dict[str, Any],
        timeout_seconds: float, invocation: ModelInvocation | None = None,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class TurnAnalysisOutcome:
    status: TurnAnalysisStatus
    analysis: turn_prompts.TurnAnalysis | None = None

    @property
    def turn_type(self) -> turn_prompts.TurnType:
        """The routed kind: ``study_question`` whenever there is no valid analysis."""
        return self.analysis.turn_type if self.analysis is not None else "study_question"


async def run_turn_analysis(
    client: object,
    *,
    messages: Sequence[Any],
    max_tokens: int,
    timeout_seconds: float,
    invocation: ModelInvocation | None = None,
) -> TurnAnalysisOutcome:
    complete = getattr(client, "complete_turn_analysis", None)
    if not callable(complete):
        return TurnAnalysisOutcome(status="unsupported")
    try:
        result = await asyncio.wait_for(
            complete(
                messages=list(messages), max_tokens=max_tokens, response_format=turn_prompts.response_format(),
                timeout_seconds=timeout_seconds, invocation=invocation,
            ),
            timeout=timeout_seconds,
        )
    except asyncio.CancelledError:
        raise
    except (asyncio.TimeoutError, TimeoutError):
        LOGGER.info("raven_turn_analysis status=timeout")
        return TurnAnalysisOutcome(status="timeout")
    except Exception as error:  # noqa: BLE001 - the analysis is optional by design
        LOGGER.info("raven_turn_analysis status=failed error_class=%s", type(error).__name__)
        return TurnAnalysisOutcome(status="failed")
    try:
        analysis = turn_prompts.parse_turn_analysis(getattr(result, "text", result))
    except turn_prompts.TurnAnalysisError:
        LOGGER.info("raven_turn_analysis status=invalid")
        return TurnAnalysisOutcome(status="invalid")
    return TurnAnalysisOutcome(status="analyzed", analysis=analysis)
