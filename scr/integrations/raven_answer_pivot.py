"""English then Arabic (plan 2026-11-08 A8/G6): translate an English draft, or keep it.

Off by default (``RAVEN_ANSWER_PIVOT_LANGUAGE=off``, owner decision D8).
When on, an Arabic study question is answered in English first (no stream),
then one translation call (``scr/shared/prompts/pivot.py``) turns it into
Arabic.  The translation is used only when it passes a structural check: the
same ``[S#]`` labels as the draft, Arabic script, stopped by the model (not
cut and not under the completeness floor) and not degenerate.  Otherwise, or
when the call fails or times out, the English draft is kept and the status
says why.  Never raises (cancellation still propagates); the model client is
a port and nothing here reads the environment except ``from_environment``.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import math
import os
import re
from typing import Any, Literal, Mapping, Protocol, Sequence

from scr.integrations.model_telemetry import ModelInvocation
from scr.prompt_budget import MAX_ANSWER_TOKENS
from scr.shared.answer_quality import AnswerQualitySettings, degenerate_answer, incomplete_answer
from scr.shared.language import question_language
from scr.shared.prompts import pivot as pivot_prompts, render

__all__ = [
    "AnswerPivotClient",
    "AnswerPivotSettings",
    "PivotLanguage",
    "PivotOutcome",
    "PivotStatus",
    "pivot_messages",
    "run_answer_pivot",
    "translation_problem",
]

LOGGER = logging.getLogger("raven.job_service")

LANGUAGE_ENV = "RAVEN_ANSWER_PIVOT_LANGUAGE"
TIMEOUT_ENV = "RAVEN_ANSWER_PIVOT_TIMEOUT_SECONDS"
MAX_TOKENS_ENV = "RAVEN_ANSWER_PIVOT_MAX_TOKENS"

PivotLanguage = Literal["off", "en"]
#: ``translated``: the Arabic translation is delivered; ``rejected``: it failed
#: the check and the English draft is delivered; ``failed``: the call failed or
#: timed out and the English draft is delivered.
PivotStatus = Literal["translated", "rejected", "failed"]
_LABEL = re.compile(r"\[S[1-9][0-9]*\]")


@dataclass(frozen=True, slots=True)
class AnswerPivotSettings:
    """``RAVEN_ANSWER_PIVOT_*``: off by default; read once at a composition edge."""

    language: PivotLanguage = "off"
    timeout_seconds: float = 120.0
    max_tokens: int = MAX_ANSWER_TOKENS

    def __post_init__(self) -> None:
        if self.language not in ("off", "en"):
            raise ValueError(f"{LANGUAGE_ENV} must be off or en")
        timeout = self.timeout_seconds
        if (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout)) or not 5 <= float(timeout) <= 420
        ):
            raise ValueError(f"{TIMEOUT_ENV} must be from 5 to 420 seconds")
        if type(self.max_tokens) is not int or not 64 <= self.max_tokens <= MAX_ANSWER_TOKENS:
            raise ValueError(f"{MAX_TOKENS_ENV} must be an integer from 64 to {MAX_ANSWER_TOKENS}")

    @property
    def enabled(self) -> bool:
        return self.language == "en"

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "AnswerPivotSettings":
        env = os.environ if environ is None else environ
        defaults = cls()
        try:
            timeout = float(raw) if (raw := (env.get(TIMEOUT_ENV) or "").strip()) else defaults.timeout_seconds
            tokens = int(raw) if (raw := (env.get(MAX_TOKENS_ENV) or "").strip()) else defaults.max_tokens
        except ValueError as error:
            raise ValueError(f"{TIMEOUT_ENV}/{MAX_TOKENS_ENV} must be numbers") from error
        return cls(
            language=(env.get(LANGUAGE_ENV) or "").strip().lower() or defaults.language,  # type: ignore[arg-type]
            timeout_seconds=timeout, max_tokens=tokens,
        )


class AnswerPivotClient(Protocol):
    async def generate_with_telemetry(self, **kwargs: Any) -> Any: ...


@dataclass(frozen=True, slots=True)
class PivotOutcome:
    status: PivotStatus
    #: The text to deliver: the translation, or the English draft.
    text: str
    #: The translation call's own result when it ran (for the trace), else ``None``.
    answer: Any = None


def pivot_messages(draft: str) -> list[tuple[str, str]]:
    """The translation call's messages: the instruction, then the draft as data."""

    return [
        ("system", pivot_prompts.TRANSLATE_SYSTEM),
        ("user", render(pivot_prompts.TRANSLATE_USER, answer=draft.strip())),
    ]


def translation_problem(
    draft: str, translation: str, *, finish_reason: str | None, output_tokens: int | None,
    quality: AnswerQualitySettings,
) -> str | None:
    """Why a translation may not replace its draft, or ``None`` (structural facts only, never words)."""

    if sorted(_LABEL.findall(draft)) != sorted(_LABEL.findall(translation)):
        return "labels"
    if question_language(translation) != "ar":
        return "script"
    if finish_reason == "length" or incomplete_answer(finish_reason, output_tokens, quality) is not None:
        return "incomplete"
    if degenerate_answer(translation, question=None, settings=quality) is not None:
        return "degenerate"
    return None


async def run_answer_pivot(
    generate: Any,
    *,
    draft: str,
    messages: Sequence[Any],
    timeout_seconds: float,
    quality: AnswerQualitySettings,
    invocation: ModelInvocation | None = None,
) -> PivotOutcome:
    """Translate ``draft`` with one call through ``generate(messages=..., invocation=...)``.

    ``generate`` is the dispatcher's own non-streaming answer call (so the
    call is traced like any other); it returns a ``ModelAnswer``-like value.
    """

    try:
        result = await asyncio.wait_for(generate(messages=list(messages), invocation=invocation), timeout=timeout_seconds)
    except asyncio.CancelledError:
        raise
    except (asyncio.TimeoutError, TimeoutError):
        LOGGER.info("raven_answer_pivot status=failed reason=timeout")
        return PivotOutcome(status="failed", text=draft)
    except Exception as error:  # noqa: BLE001 - the translation is optional by design
        LOGGER.info("raven_answer_pivot status=failed error_class=%s", type(error).__name__)
        return PivotOutcome(status="failed", text=draft)
    text = getattr(result, "text", result)
    if not isinstance(text, str):
        return PivotOutcome(status="failed", text=draft, answer=result)
    output_tokens = getattr(result, "output_tokens", None)
    problem = translation_problem(
        draft, text, finish_reason=getattr(result, "finish_reason", None),
        output_tokens=output_tokens if type(output_tokens) is int else None, quality=quality,
    )
    if problem is not None:
        LOGGER.info("raven_answer_pivot status=rejected reason=%s", problem)
        return PivotOutcome(status="rejected", text=draft, answer=result)
    return PivotOutcome(status="translated", text=text.strip(), answer=result)
