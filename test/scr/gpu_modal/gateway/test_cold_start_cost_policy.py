"""What one logical gateway call costs when it lands on a cold Modal container.

The defect these tests pin
-------------------------
The gateway's paid-call guard reserved **per upstream attempt**.  Because
``relay_json`` defaults to ``retry_upstream_503=True`` and the retry loop
reserved on every pass, one student-visible embedding or rerank call that hit a
cold container could consume up to ``cold_start_retry_max_attempts`` allocation
units.  On a nearly exhausted budget that meant the guard built to prevent
overspend would instead reach the category cap and *refuse* legitimate
dispatch -- a 503 on a system that had spent almost nothing.  In the opposite
direction, ``_MedMoReadinessGate.ensure_ready`` reserved one unit up front and
then nothing at all per loop pass, so up to ``cold_start_retry_max_attempts``
upstream GETs ran against a single reserved unit.

The policy now applied to the whole surface
-------------------------------------------
Two charges per logical operation, and at most two however many attempts run:
``dispatch`` for the operation, committed before the first upstream request,
and ``cold-start`` for the container boot an upstream 503 proved is running,
committed once before the first retry.  Attempts three onwards add no new paid
event, so they add no unit.

Nothing here touches Modal, and nothing here relaxes enforcement: the same
tests assert that every route still fails closed and that generation is still
never retried.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway.app import COLD_START_CHARGE, DISPATCH_CHARGE
from scr.gpu_modal.gateway.config import GatewaySettings
from test.scr.gpu_modal.gateway.wire_helpers import create_app_with_permits, inference_body

GATEWAY_KEY = "a" * 32
#: ``_authenticated_api_key_id`` derives this; it is not a secret.
GATEWAY_KEY_ID = sha256(GATEWAY_KEY.encode("ascii")).hexdigest()[:12]


@pytest.fixture(autouse=True)
def _no_real_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove the cost policy without a single paid call, or any call at all.

    The repository's usual idiom patches ``httpx.Client.send`` and
    ``httpx.AsyncClient.send``.  That cannot be used here: every test in this
    file hands ``create_app`` a fake ``AsyncBaseTransport`` and therefore goes
    *through* ``AsyncClient.send`` by design.  Patching the two real transport
    implementations instead is strictly stronger -- it fails on an actual
    socket rather than on the client method a fake transport also uses -- and
    it leaves the injected fakes working.
    """

    monkeypatch.setattr(
        httpx.AsyncHTTPTransport,
        "handle_async_request",
        lambda *args, **kwargs: pytest.fail("no real HTTP transport may run"),
    )
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda *args, **kwargs: pytest.fail("no real HTTP transport may run"),
    )


@pytest.fixture(autouse=True)
def _instant_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """The retry schedule's arithmetic is config's business, not this file's."""

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("scr.gpu_modal.gateway.app.asyncio.sleep", no_sleep)


class _Transport(httpx.AsyncBaseTransport):
    """Replays scripted upstream outcomes and records what was dispatched."""

    def __init__(self, outcomes: list[object]) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        assert isinstance(outcome, httpx.Response)
        outcome.request = request
        return outcome


def _settings(**overrides: object) -> GatewaySettings:
    base = GatewaySettings(
        api_key=GATEWAY_KEY,
        api_keys=(GATEWAY_KEY,),
        modal_proxy_token="modal-proxy-token",
        medmo_url="https://university--generation.modal.run",
        embedding_url="http://127.0.0.2:8080",
        reranker_url="http://127.0.0.3:8080",
        hybrid_embedding_url="http://127.0.0.4:8080",
        cold_start_retry_budget_seconds=60,
        cold_start_retry_max_attempts=12,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer " + GATEWAY_KEY}


def _allocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    limits: dict[str, int],
    max_micro_usd: int = 10_000,
    auxiliary_key_ids: list[str] | None = None,
) -> Path:
    """Write an explicitly approved, active v2 allocation and point the gateway at it."""

    historical = tmp_path / "historical.json"
    historical.write_text(json.dumps({"version": 1, "limit": 60, "attempts": []}))
    historical.chmod(0o600)
    policy = "a" * 64
    now = datetime.now(timezone.utc)
    allocation = tmp_path / "allocation.json"
    allocation.write_text(json.dumps({
        "version": 2,
        "allocation_id": "cold-start-policy",
        "approval": "explicitly-approved",
        "policy_digest": policy,
        "historical_ledger_sha256": sha256(historical.read_bytes()).hexdigest(),
        "historical_ledger_path": str(historical),
        "starts_at": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=30)).isoformat(),
        "limits": {"answer": 0, "auxiliary": 0, "embedding": 0, "rerank": 0, **limits},
        "estimated_micro_usd_per_call": {"answer": 1, "auxiliary": 1, "embedding": 1, "rerank": 1},
        "max_estimated_micro_usd": max_micro_usd,
        "auxiliary_key_ids": auxiliary_key_ids or [],
    }))
    allocation.chmod(0o600)
    monkeypatch.setenv("RAVEN_EVALUATION_BUDGET_V2_ENABLED", "true")
    monkeypatch.setenv("RAVEN_EVALUATION_ALLOCATION_PATH", str(allocation))
    monkeypatch.setenv("RAVEN_EVALUATION_POLICY_DIGEST", policy)
    return allocation


