"""The one typed setting schema of the prompt system (``RAVEN_PROMPT_*``).

Read once at the composition edge (``from_environment``) and passed in; no
prompt builder reads the environment.  ``v9`` is the default until the owner
approves ``v10``.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from typing import Literal, Mapping, get_args

__all__ = [
    "IMAGE_HISTORY_ENV",
    "PLAN_MAX_TOKENS_ENV",
    "PLAN_TIMEOUT_ENV",
    "PROMPT_SYSTEM_ENV",
    "PromptSystem",
    "PromptSystemSettings",
    "TURN_ANALYSIS_ENABLED_ENV",
    "TURN_ANALYSIS_MAX_TOKENS_ENV",
    "TURN_ANALYSIS_RECENT_TURNS_ENV",
    "TURN_ANALYSIS_TIMEOUT_ENV",
    "TurnAnalysisSettings",
]

#: Which prompt system builds a library answer: ``v9`` or ``v10``.
PROMPT_SYSTEM_ENV = "RAVEN_PROMPT_SYSTEM"
#: The output budget of the v10 plan call.
PLAN_MAX_TOKENS_ENV = "RAVEN_PROMPT_PLAN_MAX_TOKENS"
#: How long the v10 plan call may take before the answer goes on without it.
PLAN_TIMEOUT_ENV = "RAVEN_PROMPT_PLAN_TIMEOUT_SECONDS"
#: Whether a question with images carries the conversation history and memory.
#: Off by default (owner, 2026-11-03): an earlier answer about another image
#: ("normal heart size and clear lungs") was copied word for word.
IMAGE_HISTORY_ENV = "RAVEN_IMAGE_QUESTION_HISTORY_ENABLED"

PromptSystem = Literal["v9", "v10"]
_PROMPT_SYSTEMS: tuple[str, ...] = get_args(PromptSystem)
_MIN_PLAN_MAX_TOKENS, _MAX_PLAN_MAX_TOKENS = 64, 1024
_MIN_PLAN_TIMEOUT_SECONDS, _MAX_PLAN_TIMEOUT_SECONDS = 1.0, 120.0


@dataclass(frozen=True, slots=True)
class PromptSystemSettings:
    """The prompt system and the bounds of its v10 plan call."""

    system: PromptSystem = "v9"
    plan_max_tokens: int = 400
    plan_timeout_seconds: float = 45.0
    image_history: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.image_history, bool):
            raise ValueError(f"{IMAGE_HISTORY_ENV} must be true or false")
        if self.system not in _PROMPT_SYSTEMS:
            raise ValueError(f"{PROMPT_SYSTEM_ENV} must be one of {', '.join(_PROMPT_SYSTEMS)}")
        if (
            isinstance(self.plan_max_tokens, bool)
            or not isinstance(self.plan_max_tokens, int)
            or not _MIN_PLAN_MAX_TOKENS <= self.plan_max_tokens <= _MAX_PLAN_MAX_TOKENS
        ):
            raise ValueError(
                f"{PLAN_MAX_TOKENS_ENV} must be an integer from {_MIN_PLAN_MAX_TOKENS} to {_MAX_PLAN_MAX_TOKENS}"
            )
        if (
            isinstance(self.plan_timeout_seconds, bool)
            or not isinstance(self.plan_timeout_seconds, (int, float))
            or not math.isfinite(float(self.plan_timeout_seconds))
            or not _MIN_PLAN_TIMEOUT_SECONDS <= float(self.plan_timeout_seconds) <= _MAX_PLAN_TIMEOUT_SECONDS
        ):
            raise ValueError(
                f"{PLAN_TIMEOUT_ENV} must be from {_MIN_PLAN_TIMEOUT_SECONDS:g} to {_MAX_PLAN_TIMEOUT_SECONDS:g} seconds"
            )

    @property
    def plans_questions(self) -> bool:
        """Whether a sourced library answer runs the plan call first."""
        return self.system == "v10"

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "PromptSystemSettings":
        """Parse the four settings; an unset or blank value keeps its default."""
        env = os.environ if environ is None else environ
        defaults = cls()
        system = env.get(PROMPT_SYSTEM_ENV, "").strip().lower() or defaults.system
        raw_tokens = env.get(PLAN_MAX_TOKENS_ENV, "").strip()
        raw_timeout = env.get(PLAN_TIMEOUT_ENV, "").strip()
        try:
            tokens = int(raw_tokens) if raw_tokens else defaults.plan_max_tokens
        except ValueError as error:
            raise ValueError(f"{PLAN_MAX_TOKENS_ENV} must be an integer") from error
        try:
            timeout = float(raw_timeout) if raw_timeout else defaults.plan_timeout_seconds
        except ValueError as error:
            raise ValueError(f"{PLAN_TIMEOUT_ENV} must be a number of seconds") from error
        raw_history = env.get(IMAGE_HISTORY_ENV, "").strip().lower()
        if raw_history not in {"", "true", "false"}:
            raise ValueError(f"{IMAGE_HISTORY_ENV} must be true or false")
        return cls(
            system=system, plan_max_tokens=tokens, plan_timeout_seconds=timeout,  # type: ignore[arg-type]
            image_history=raw_history == "true" if raw_history else defaults.image_history,
        )


#: The turn-analysis call before retrieval (2026-11-05, plan C1).
TURN_ANALYSIS_ENABLED_ENV = "RAVEN_TURN_ANALYSIS_ENABLED"
TURN_ANALYSIS_MAX_TOKENS_ENV = "RAVEN_TURN_ANALYSIS_MAX_TOKENS"
TURN_ANALYSIS_TIMEOUT_ENV = "RAVEN_TURN_ANALYSIS_TIMEOUT_SECONDS"
#: How many earlier messages (oldest first) the analysis reads with the new one.
TURN_ANALYSIS_RECENT_TURNS_ENV = "RAVEN_TURN_ANALYSIS_RECENT_TURNS"


@dataclass(frozen=True, slots=True)
class TurnAnalysisSettings:
    """Whether every turn is classified before retrieval, and the call's bounds.

    Off, every message is a ``study_question`` (the behaviour before the call).
    """

    enabled: bool = True
    max_tokens: int = 64
    timeout_seconds: float = 20.0
    recent_turns: int = 2

    def __post_init__(self) -> None:
        if isinstance(self.recent_turns, bool) or not isinstance(self.recent_turns, int) or not 0 <= self.recent_turns <= 10:
            raise ValueError(f"{TURN_ANALYSIS_RECENT_TURNS_ENV} must be an integer from 0 to 10")
        if not isinstance(self.enabled, bool):
            raise ValueError(f"{TURN_ANALYSIS_ENABLED_ENV} must be true or false")
        if isinstance(self.max_tokens, bool) or not isinstance(self.max_tokens, int) or not 16 <= self.max_tokens <= 256:
            raise ValueError(f"{TURN_ANALYSIS_MAX_TOKENS_ENV} must be an integer from 16 to 256")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(float(self.timeout_seconds))
            or not 1.0 <= float(self.timeout_seconds) <= 120.0
        ):
            raise ValueError(f"{TURN_ANALYSIS_TIMEOUT_ENV} must be from 1 to 120 seconds")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "TurnAnalysisSettings":
        env = os.environ if environ is None else environ
        defaults = cls()
        raw_enabled = (env.get(TURN_ANALYSIS_ENABLED_ENV) or "").strip().lower()
        if raw_enabled not in {"", "true", "false"}:
            raise ValueError(f"{TURN_ANALYSIS_ENABLED_ENV} must be true or false")
        raw_tokens = (env.get(TURN_ANALYSIS_MAX_TOKENS_ENV) or "").strip()
        raw_timeout = (env.get(TURN_ANALYSIS_TIMEOUT_ENV) or "").strip()
        raw_turns = (env.get(TURN_ANALYSIS_RECENT_TURNS_ENV) or "").strip()
        try:
            tokens = int(raw_tokens) if raw_tokens else defaults.max_tokens
            timeout = float(raw_timeout) if raw_timeout else defaults.timeout_seconds
            turns = int(raw_turns) if raw_turns else defaults.recent_turns
        except ValueError as error:
            raise ValueError(
                f"{TURN_ANALYSIS_MAX_TOKENS_ENV}/{TURN_ANALYSIS_TIMEOUT_ENV}/{TURN_ANALYSIS_RECENT_TURNS_ENV} must be numbers"
            ) from error
        return cls(enabled=raw_enabled != "false", max_tokens=tokens, timeout_seconds=timeout, recent_turns=turns)
