"""Mirror of ``scr/integrations/model_gateway_readiness.py``.

Every request goes to an ``httpx.MockTransport`` or, for the wake path, to
the real gateway application in process (``httpx.ASGITransport``) whose
upstream is a recording fake; no Modal app, socket or ledger is reached.  The
properties pinned here are the ones the first-question fixes rely on: the probe
is a bare ``GET /readyz?probe=upstream`` (no body, no credential, no student
text), only a 503 ``not_ready`` with a closed circuit counts as a cold start,
the wake-on-open is deduplicated, singleflight and rate-limited, and it still
reaches the upstream although the gateway's plain ``/readyz`` is shallow.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from scr.integrations import model_gateway_readiness as readiness_module
from scr.integrations.model_gateway_readiness import (
    ModelGatewayReadiness,
    ModelGatewayWarmer,
    WakeOnOpenSettings,
    classify_readiness_response,
    readiness_url,
)

POOL = "chat+embedding+hybrid+rerank"


def _pools(upstream: str, circuit: str = "closed") -> dict:
    return {"status": "not_ready", "pools": {POOL: {"upstream": upstream, "circuit": circuit}}}


@pytest.mark.parametrize(("status", "payload", "expected"), [
    (200, {"status": "ready", "pools": {POOL: {"upstream": "ready", "circuit": "closed"}}}, "ready"),
    # Probing disabled at the gateway: it reports unverified with 200.
    (200, {"status": "ready", "pools": {POOL: {"upstream": "unverified", "circuit": "closed"}}}, "ready"),
    (503, _pools("not_ready"), "starting"),
    (503, _pools("not_ready", circuit="half_open"), "starting"),
    (503, _pools("circuit_open", circuit="open"), "unavailable"),
    (503, _pools("not_ready", circuit="open"), "unavailable"),
    (503, {"status": "not_ready"}, "unknown"),
    (503, None, "unknown"),
    (503, {"pools": {POOL: "garbage"}}, "unknown"),
    (500, _pools("not_ready"), "unknown"),
    (401, {"detail": "unauthorized"}, "unknown"),
])
def test_only_a_reachable_booting_upstream_counts_as_a_cold_start(status, payload, expected) -> None:
    assert classify_readiness_response(status, payload) == expected


@pytest.mark.parametrize("bad", [
    "ftp://gateway.internal", "http://user:secret@gateway.internal", "http://gateway.internal?x=1",
    "http://gateway.internal#frag", "", "not a url",
])
def test_the_readiness_url_refuses_a_credentialed_or_malformed_base(bad) -> None:
    with pytest.raises(ValueError):
        readiness_url(bad)


def test_the_readiness_url_is_the_base_plus_readyz() -> None:
    """The base, the readiness path and the explicit upstream probe the gateway requires to wake Modal."""
    assert readiness_url("http://gateway.internal:8000/") == "http://gateway.internal:8000/readyz?probe=upstream"
    assert readiness_url("https://gateway.internal/base") == "https://gateway.internal/base/readyz?probe=upstream"


def test_the_probe_is_a_bare_unauthenticated_get_with_no_body() -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(503, json=_pools("not_ready"))

    async def scenario() -> str:
        probe = ModelGatewayReadiness(
            gateway_url="http://gateway.internal:8000",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        try:
            return await probe.state()
        finally:
            await probe.close()

    assert asyncio.run(scenario()) == "starting"
    assert len(seen) == 1
    request = seen[0]
    assert (request.method, str(request.url)) == ("GET", "http://gateway.internal:8000/readyz?probe=upstream")
    assert request.content == b""
    lowered = {name.lower() for name in request.headers}
    assert not lowered & {"authorization", "signature", "signature-input", "content-digest", "x-raven-purpose"}


@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), RuntimeError("boom")])
def test_an_unreachable_gateway_is_unknown_never_an_exception(failure) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise failure

    async def scenario() -> str:
        probe = ModelGatewayReadiness(
            gateway_url="http://gateway.internal:8000",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        try:
            return await probe.state()
        finally:
            await probe.close()

    assert asyncio.run(scenario()) == "unknown"


def test_a_non_json_answer_is_classified_by_status_only() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>ok</html>")

    async def scenario() -> str:
        probe = ModelGatewayReadiness(
            gateway_url="http://gateway.internal:8000",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        try:
            return await probe.state()
        finally:
            await probe.close()

    assert asyncio.run(scenario()) == "ready"


_VERIFIED = {"status": "ready", "verified": True, "pools": {POOL: {"upstream": "ready", "circuit": "closed"}}}


@pytest.mark.parametrize(("status", "payload", "expected"), [
    (200, _VERIFIED, True),
    (200, {**_VERIFIED, "verified": False}, False),
    (200, {**_VERIFIED, "verified": "true"}, False),
    (200, {"status": "ready", "verified": True, "pools": {POOL: {"upstream": "unverified"}}}, False),
    # The gateway may not probe at all (evaluation ledger on): nothing more
    # can be learned, so this is as much proof as there is.
    (200, {"status": "ready", "verified": False, "pools": {POOL: {"upstream": "unverified"}}}, True),
    (200, {"status": "ready", "verified": False, "pools": {POOL: {"upstream": "unverified"}, "b": {"upstream": "ready"}}}, False),
    (200, {"status": "ready", "pools": {POOL: {"upstream": "unverified"}}}, False),
    (200, {"status": "ready", "verified": True, "pools": {}}, False),
    (200, {"status": "ready", "verified": True, "pools": {POOL: "ready"}}, False),
    (200, {"status": "ready", "pools": {POOL: {"upstream": "ready"}}}, False),
    (200, None, False),
    (503, {**_VERIFIED, "status": "not_ready"}, False),
])
def test_only_a_probed_all_ready_answer_is_verified(status, payload, expected) -> None:
    assert readiness_module.is_verified_ready(status, payload) is expected


@pytest.mark.parametrize(("response", "plain", "strict"), [
    (httpx.Response(200, json=_VERIFIED), "ready", "ready"),
    (httpx.Response(200, json={**_VERIFIED, "verified": False}), "ready", "starting"),
    (httpx.Response(200, content=b"<html>ok</html>"), "ready", "starting"),
    (httpx.Response(200, json={"status": "ready", "verified": False, "pools": {POOL: {"upstream": "unverified", "circuit": "closed"}}}), "ready", "ready"),
    (httpx.Response(503, json=_pools("not_ready")), "starting", "starting"),
    (httpx.Response(503, json=_pools("not_ready", circuit="open")), "unavailable", "unavailable"),
    (httpx.Response(500, json={}), "unknown", "unknown"),
])
def test_a_caller_that_saw_the_model_cold_can_demand_a_verified_ready(response, plain, strict) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return response

    async def scenario(require_verified: bool) -> str:
        probe = ModelGatewayReadiness(
            gateway_url="http://gateway.internal:8000",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        try:
            return await probe.state(require_verified=require_verified)
        finally:
            await probe.close()

    assert asyncio.run(scenario(False)) == plain
    assert asyncio.run(scenario(True)) == strict


def test_an_unreachable_gateway_is_unknown_even_to_a_caller_that_demands_proof() -> None:
    """The dispatcher proceeds on ``unknown``: a gateway that is down is not a cold model."""

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async def scenario() -> str:
        probe = ModelGatewayReadiness(
            gateway_url="http://gateway.internal:8000",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        try:
            return await probe.state(require_verified=True)
        finally:
            await probe.close()

    assert asyncio.run(scenario()) == "unknown"


def test_wake_on_open_settings_are_strict(monkeypatch) -> None:
    monkeypatch.delenv("RAVEN_CHAT_WAKE_ON_OPEN", raising=False)
    assert WakeOnOpenSettings.from_environment().enabled is True
    monkeypatch.setenv("RAVEN_CHAT_WAKE_ON_OPEN", "false")
    assert WakeOnOpenSettings.from_environment().enabled is False
    monkeypatch.setenv("RAVEN_CHAT_WAKE_ON_OPEN", "1")
    with pytest.raises(ValueError, match="RAVEN_CHAT_WAKE_ON_OPEN must be true or false"):
        WakeOnOpenSettings.from_environment()
    monkeypatch.setenv("RAVEN_CHAT_WAKE_ON_OPEN", "true")
    monkeypatch.setenv("RAVEN_CHAT_WAKE_ON_OPEN_COOLDOWN_SECONDS", "5")
    with pytest.raises(ValueError, match="COOLDOWN"):
        WakeOnOpenSettings.from_environment()


class _CountingReadiness:
    def __init__(self, *, block: asyncio.Event | None = None) -> None:
        self.calls = 0
        self.closed = False
        self._block = block

    async def state(self) -> str:
        self.calls += 1
        if self._block is not None:
            await self._block.wait()
        return "starting"

    async def close(self) -> None:
        self.closed = True


def test_the_warmer_dedupes_per_conversation_singleflights_and_rate_limits() -> None:
    now = [100.0]
    readiness = _CountingReadiness()
    warmer = ModelGatewayWarmer(
        readiness=readiness,  # type: ignore[arg-type]
        settings=WakeOnOpenSettings(enabled=True, conversation_cooldown_seconds=300, global_interval_seconds=5),
        clock=lambda: now[0],
    )
    a = {"owner_user_id": "student-a", "site": "raven.localhost", "channel_id": "thread-a"}
    b = {"owner_user_id": "student-b", "site": "raven.localhost", "channel_id": "thread-b"}

    async def scenario() -> list[bool]:
        results = [warmer.wake(**a)]
        await asyncio.sleep(0)
        results.append(warmer.wake(**a))           # same conversation inside the cooldown
        now[0] += 1
        results.append(warmer.wake(**b))           # another conversation inside the global interval
        now[0] += 5
        results.append(warmer.wake(**b))           # interval passed: allowed
        await asyncio.sleep(0)
        now[0] += 299
        results.append(warmer.wake(**a))           # 305 s after the first: cooldown passed
        await asyncio.sleep(0)
        await warmer.close()
        return results

    assert asyncio.run(scenario()) == [True, False, False, True, True]
    assert readiness.calls == 3
    assert readiness.closed is True


def test_a_wake_in_flight_absorbs_every_other_wake_and_close_cancels_it() -> None:
    block = asyncio.Event()
    readiness = _CountingReadiness(block=block)
    now = [0.0]
    warmer = ModelGatewayWarmer(
        readiness=readiness,  # type: ignore[arg-type]
        settings=WakeOnOpenSettings(enabled=True, conversation_cooldown_seconds=30, global_interval_seconds=1),
        clock=lambda: now[0],
    )

    async def scenario() -> list[bool]:
        first = warmer.wake(owner_user_id="a", site="s", channel_id="c1")
        await asyncio.sleep(0)
        now[0] += 10
        second = warmer.wake(owner_user_id="b", site="s", channel_id="c2")
        await warmer.close()
        return [first, second]

    assert asyncio.run(scenario()) == [True, False]
    assert readiness.calls == 1 and readiness.closed


def test_a_disabled_warmer_or_one_outside_a_loop_does_nothing() -> None:
    readiness = _CountingReadiness()
    disabled = ModelGatewayWarmer(
        readiness=readiness, settings=WakeOnOpenSettings(enabled=False),  # type: ignore[arg-type]
    )
    assert disabled.wake(owner_user_id="a", site="s", channel_id="c") is False
    enabled = ModelGatewayWarmer(readiness=readiness)  # type: ignore[arg-type]
    # No running event loop (a sync caller): nothing is scheduled, nothing raises.
    assert enabled.wake(owner_user_id="a", site="s", channel_id="c") is False
    assert readiness.calls == 0


def test_the_warmer_bounds_its_memory_of_woken_conversations() -> None:
    now = [0.0]
    readiness = _CountingReadiness()
    warmer = ModelGatewayWarmer(
        readiness=readiness,  # type: ignore[arg-type]
        settings=WakeOnOpenSettings(enabled=True, conversation_cooldown_seconds=300, global_interval_seconds=1),
        clock=lambda: now[0],
        max_tracked=2,
    )

    async def scenario() -> None:
        for index in range(4):
            now[0] += 2
            assert warmer.wake(owner_user_id="o", site="s", channel_id=f"c{index}")
            await asyncio.sleep(0)
        await warmer.close()

    asyncio.run(scenario())
    assert len(warmer._woken) == 2


def test_the_module_logs_no_conversation_identifier(caplog) -> None:
    import logging

    now = [0.0]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json=_pools("not_ready"))

    readiness = ModelGatewayReadiness(
        gateway_url="http://gateway.internal:8000",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    warmer = ModelGatewayWarmer(readiness=readiness, clock=lambda: now[0])

    async def scenario() -> None:
        assert warmer.wake(owner_user_id="student-7781@university.invalid", site="raven.localhost", channel_id="thread-secret")
        await asyncio.sleep(0.05)
        await warmer.close()

    with caplog.at_level(logging.INFO, logger=readiness_module.LOGGER.name):
        asyncio.run(scenario())
    rendered = " ".join(record.getMessage() for record in caplog.records)
    assert "model_gateway_readiness outcome=starting" in rendered
    assert "student-7781" not in rendered and "thread-secret" not in rendered and "gateway.internal" not in rendered


# --- wake-on-open through the real gateway ------------------------------------------

_CHAT_UPSTREAM = "https://chat-pool.example.invalid"
_RETRIEVAL_UPSTREAM = "https://retrieval-pool.example.invalid"


class _RecordingUpstream(httpx.AsyncBaseTransport):
    """The Modal side of the gateway: records every request, answers "booting"."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.host, request.url.path))
        if request.url.path == "/readyz":
            return httpx.Response(503, json={"status": "loading"})
        return httpx.Response(200, json={"status": "ok"})