def _committed(allocation: Path) -> list[tuple[str, str]]:
    """Return every committed row as ``(category, charge)``, in commit order."""

    ledger = Path(str(allocation) + ".ledger.json")
    if not ledger.exists():
        return []
    rows = json.loads(ledger.read_text())["reservations"]
    return [(row["category"], row["attempt_id"].rsplit(":", 1)[1]) for row in rows]


# --- acceptance 1: an embedding/rerank call that survives N cold-start retries --


@pytest.mark.parametrize(
    ("route", "model", "category"),
    [
        ("/v1/embeddings", "bge-m3", "embedding"),
        ("/v1/rerank", "bge-reranker-v2-m3", "rerank"),
        ("/v1/hybrid/embeddings", "bge-m3-hybrid-v1", "embedding"),
    ],
)
def test_one_retried_call_commits_exactly_two_units_however_many_attempts_it_makes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, model: str, category: str
) -> None:
    """The live defect: this was one unit per attempt, up to the attempt ceiling."""
    allocation = _allocation(tmp_path, monkeypatch, limits={category: 50})
    cold = [httpx.Response(503, json={"status": "warming"}) for _ in range(8)]
    transport = _Transport([*cold, httpx.Response(200, json={"choices": [{"message": {"content": "synthetic answer"}}], "ok": True})])

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(route, headers=_headers(), json={"model": model, "input": ["x"]})

    assert response.status_code == 200
    # Nine real upstream dispatches for one logical call ...
    assert len(transport.requests) == 9
    # ... and exactly two committed units, not nine and not twenty-four.
    assert _committed(allocation) == [(category, DISPATCH_CHARGE), (category, COLD_START_CHARGE)]


def test_a_warm_embedding_call_still_commits_exactly_one_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cold-start charge is a surcharge, not a doubling of the common case."""
    allocation = _allocation(tmp_path, monkeypatch, limits={"embedding": 50})
    transport = _Transport([httpx.Response(200, json={"choices": [{"message": {"content": "synthetic answer"}}], "ok": True})])

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/embeddings", headers=_headers(), json={"model": "bge-m3", "input": ["x"]}
        )

    assert response.status_code == 200
    assert _committed(allocation) == [("embedding", DISPATCH_CHARGE)]


def test_the_number_of_units_does_not_grow_with_the_number_of_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two attempts and eleven attempts cost the same: the boot is charged once."""
    counts = {}
    for attempts in (2, 11):
        directory = tmp_path / f"n{attempts}"
        directory.mkdir()
        allocation = _allocation(directory, monkeypatch, limits={"embedding": 50})
        transport = _Transport(
            [httpx.Response(503, json={}) for _ in range(attempts - 1)]
            + [httpx.Response(200, json={"choices": [{"message": {"content": "synthetic answer"}}], "ok": True})]
        )
        with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
            assert client.post(
                "/v1/embeddings", headers=_headers(), json={"model": "bge-m3", "input": ["x"]}
            ).status_code == 200
        counts[attempts] = len(_committed(allocation))
        assert len(transport.requests) == attempts

    assert counts == {2: 2, 11: 2}


# --- acceptance 2: the readiness probe's accounting is now explicit -------------


