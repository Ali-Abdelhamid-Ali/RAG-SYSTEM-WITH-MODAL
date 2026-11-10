"""Every LLM prompt text, as Python constants grouped by purpose (one module each).

Import a module and use its constants (``from scr.shared.prompts import answer``,
then ``answer.SOURCED_EN``).  A template with ``{field}`` placeholders is filled
with :func:`render`, which fails on a missing or an extra value.

* ``answer``: the sourced-answer contracts v9 and v10, and the v10 chat prompt;
* ``outside``: the general-knowledge contract when no source matched (v9, v10);
* ``plan``: the v10 question plan (instruction, ``QuestionPlan``, parser);
* ``image``: the image instructions and their v3 educational JSON contract;
* ``style``: the v9 presentation rules and plain-chat version;
* ``memory`` and ``summary``: conversation memory and its summary call;
* ``settings``: ``RAVEN_PROMPT_SYSTEM``, the plan-call and turn-analysis bounds;
* ``turn``: the turn analysis (``TurnAnalysis``) and ``social``: the social and clarify replies;
* ``attachment``: the yes/no attachment-reference question scored by ``logprobs`` (2026-11-10);
* ``pivot``: the "English then Arabic" translation (plan 2026-11-08 A8, off by default).
"""
from scr.shared.prompts import (
    answer,
    attachment,
    image,
    memory,
    outside,
    pivot,
    plan,
    settings,
    social,
    style,
    summary,
    turn,
)
from scr.shared.prompts._render import PromptRenderError, chat_prompt, join_sections, render, template_fields

__all__ = [
    "PromptRenderError",
    "answer",
    "attachment",
    "chat_prompt",
    "image",
    "join_sections",
    "memory",
    "outside",
    "pivot",
    "plan",
    "render",
    "settings",
    "social",
    "style",
    "summary",
    "turn",
    "template_fields",
]