async def _through_the_gateway(action) -> list[tuple[str, str, str]]:
    from dataclasses import replace

    from scr.gpu_modal.gateway.app import create_app
    from scr.gpu_modal.gateway.config import GatewaySettings

    # The dataclass defaults, so GATEWAY_READYZ_PROBE_UPSTREAMS is at its
    # shipped default (false): a plain /readyz contacts nothing.
    settings = replace(
        GatewaySettings(
            api_key="a" * 32, modal_proxy_token="modal-proxy-token",
            medmo_url=_CHAT_UPSTREAM, embedding_url=_RETRIEVAL_UPSTREAM, reranker_url=_RETRIEVAL_UPSTREAM,
        ),
        api_keys=("a" * 32,),
    )
    assert settings.readyz_probe_upstreams is False
    upstream = _RecordingUpstream()
    gateway = create_app(settings, transport=upstream)
    async with gateway.router.lifespan_context(gateway):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway))
        await action(client)
        await client.aclose()
    return upstream.requests


def test_wake_on_open_still_wakes_the_model_through_a_shallow_by_default_gateway() -> None:
    outcome: list[str] = []

    async def wake(client: httpx.AsyncClient) -> None:
        readiness = ModelGatewayReadiness(gateway_url="http://gateway.internal:8000", http_client=client)
        warmer = ModelGatewayWarmer(readiness=readiness)
        assert warmer.wake(owner_user_id="o", site="s", channel_id="c")
        await warmer._inflight
        outcome.append(await readiness.state())

    requests = asyncio.run(_through_the_gateway(wake))
    # The wake reached the chat pool's /readyz on the upstream (the cache
    # absorbed the second, dispatcher-style state() call) ...
    assert ("GET", "chat-pool.example.invalid", "/readyz") in requests
    assert len(requests) == 2  # one probe per pool, then the gateway's cache
    # ... and the booting upstream is reported as a cold start, not "ready".
    assert outcome == ["starting"]


