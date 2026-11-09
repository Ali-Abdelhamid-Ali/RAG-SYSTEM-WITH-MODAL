"""``RAG_API_THREADS``: the API's worker-thread budget (capacity plan 2026-11-09)."""

from __future__ import annotations

import anyio
import pytest

from scr.shared.thread_budget import API_THREADS_ENV, ApiThreadSettings


def test_unset_keeps_anyios_forty_and_a_value_resizes_the_running_loop() -> None:
    assert API_THREADS_ENV == "RAG_API_THREADS"
    assert ApiThreadSettings.from_environment({}) == ApiThreadSettings(40)

    async def scenario() -> int:
        ApiThreadSettings.from_environment({"RAG_API_THREADS": " 64 "}).install()
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert anyio.run(scenario) == 64


@pytest.mark.parametrize("value", ["0", "1025", "many", "2.5"])
def test_an_out_of_range_thread_budget_refuses_startup(value: str) -> None:
    with pytest.raises(RuntimeError, match="RAG_API_THREADS"):
        ApiThreadSettings.from_environment({"RAG_API_THREADS": value})
