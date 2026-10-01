"""Non-RAG system prompt domain selection."""

from __future__ import annotations

import pytest

from scr.stores.llm.prompts import system_prompt_for_domain


def test_system_prompt_selects_the_expected_domain_after_whitespace_and_case_normalization() -> None:
    academic = system_prompt_for_domain("  ACADEMIC ")
    medical = system_prompt_for_domain("medical")

    assert "academic assistant" in academic
    assert "medical multimodal assistant" in medical
    assert academic != medical


@pytest.mark.parametrize("domain", ["", "engineering", "academic\x00"])
def test_system_prompt_rejects_unsupported_domains(domain: str) -> None:
    with pytest.raises(ValueError, match="RAG_PLATFORM_DOMAIN"):
        system_prompt_for_domain(domain)