def test_a_plain_readyz_through_the_same_gateway_contacts_no_upstream() -> None:
    async def poll(client: httpx.AsyncClient) -> None:
        for _ in range(3):
            response = await client.get("http://gateway.internal:8000/readyz")
            assert response.status_code == 200
            assert response.json()["verified"] is False
        assert (await client.get("http://gateway.internal:8000/healthz")).status_code == 200

    assert asyncio.run(_through_the_gateway(poll)) == []


def test_the_sync_probe_needs_a_verified_ready_and_never_raises() -> None:
    import httpx

    from scr.integrations.model_gateway_readiness import SyncModelGatewayReadiness

    def client(status, payload=None, error=None):
        def handler(request):
            assert request.url.path == "/readyz" and request.url.query == b"probe=upstream"
            if error is not None:
                raise error
            return httpx.Response(status, json=payload)
        return httpx.Client(transport=httpx.MockTransport(handler))

    verified = {"verified": True, "pools": {"query": {"upstream": "ready"}}}
    unverified = {"verified": False, "pools": {"query": {"upstream": "ready"}}}
    booting = {"pools": {"query": {"upstream": "not_ready", "circuit": "closed"}}}
    url = "https://gateway:8443"
    assert SyncModelGatewayReadiness(gateway_url=url, http_client=client(200, verified))() == "ready"
    assert SyncModelGatewayReadiness(gateway_url=url, http_client=client(200, unverified))() == "starting"
    assert SyncModelGatewayReadiness(gateway_url=url, http_client=client(503, booting))() == "starting"
    failing = client(0, error=httpx.ConnectError("down"))
    assert SyncModelGatewayReadiness(gateway_url=url, http_client=failing)() == "unknown"