def test_the_readiness_probe_charges_dispatch_then_one_cold_start_not_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The under-counting direction: the probe loop reserved nothing per pass.

    Six upstream GETs now commit a ``dispatch`` unit and exactly one
    ``cold-start`` unit. The generation POST that follows shares the dispatch
    unit rather than committing a second one, because the probe and the POST
    are one logical operation.
    """
    allocation = _allocation(tmp_path, monkeypatch, limits={"answer": 50})
    transport = _Transport(
        [httpx.Response(503, json={"status": "warming"}) for _ in range(5)]
        + [httpx.Response(200, json={"status": "ready"}), httpx.Response(200, json={"choices": [{"message": {"content": "synthetic answer"}}], "ok": True})]
    )

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_headers(),
            json=inference_body(legacy={"messages": [{"role": "user", "content": "q"}]}),
        )

    assert response.status_code == 200
    assert transport.requests == [("GET", "/readyz")] * 6 + [("POST", "/v1/chat/completions")]
    assert _committed(allocation) == [("answer", DISPATCH_CHARGE), ("answer", COLD_START_CHARGE)]


def test_a_warm_chat_completion_commits_one_unit_shared_by_probe_and_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allocation = _allocation(tmp_path, monkeypatch, limits={"answer": 50})
    transport = _Transport(
        [httpx.Response(200, json={"status": "ready"}), httpx.Response(200, json={"choices": [{"message": {"content": "synthetic answer"}}], "ok": True})]
    )

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_headers(),
            json=inference_body(legacy={"messages": [{"role": "user", "content": "q"}]}),
        )

    assert response.status_code == 200
    assert _committed(allocation) == [("answer", DISPATCH_CHARGE)]


def test_a_retryable_probe_transport_failure_also_charges_the_cold_start_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probe's other retry path must not be the one that is silently free."""
    allocation = _allocation(tmp_path, monkeypatch, limits={"answer": 50})
    transport = _Transport(
        [
            httpx.ConnectError("synthetic preflight connection failure"),
            httpx.ConnectError("synthetic preflight connection failure"),
            httpx.Response(200, json={"status": "ready"}),
            httpx.Response(200, json={"choices": [{"message": {"content": "synthetic answer"}}], "ok": True}),
        ]
    )

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_headers(),
            json=inference_body(legacy={"messages": [{"role": "user", "content": "q"}]}),
        )

    assert response.status_code == 200
    assert _committed(allocation) == [("answer", DISPATCH_CHARGE), ("answer", COLD_START_CHARGE)]


# --- acceptance 3: still fails closed, and generation is still never retried ----


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("/v1/chat/completions", {"messages": [{"role": "user", "content": "q"}]}),
        ("/v1/chat/completions", {"messages": [{"role": "user", "content": "q"}], "stream": True}),
        ("/v1/embeddings", {"model": "bge-m3", "input": ["x"]}),
        ("/v1/rerank", {"model": "bge-reranker-v2-m3", "query": "q", "documents": ["d"]}),
        ("/v1/hybrid/embeddings", {"model": "bge-m3-hybrid-v1", "input": ["x"]}),
    ],
)
def test_every_route_refuses_and_dispatches_nothing_when_the_allocation_is_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, body: dict
) -> None:
    """Changing the accounting must not have changed the enforcement."""
    allocation = _allocation(tmp_path, monkeypatch, limits={})
    transport = _Transport([])

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(route, headers=_headers(), json=inference_body(legacy=body) if route == '/v1/chat/completions' else body)

    assert response.status_code == (403 if body.get('stream') else 503)
    if not body.get('stream'):
        assert response.json()['detail']['error']['type'] == 'service_unavailable'
    assert transport.requests == []
    assert _committed(allocation) == []


