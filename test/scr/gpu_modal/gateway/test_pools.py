"""Upstream pools: routes that resolve to one upstream share one admission budget.

The design property under test: moving from Phase 1 (one L4 serving SGLang,
BGE-M3 and the reranker) to Phase 2 (embedding and reranking on a separate GPU
pool) is a **configuration change only**.  The end-to-end tests below build
both phases from the same code and differ in nothing but URL settings.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import itertools

import httpx
import pytest

from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.gateway.config import GatewaySettings, plan_admission, upstream_identity

KEY = "a" * 32
AUTH = {"Authorization": "Bearer " + KEY}
QUERY_L4 = "https://query-l4.example.invalid"
RETRIEVAL_GPU = "https://retrieval-pool.example.invalid"


def _phase_one(**overrides: object) -> GatewaySettings:
    """The query overlay today: every model URL is the same co-resident service."""

    settings = GatewaySettings(
        api_key=KEY, api_keys=(KEY,), modal_proxy_token="modal-proxy-token",
        medmo_url=QUERY_L4, embedding_url=QUERY_L4, reranker_url=QUERY_L4, hybrid_embedding_url=QUERY_L4,
        pool_max_inflight=4, pool_interactive_reserve=2, max_inflight_chat=4,
        max_inflight_embedding=4, max_inflight_rerank=4,
    )
    return replace(settings, **overrides)


def _phase_two_by_config_only(settings: GatewaySettings) -> GatewaySettings:
    """Exactly the deployment change Phase 2 needs: three URL values. Nothing else."""

    return replace(
        settings, embedding_url=RETRIEVAL_GPU, reranker_url=RETRIEVAL_GPU, hybrid_embedding_url=RETRIEVAL_GPU,
    )


def test_identical_upstream_urls_form_one_pool_and_a_url_change_alone_splits_it() -> None:
    phase_one = plan_admission(_phase_one())
    assert [pool.label for pool in phase_one.pools] == ["chat+embedding+hybrid+rerank"]
    assert {label for _, label in phase_one.route_pool} == {"chat+embedding+hybrid+rerank"}

    phase_two = plan_admission(_phase_two_by_config_only(_phase_one()))
    assert [pool.label for pool in phase_two.pools] == ["chat", "embedding+hybrid+rerank"]
    assert dict(phase_two.route_pool) == {
        "chat": "chat", "embedding": "embedding+hybrid+rerank",
        "hybrid": "embedding+hybrid+rerank", "rerank": "embedding+hybrid+rerank",
    }


def test_upstream_identity_ignores_case_default_port_and_trailing_slash_but_not_host_or_path() -> None:
    assert upstream_identity("https://Query-L4.example.invalid:443/") == upstream_identity(QUERY_L4)
    assert upstream_identity(QUERY_L4) != upstream_identity(RETRIEVAL_GPU)
    assert upstream_identity(QUERY_L4 + "/v2") != upstream_identity(QUERY_L4)
    settings = _phase_one(embedding_url="https://QUERY-L4.example.invalid:443")
    assert len(plan_admission(settings).pools) == 1


def test_pool_labels_never_contain_an_upstream_url() -> None:
    for settings in (_phase_one(), _phase_two_by_config_only(_phase_one())):
        plan = plan_admission(settings)
        for pool in plan.pools:
            assert "invalid" not in pool.label and "/" not in pool.label and ":" not in pool.label
            assert pool.upstream not in repr(pool)
        assert QUERY_L4 not in repr(settings)


async def _saturate_chat_then_embed(settings: GatewaySettings, *, chats: int, priority: str | None) -> httpx.Response:
    """Hold ``chats`` real generation requests in flight, then send one embedding."""

    release = asyncio.Event()
    posted = 0

    async def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal posted
        if request.method == "GET":
            return httpx.Response(200, json={"status": "ready"})
        if request.url.path == "/v1/chat/completions":
            posted += 1
            await release.wait()
            return httpx.Response(200, json={"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}})
        return httpx.Response(200, json={"object": "list", "data": []})

    app = create_app(settings, transport=httpx.MockTransport(upstream))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
            held = [
                asyncio.create_task(client.post(
                    "/v1/chat/completions", headers=AUTH, json={"messages": [{"role": "user", "content": "q"}]},
                ))
                for _ in range(chats)
            ]
            for _ in range(200):
                if posted == chats:
                    break
                await asyncio.sleep(0.005)
            assert posted == chats
            headers = dict(AUTH)
            if priority is not None:
                headers["X-RAG-Priority"] = priority
            embedding = await client.post("/v1/embeddings", headers=headers, json={"input": ["x"]})
            release.set()
            assert {response.status_code for response in await asyncio.gather(*held)} == {200}
    return embedding


def test_phase_one_shares_one_budget_so_saturated_chat_blocks_embedding_on_the_same_gpu() -> None:
    response = asyncio.run(_saturate_chat_then_embed(_phase_one(), chats=4, priority=None))

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "1"
    assert response.headers["X-RAG-Dispatch-State"] == "not-dispatched"


def test_phase_two_is_a_config_only_change_and_yields_separate_budgets() -> None:
    response = asyncio.run(
        _saturate_chat_then_embed(_phase_two_by_config_only(_phase_one()), chats=4, priority=None)
    )

    assert response.status_code == 200


def test_in_phase_one_batch_ingestion_is_refused_at_the_ceiling_while_interactive_search_is_admitted() -> None:
    """Two generations in flight on a 4-slot pool with 2 reserved: batch out, students in."""

    batch = asyncio.run(_saturate_chat_then_embed(_phase_one(), chats=2, priority="batch"))
    interactive = asyncio.run(_saturate_chat_then_embed(_phase_one(), chats=2, priority="interactive"))

    assert batch.status_code == 429
    assert batch.headers["Retry-After"] == "5"
    assert batch.headers["X-RAG-Dispatch-State"] == "not-dispatched"
    assert interactive.status_code == 200


def test_replica_division_never_lets_replicas_jointly_exceed_a_global_budget() -> None:
    """Exhaustive over small global budgets: every accepted plan is safe when summed."""

    accepted = 0
    for capacity, reserve, replicas in itertools.product(range(2, 25), range(1, 24), range(1, 7)):
        if reserve >= capacity:
            continue
        settings = _phase_one(
            replicas=replicas, pool_max_inflight=capacity, pool_interactive_reserve=reserve,
            max_inflight_chat=max(replicas, 4), max_inflight_embedding=max(replicas, 4),
            max_inflight_rerank=max(replicas, 4), rate_limit_requests_per_minute=120,
            rate_limit_interactive_reserve_per_minute=30,
        )
        try:
            plan = plan_admission(settings)
        except ValueError:
            continue
        accepted += 1
        (pool,) = plan.pools
        assert replicas * pool.capacity <= capacity
        assert replicas * pool.batch_ceiling <= capacity - reserve
        assert replicas * pool.interactive_reserve >= reserve
        assert pool.batch_ceiling >= 1
        assert replicas * plan.rate_limit_per_minute <= 120
        assert replicas * (plan.rate_limit_per_minute - plan.rate_limit_interactive_reserve) <= 120 - 30
    assert accepted > 500


def test_the_deployed_two_replica_query_gateway_numbers() -> None:
    """After: the query overlay's Phase 1 plan with code defaults and two replicas.

    Before (one process): chat 4, embedding 16, rerank 16, hybrid 16 independent
    semaphores under a 32-request process cap -- up to 32 admitted on the one
    L4, of which ingestion embedding alone could hold 32 (embedding + hybrid).
    """

    defaults = GatewaySettings(
        api_key=KEY, api_keys=(KEY,), modal_proxy_token="t",
        medmo_url=QUERY_L4, embedding_url=QUERY_L4, reranker_url=QUERY_L4, hybrid_embedding_url=QUERY_L4,
    )
    single = plan_admission(defaults)
    (pool,) = single.pools
    assert (pool.capacity, pool.interactive_reserve, pool.batch_ceiling) == (8, 4, 4)
    assert dict(pool.route_ceilings) == {"chat": 6, "embedding": 8, "hybrid": 8, "rerank": 8}

    two = plan_admission(replace(defaults, replicas=2))
    (pool,) = two.pools
    assert (pool.capacity, pool.interactive_reserve, pool.batch_ceiling) == (4, 2, 2)
    assert dict(pool.route_ceilings) == {"chat": 3, "embedding": 4, "hybrid": 4, "rerank": 4}
    assert (two.rate_limit_per_minute, two.rate_limit_interactive_reserve) == (60, 15)


def test_pool_overrides_must_name_a_pool_the_urls_actually_form() -> None:
    phase_two = _phase_two_by_config_only(_phase_one())
    plan = plan_admission(replace(phase_two, pool_overrides=(("embedding+hybrid+rerank", 16, 4),)))
    # The gateway resolves a route's pool exactly this way at startup
    # (``app.state.route_pools`` from ``plan.route_pool`` and ``plan.pools``).
    pools = {pool.label: pool for pool in plan.pools}
    route_pool = dict(plan.route_pool)
    retrieval = pools[route_pool["rerank"]]
    assert (retrieval.capacity, retrieval.interactive_reserve) == (16, 4)
    assert pools[route_pool["chat"]].capacity == 4

    # The same override against the Phase 1 topology names no existing pool.
    with pytest.raises(ValueError, match="do not form"):
        plan_admission(replace(_phase_one(), pool_overrides=(("embedding+hybrid+rerank", 16, 4),)))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"pool_interactive_reserve": 4}, "reserve must be at least 1 and below capacity"),
        ({"replicas": 3}, "leaves batch no slot"),
        ({"replicas": 17}, "GATEWAY_REPLICAS"),
        ({"replicas": 2, "max_inflight_chat": 1}, "at least GATEWAY_REPLICAS"),
        ({"rate_limit_interactive_reserve_per_minute": 120}, "leave batch at least one"),
    ],
)
def test_plans_that_could_starve_batch_or_exceed_the_budget_are_refused(overrides: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        plan_admission(_phase_one(**overrides))


def test_three_hundred_simultaneous_interactive_requests_are_admitted_or_queued_never_refused() -> None:
    """Capacity plan 2026-11-09 (phase 2): the production numbers admit a burst of 300.

    One shared pool of 400 with a per-route ceiling of 320: 300 generations
    are admitted at once, and the rest of a larger burst waits in the bounded
    queue for a released slot instead of a 503.
    """
    from scr.gpu_modal.gateway.admission import PoolAdmission
    from scr.gpu_modal.gateway.config import PRIORITY_INTERACTIVE

    settings = _phase_one(
        max_inflight_requests=400, pool_max_inflight=400, pool_interactive_reserve=100,
        max_inflight_chat=320, max_inflight_embedding=320, max_inflight_rerank=320,
        pool_queue_max_waiters=400, pool_queue_wait_seconds=60.0,
    )
    (plan,) = plan_admission(settings).pools

    async def scenario() -> None:
        pool = PoolAdmission(
            plan, max_waiters=settings.pool_queue_max_waiters, wait_seconds=settings.pool_queue_wait_seconds,
            batch_retry_after=settings.batch_retry_after_seconds,
        )
        burst = await asyncio.gather(*(pool.acquire("chat", PRIORITY_INTERACTIVE) for _ in range(300)))
        assert (len(burst), pool.inflight, pool.queue_depth) == (300, 300, 0)
        more = [await pool.acquire("chat", PRIORITY_INTERACTIVE) for _ in range(20)]
        # The route ceiling (320) is reached; the next ones queue, not refuse.
        queued = [asyncio.create_task(pool.acquire("chat", PRIORITY_INTERACTIVE)) for _ in range(30)]
        await asyncio.sleep(0)
        assert pool.queue_depth == 30
        # Retrieval for other questions still has its room in the same pool.
        search = await pool.acquire("embedding", PRIORITY_INTERACTIVE)
        for slot in burst[:30]:
            slot.release()
        admitted = await asyncio.wait_for(asyncio.gather(*queued), timeout=1)
        assert (len(admitted), pool.queue_depth) == (30, 0)
        for slot in [*burst[30:], *more, *admitted, search]:
            slot.release()
        assert pool.inflight == 0

    asyncio.run(scenario())
