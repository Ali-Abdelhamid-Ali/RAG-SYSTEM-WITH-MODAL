"""``scr/gpu_modal/gateway/telemetry.py``: bounded series and token metering.

Mirror of the telemetry module (``test/inventory/non_rag_inventory.py``'s 1:1
rule).  ``test_stream_meter_bounds_an_unterminated_event_instead_of_buffering_it``
and ``test_tenant_labels_are_bounded_and_reject_unsafe_identifiers`` moved here
unchanged from ``test_resilience.py`` on 2026-10-06; the gateway-level metering
and closed-label-vocabulary tests stay there because they drive the whole app.

Pure unit tests: no transport, no upstream, no ledger.  Every label used here is
drawn from the closed vocabulary ``test_resilience.py`` asserts over the whole
registry, so these samples cannot make that test fail.
"""

from __future__ import annotations

import json

import pytest
from prometheus_client import REGISTRY

from scr.gpu_modal.gateway import telemetry

TENANT = "telemetry-mirror-test"


def _sse(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


def _sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


class _Clock:
    def __init__(self, *values: float) -> None:
        self._values = list(values)

    def __call__(self) -> float:
        return self._values.pop(0)


def test_stream_meter_bounds_an_unterminated_event_instead_of_buffering_it() -> None:
    meter = telemetry.StreamMeter(origin=0.0, pool="chat", priority="interactive", tenant="t", route="chat")
    for _ in range(4):
        meter.feed(b"data: " + b"x" * (telemetry.StreamMeter.MAX_EVENT_BYTES // 2))
        assert len(meter._buffer) <= telemetry.StreamMeter.MAX_EVENT_BYTES
    # Once disabled it stays disabled for the stream, even after a boundary.
    meter.feed(b"\n\n" + _sse({"choices": [{"delta": {"content": "late"}}]}))
    assert meter.content_events == 0
    assert len(meter._buffer) == 0


def test_tenant_labels_are_bounded_and_reject_unsafe_identifiers() -> None:
    labels = telemetry.TenantLabels(limit=2)
    assert labels.label("api-gateway") == "api-gateway"
    assert labels.label("library-worker") == "library-worker"
    assert labels.label("third-service") == "other"
    assert labels.label("api-gateway") == "api-gateway"
    assert labels.label("student 42@example.org") == "invalid"
    assert labels.label(None) == "invalid"


def test_tenant_labels_reject_overlong_identifiers_without_spending_a_slot() -> None:
    labels = telemetry.TenantLabels(limit=1)
    assert labels.label("k" * 65) == telemetry.TENANT_INVALID
    assert labels.label("") == telemetry.TENANT_INVALID
    assert labels.label("k" * 64) == "k" * 64
    assert labels.label("second") == telemetry.TENANT_OVERFLOW


@pytest.mark.parametrize("usage, expected", [
    ({"prompt_tokens": 11, "completion_tokens": 7}, (11, 7)),
    ({"prompt_tokens": 5}, (5, 0)),
    ({"prompt_tokens": 0, "completion_tokens": 0}, (0, 0)),
    ({"prompt_tokens": True, "completion_tokens": 1}, None),
    ({"prompt_tokens": 1, "completion_tokens": False}, None),
    ({"prompt_tokens": -1, "completion_tokens": 1}, None),
    ({"prompt_tokens": 1.0, "completion_tokens": 1}, None),
    ({"completion_tokens": 1}, None),
    ([11, 7], None),
    (None, None),
])
def test_usage_counts_accept_only_non_negative_integers(usage, expected) -> None:
    assert telemetry.usage_counts(usage) == expected


@pytest.mark.parametrize("content, content_type, expected", [
    (b'{"usage": {"prompt_tokens": 3, "completion_tokens": 2}}', "application/json", (3, 2)),
    (b'{"usage": {"prompt_tokens": 3, "completion_tokens": 2}}', None, (3, 2)),
    (b'{"usage": {"prompt_tokens": 3, "completion_tokens": 2}}', "text/plain", None),
    (b"not json", "application/json", None),
    (b"[1, 2]", "application/json", None),
    (b"", "application/json", None),
])
def test_usage_from_json_body_parses_only_json_bodies(content: bytes, content_type, expected) -> None:
    assert telemetry.usage_from_json_body(content, content_type) == expected


def test_usage_from_json_body_does_not_parse_an_oversized_body() -> None:
    body = json.dumps({"usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode()
    padded = body[:-1] + b"," + b'"pad":"' + b"x" * telemetry.MAX_METERED_JSON_BYTES + b'"}'
    assert len(padded) > telemetry.MAX_METERED_JSON_BYTES
    assert telemetry.usage_from_json_body(padded, "application/json") is None


def test_record_usage_meters_both_kinds_or_counts_the_response_as_unmetered() -> None:
    prompt = {"tenant": TENANT, "route": "chat", "kind": "prompt"}
    completion = {"tenant": TENANT, "route": "chat", "kind": "completion"}
    unmetered = {"route": "rerank"}
    before = (_sample("gateway_tokens_total", prompt), _sample("gateway_tokens_total", completion),
              _sample("gateway_unmetered_responses_total", unmetered))

    telemetry.record_usage(tenant=TENANT, route="chat", usage=(13, 4))
    telemetry.record_usage(tenant=TENANT, route="rerank", usage=None)

    assert _sample("gateway_tokens_total", prompt) == before[0] + 13
    assert _sample("gateway_tokens_total", completion) == before[1] + 4
    assert _sample("gateway_unmetered_responses_total", unmetered) == before[2] + 1


def test_stream_meter_times_content_events_only_and_keeps_the_last_usage() -> None:
    ttft = {"pool": "hybrid", "priority": "batch"}
    gaps = {"pool": "hybrid"}
    before = (_sample("gateway_time_to_first_token_seconds_count", ttft),
              _sample("gateway_time_to_first_token_seconds_sum", ttft),
              _sample("gateway_inter_token_seconds_count", gaps))
    meter = telemetry.StreamMeter(
        origin=10.0, pool="hybrid", priority="batch", tenant=TENANT, route="chat",
        clock=_Clock(10.5, 11.0, 11.25, 12.0),
    )
    meter.feed(_sse({"choices": [{"delta": {"role": "assistant"}}]}))           # no content: not timed
    meter.feed(_sse({"choices": [{"delta": {"content": "Gla"}}]}).replace(b"\n\n", b"\r\n\r\n"))
    meter.feed(_sse({"choices": [{"delta": {"reasoning_content": "u"}}]}) + b"data: [DONE]\n\n")
    meter.feed(_sse({"choices": [{"text": "coma"}], "usage": {"prompt_tokens": 9, "completion_tokens": 3}}))

    assert meter.content_events == 3
    assert meter.usage == (9, 3)
    assert _sample("gateway_time_to_first_token_seconds_count", ttft) == before[0] + 1
    assert _sample("gateway_time_to_first_token_seconds_sum", ttft) == pytest.approx(before[1] + 1.0)
    assert _sample("gateway_inter_token_seconds_count", gaps) == before[2] + 2


def test_stream_meter_ignores_malformed_events_and_holds_a_split_event_until_its_boundary() -> None:
    meter = telemetry.StreamMeter(origin=0.0, pool="chat", priority="interactive", tenant=TENANT, route="chat",
                                  clock=lambda: 1.0)
    meter.feed(b"data: {not json}\n\n" + b"data: [1, 2]\n\n" + b": comment\n\n" + b"data:\n\n")
    assert meter.content_events == 0
    event = _sse({"choices": [{"delta": {"content": "x"}}]})
    meter.feed(event[:7])
    assert meter.content_events == 0
    meter.feed(event[7:])
    assert meter.content_events == 1
    assert meter.usage is None


@pytest.mark.parametrize("transport_result, reported", [
    ("stream_error", 1), ("close_error", 1), ("complete", 0), ("client_cancelled", 0),
])
def test_finish_records_usage_once_and_reports_only_transport_failures(transport_result: str, reported: int) -> None:
    failures: list[None] = []
    unmetered = {"route": "embedding"}
    before = _sample("gateway_unmetered_responses_total", unmetered)
    meter = telemetry.StreamMeter(origin=0.0, pool="embedding", priority="batch", tenant=TENANT, route="embedding",
                                  on_transport_failure=lambda: failures.append(None))

    meter.finish(transport_result)

    assert len(failures) == reported
    assert _sample("gateway_unmetered_responses_total", unmetered) == before + 1


def test_finish_without_a_breaker_callback_does_not_raise_on_a_transport_failure() -> None:
    telemetry.StreamMeter(origin=0.0, pool="chat", priority="interactive", tenant=TENANT, route="chat").finish("stream_error")