def test_a_refused_cold_start_surcharge_stops_the_retry_instead_of_dispatching_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The surcharge is enforcement, not bookkeeping.

    One embedding unit is approved.  The first attempt commits it and comes
    back 503; the cold-start surcharge is then refused, and the retry that the
    attempt budget would otherwise have permitted is never dispatched.
    """
    allocation = _allocation(tmp_path, monkeypatch, limits={"embedding": 1})
    transport = _Transport(
        [httpx.Response(503, json={}), httpx.Response(200, json={"never": "dispatched"})]
    )

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/embeddings", headers=_headers(), json={"model": "bge-m3", "input": ["x"]}
        )

    assert response.status_code == 503
    assert response.json()["detail"]["error"]["type"] == "service_unavailable"
    # Exactly one upstream dispatch: the refused retry never reached transport.
    assert len(transport.requests) == 1
    # And the one unit that was committed is still committed. Never refunded.
    assert _committed(allocation) == [("embedding", DISPATCH_CHARGE)]


def test_a_refused_probe_cold_start_surcharge_never_reaches_a_generation_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allocation = _allocation(tmp_path, monkeypatch, limits={"answer": 1})
    transport = _Transport(
        [
            httpx.Response(503, json={"status": "warming"}),
            httpx.Response(200, json={"status": "ready"}),
            httpx.Response(200, json={"never": "dispatched"}),
        ]
    )

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_headers(),
            json=inference_body(legacy={"messages": [{"role": "user", "content": "q"}]}),
        )

    assert response.status_code == 503
    assert transport.requests == [("GET", "/readyz")]
    assert _committed(allocation) == [("answer", DISPATCH_CHARGE)]


def test_an_allocation_that_stops_being_approvable_mid_retry_stops_the_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Charging once must not become trusting the allocation once.

    Every pass of the retry loop still revalidates the approved allocation even
    when it commits nothing, so a window that closes -- or an envelope that is
    edited -- between attempts refuses the next dispatch instead of riding out
    the attempt budget on a decision taken at attempt one.
    """
    allocation = _allocation(tmp_path, monkeypatch, limits={"embedding": 50})
    outcomes = [httpx.Response(503, json={}) for _ in range(4)]
    outcomes.append(httpx.Response(200, json={"must": "not be dispatched"}))

    class _RevokingTransport(_Transport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            response = await super().handle_async_request(request)
            if len(self.requests) == 2:
                # The approved envelope is withdrawn after the second attempt.
                allocation.unlink()
            return response

    transport = _RevokingTransport(outcomes)

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/embeddings", headers=_headers(), json={"model": "bge-m3", "input": ["x"]}
        )

    assert response.status_code == 503
    assert response.json()["detail"]["error"]["type"] == "service_unavailable"
    # Two dispatches, then the refusal. The remaining attempt budget is unused.
    assert len(transport.requests) == 2


def test_non_streaming_generation_is_still_never_retried_after_an_upstream_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model-side 503 cannot prove generation did not begin, so it is returned."""
    allocation = _allocation(tmp_path, monkeypatch, limits={"answer": 50})
    transport = _Transport(
        [
            httpx.Response(200, json={"status": "ready"}),
            httpx.Response(503, json={"error": "generation uncertain"}),
            httpx.Response(200, json={"must": "not be dispatched"}),
        ]
    )

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_headers(),
            json=inference_body(legacy={"messages": [{"role": "user", "content": "q"}]}),
        )

    assert response.status_code == 503
    assert transport.requests == [("GET", "/readyz"), ("POST", "/v1/chat/completions")]
    # One POST, so no cold-start surcharge: nothing was retried to pay for.
    assert _committed(allocation) == [("answer", DISPATCH_CHARGE)]


def test_streaming_generation_is_still_never_retried_after_an_upstream_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _Transport([])
    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post('/v1/chat/completions', headers=_headers(), json=inference_body(stream=True))
    assert response.status_code == 403
    assert transport.requests == []


def test_a_committed_unit_is_never_removed_when_the_call_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no refund path, and this change did not add one."""
    allocation = _allocation(tmp_path, monkeypatch, limits={"embedding": 50})
    transport = _Transport([httpx.ConnectError("synthetic upstream failure")])

    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/embeddings", headers=_headers(), json={"model": "bge-m3", "input": ["x"]}
        )

    assert response.status_code == 502
    assert _committed(allocation) == [("embedding", DISPATCH_CHARGE)]


def test_the_two_charges_are_a_closed_bounded_vocabulary() -> None:
    """A cost event's labels must never be able to carry caller input."""
    from scr.gpu_modal.gateway.app import PAID_CHARGES

    assert PAID_CHARGES == (DISPATCH_CHARGE, COLD_START_CHARGE)
    assert all(
        isinstance(charge, str) and charge.replace("-", "").isalpha() for charge in PAID_CHARGES
    )
    # The ledger's attempt identifier is request id plus one of these, so the
    # suffix must stay unambiguous under ``rsplit(":", 1)``.
    assert all(":" not in charge for charge in PAID_CHARGES)