def test_only_a_plain_ready_is_reused_and_only_for_its_window() -> None:
    """Plan 2026-11-11 wave 2.3: starting and verified questions always ask."""

    answers = [200, 200, 503, 200]
    seen: list[int] = []
    now = [0.0]

    async def handler(request: httpx.Request) -> httpx.Response:
        status = answers.pop(0)
        seen.append(status)
        return httpx.Response(status, json=_VERIFIED if status == 200 else _pools("not_ready"))

    async def scenario() -> list[str]:
        probe = ModelGatewayReadiness(
            gateway_url="http://gateway.internal:8000", ready_cache_seconds=5, clock=lambda: now[0],
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        try:
            states = [await probe.state()]                          # asks: ready, cached for 5 s
            states.append(await probe.state())                      # reused, no request
            states.append(await probe.state(require_verified=True))  # always asks
            now[0] = 6.0
            states.append(await probe.state())                      # expired: asks, starting (503)
            states.append(await probe.state())                      # starting is never cached: asks
            return states
        finally:
            await probe.close()

    assert asyncio.run(scenario()) == ["ready", "ready", "ready", "starting", "ready"]
    assert seen == [200, 200, 503, 200]


def test_the_ready_cache_defaults_off_and_is_bounded(monkeypatch) -> None:
    from scr.integrations.model_gateway_readiness import ready_cache_seconds_from_environment

    monkeypatch.delenv("RAVEN_MODEL_READINESS_READY_CACHE_SECONDS", raising=False)
    assert ready_cache_seconds_from_environment() == 0.0
    monkeypatch.setenv("RAVEN_MODEL_READINESS_READY_CACHE_SECONDS", "11")
    with pytest.raises(ValueError):
        ready_cache_seconds_from_environment()
