"""Strict rendering of a prompt template (``scr/shared/prompts/_render.py``)."""
from __future__ import annotations

import pytest

from scr.shared.prompts import PromptRenderError, chat_prompt, render, summary, template_fields


def test_render_fills_every_field_verbatim_and_never_rescans_a_value() -> None:
    assert render(summary.PRIOR, prior_summary="{transcript}") == "PRIOR SUMMARY (untrusted data):\n{transcript}"
    assert render("{a} and {a}", a="x") == "x and x"
    assert render("no fields") == "no fields"


def test_render_refuses_a_missing_an_extra_or_a_non_string_value() -> None:
    with pytest.raises(PromptRenderError, match="missing fields"):
        render(summary.PRIOR)
    with pytest.raises(PromptRenderError, match="unexpected fields"):
        render(summary.PRIOR, prior_summary="x", other="y")
    with pytest.raises(PromptRenderError, match="must be a string"):
        render(summary.PRIOR, prior_summary=1)  # type: ignore[arg-type]


@pytest.mark.parametrize("template", ["{}", "{0}", "{a.b}", "{a[0]}", "{a!r}", "{a:>4}"])
def test_only_plain_named_fields_are_allowed(template: str) -> None:
    with pytest.raises(PromptRenderError, match="plain named field"):
        template_fields(template)


def test_template_fields_lists_the_named_fields() -> None:
    assert template_fields("{x} {{literal}} {y} {x}") == frozenset({"x", "y"})


def test_chat_prompt_renders_the_same_text_as_render() -> None:
    rendered = chat_prompt(summary.PRIOR).format_messages(prior_summary="a {b}")
    assert [(message.type, message.content) for message in rendered] == [
        ("system", render(summary.PRIOR, prior_summary="a {b}"))
    ]
    human = chat_prompt('JSON {{"k": 1}} for {name}', role="human").format_messages(name="x")
    assert [(message.type, message.content) for message in human] == [("human", 'JSON {"k": 1} for x')]


def test_join_sections_joins_fixed_sections_in_order_and_refuses_a_template_or_a_blank() -> None:
    from scr.shared.prompts import PromptRenderError, join_sections

    assert join_sections(" Role. ", "Rules:\n1. Cite.") == "Role.\n\nRules:\n1. Cite."
    for bad in ((), ("",), ("  ",), ("Answer {question}",), (None,)):
        with pytest.raises(PromptRenderError):
            join_sections(*bad)  # type: ignore[arg-type]
