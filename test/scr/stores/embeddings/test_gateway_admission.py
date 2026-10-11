"""The client half of the gateway admission contract (docs/env-contract.md §5.22a)."""

from __future__ import annotations

import httpx
import pytest

from scr.stores.embeddings.gateway_admission import (
    MAX_RETRY_AFTER_SECONDS,
    GatewayRefusedBeforeDispatch,
    batch_priority_headers,
    parse_retry_after_seconds,
    refusal_before_dispatch,
)


def test_batch_priority_is_exactly_one_lowercase_header() -> None:
    assert batch_priority_headers() == {"X-RAG-Priority": "batch"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [("3", 3), (" 15 ", 15), ("0", 0), ("999999", MAX_RETRY_AFTER_SECONDS), (None, None), ("", None),
     ("-1", None), ("1.5", None), ("Wed, 21 Oct 2026 07:28:00 GMT", None), ("٣", None), ("1234567", None)],
)
def test_retry_after_accepts_only_bounded_delay_seconds(value, expected) -> None:
    assert parse_retry_after_seconds(value) == expected


@pytest.mark.parametrize("status", [429, 503])
def test_only_a_marked_429_or_503_is_a_refusal_before_dispatch(status: int) -> None:
    marked = httpx.Headers({"X-RAG-Dispatch-State": "not-dispatched", "Retry-After": "4"})
    assert refusal_before_dispatch(status, marked) == (status, 4)
    assert refusal_before_dispatch(status, httpx.Headers({"Retry-After": "4"})) is None
    assert refusal_before_dispatch(status, httpx.Headers({"X-RAG-Dispatch-State": "dispatched"})) is None


@pytest.mark.parametrize("status", [200, 400, 500, 502, 504])
def test_the_marker_on_any_other_status_proves_nothing(status: int) -> None:
    assert refusal_before_dispatch(status, httpx.Headers({"X-RAG-Dispatch-State": "not-dispatched"})) is None


def test_the_header_lookup_is_case_insensitive() -> None:
    headers = httpx.Headers({"x-rag-dispatch-state": "not-dispatched"})
    assert refusal_before_dispatch(503, headers) == (503, None)


def test_the_refusal_carries_its_status_and_delay() -> None:
    error = GatewayRefusedBeforeDispatch("busy", status_code=429, retry_after_seconds=2)
    assert (error.status_code, error.retry_after_seconds, str(error)) == (429, 2, "busy")
