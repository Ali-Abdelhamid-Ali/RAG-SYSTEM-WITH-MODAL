"""Strict ``str.format`` rendering of a prompt template (missing or extra field raises)."""
from __future__ import annotations

from string import Formatter
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from langchain_core.prompts import ChatPromptTemplate

__all__ = ["PromptRenderError", "chat_prompt", "join_sections", "render", "template_fields"]


class PromptRenderError(ValueError):
    """A template or a render call breaks the prompt contract."""


def template_fields(template: str) -> frozenset[str]:
    """The named ``{field}`` placeholders of a template.

    Only plain named fields are allowed: no positional ``{}``, attribute or
    index access, conversion or format spec.
    """
    fields: set[str] = set()
    for _, name, spec, conversion in Formatter().parse(template):
        if name is None:
            continue
        if not name.isidentifier() or spec or conversion:
            raise PromptRenderError(f"prompt field {{{name}}} must be a plain named field")
        fields.add(name)
    return frozenset(fields)


def render(template: str, /, **values: str) -> str:
    """Fill every field of ``template``; a missing or an extra value raises.

    Values are inserted verbatim (``str.format`` never re-scans them), so a
    value that itself contains ``{name}`` is safe.
    """
    expected = template_fields(template)
    given = frozenset(values)
    if given != expected:
        raise PromptRenderError(
            f"prompt template: missing fields {sorted(expected - given)}, "
            f"unexpected fields {sorted(given - expected)}"
        )
    for name, value in values.items():
        if not isinstance(value, str):
            raise PromptRenderError(f"prompt field {name} must be a string")
    return template.format(**values)


def join_sections(*sections: str) -> str:
    """One prompt from short named sections, in order, separated by a blank line.

    Every section must be a non-empty string with no placeholder: a section is
    fixed text, and the data a prompt carries goes in the user message.
    """
    for section in sections:
        if not isinstance(section, str) or not section.strip():
            raise PromptRenderError("prompt section must be a non-empty string")
        if template_fields(section):
            raise PromptRenderError("prompt section must not carry a template field")
    if not sections:
        raise PromptRenderError("a prompt needs at least one section")
    return "\n\n".join(section.strip() for section in sections)


def chat_prompt(template: str, /, *, role: str = "system") -> "ChatPromptTemplate":
    """A one-message LangChain template of a prompt (f-string format).

    For the planned LangGraph flow; production code does not use it yet.
    ``langchain_core`` is imported lazily, here only.
    """
    from langchain_core.prompts import ChatPromptTemplate

    template_fields(template)
    return ChatPromptTemplate.from_messages([(role, template)], template_format="f-string")