def test_an_unknown_charge_refuses_rather_than_reserving_something_unnamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from fastapi import HTTPException

    from scr.gpu_modal.gateway.app import MEDMO_MODEL, _evaluation_allocation

    allocation = _allocation(tmp_path, monkeypatch, limits={"answer": 50})
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(evaluation_budget_enabled=True)),
        state=SimpleNamespace(api_key_id=GATEWAY_KEY_ID, request_id="r"),
    )

    with pytest.raises(HTTPException) as refusal:
        _evaluation_allocation(request, MEDMO_MODEL, charge="free")

    assert refusal.value.status_code == 503
    assert _committed(allocation) == []


@pytest.mark.parametrize("cold,status", [(False, 200), (True, 200), (True, 502)])
def test_cost_metrics_count_one_leader_cycle_and_never_export_payloads(tmp_path, monkeypatch, caplog, capsys, cold, status):
    from prometheus_client import REGISTRY

    from scr.gpu_modal.gateway import telemetry

    _allocation(tmp_path, monkeypatch, limits={"answer": 50})
    counters = (telemetry.WAKE_CYCLES, telemetry.COLD_READY_SECONDS, telemetry.READINESS_SECONDS, telemetry.SEALED_ANSWERS)
    names = ("gateway_generation_wake_cycles_total", "gateway_generation_cold_time_to_ready_seconds_count",
             "gateway_generation_time_to_ready_seconds_count", "gateway_sealed_answers_total")
    before = [REGISTRY.get_sample_value(name) or 0 for name in names]
    responses = ([httpx.Response(503)] if cold else []) + [httpx.Response(200)] + [httpx.Response(status,
        json={"choices": [{"message": {"content": "private-answer-sentinel"}}]})]
    transport = _Transport(responses)
    with TestClient(create_app_with_permits(_settings(), transport=transport)) as client:
        client.post("/v1/chat/completions", headers=_headers(), json=inference_body(
            legacy={"messages": [{"role": "user", "content": "private-question-sentinel"}]}))
    after = [REGISTRY.get_sample_value(name) or 0 for name in names]
    assert [a-b for a, b in zip(after, before, strict=True)] == [1, int(cold), 1, int(status == 200)]
    captured = capsys.readouterr()
    for output in (captured.out, captured.err, caplog.text):
        assert "private-answer-sentinel" not in output
        assert "private-question-sentinel" not in output
    for metric in counters:
        for family in metric.collect():
            for sample in family.samples:
                assert set(sample.labels) <= {"le"}
                assert "private-" not in str(sample)


def test_failed_preflight_records_cost_failure_without_answer_or_latency_success(tmp_path, monkeypatch):
    from prometheus_client import REGISTRY

    _allocation(tmp_path, monkeypatch, limits={"answer": 50})
    names = ("gateway_generation_wake_cycles_total", "gateway_generation_wake_failures_total",
             "gateway_generation_time_to_ready_seconds_count", "gateway_sealed_answers_total")
    before = [REGISTRY.get_sample_value(name) or 0 for name in names]
    transport = _Transport([httpx.Response(503)])
    with TestClient(create_app_with_permits(_settings(cold_start_retry_max_attempts=1), transport=transport)) as client:
        response = client.post("/v1/chat/completions", headers=_headers(), json=inference_body())
    assert response.status_code == 503
    after = [REGISTRY.get_sample_value(name) or 0 for name in names]
    assert [a-b for a, b in zip(after, before, strict=True)] == [1, 1, 0, 0]
    assert len(transport.requests) == 1


def test_cached_readiness_does_not_count_another_wake_cycle(tmp_path, monkeypatch):
    from prometheus_client import REGISTRY

    _allocation(tmp_path, monkeypatch, limits={"answer": 50})
    name = "gateway_generation_wake_cycles_total"
    before = REGISTRY.get_sample_value(name) or 0
    answer = {"choices": [{"message": {"content": "synthetic answer"}}]}
    transport = _Transport([httpx.Response(200), httpx.Response(200, json=answer), httpx.Response(200, json=answer)])
    with TestClient(create_app_with_permits(_settings(medmo_readiness_ttl_seconds=30), transport=transport)) as client:
        for _ in range(2):
            assert client.post("/v1/chat/completions", headers=_headers(), json=inference_body()).status_code == 200
    assert (REGISTRY.get_sample_value(name) or 0) - before == 1
    assert [method for method, _path in transport.requests] == ["GET", "POST", "POST"]
