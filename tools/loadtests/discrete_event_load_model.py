#!/usr/bin/env python3
"""A deliberately synthetic, stdlib-only capacity model for this repository.

This is a virtual-time discrete-event simulation.  It does not start the RAG
application, Docker, Qdrant, Modal, an LLM, or any real database.  Its purpose
is to make queueing assumptions inspectable, not to benchmark Raven, a chat
service, or production infrastructure.
"""

from __future__ import annotations

import heapq
import json
import math
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Iterable


ARRIVAL_HORIZON_SECONDS = 120.0
DRAIN_SECONDS = 120.0
ERP_RATE_PER_SECOND = 1.0
ERP_SERVICE_SECONDS = 0.050
TOTAL_WORKERS = 8
AI_EXTERNAL_CAPACITY = 6
SHARED_QUEUE_CAPACITY = 512
AI_QUEUE_CAPACITY = 384
ERP_QUEUE_CAPACITY = 128
AI_RATES = (0.2, 0.5, 3500 / 600, 3500 / 300, 3500 / 60)
AI_SERVICE_SCENARIOS = (5.0, 20.0, 60.0)


@dataclass(frozen=True)
class Job:
    kind: str
    arrived_at: float
    sequence: int


@dataclass
class Pool:
    workers: int
    busy_workers: int = 0
    queue: Deque[Job] = field(default_factory=deque)


@dataclass
class Model:
    name: str
    description: str
    pools: dict[str, Pool]
    queue_limits: dict[str, int]
    shared_workers: bool
    # An async dispatcher is intentionally modeled as zero-cost.  With the
    # same queues and capacities as isolated pools, it must not create speed.
    async_dispatch: bool = False


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = math.ceil(fraction * len(ordered)) - 1
    return round(ordered[max(0, min(index, len(ordered) - 1))], 6)


def summarize(values: list[float]) -> dict[str, float | int | None]:
    return {
        "count": len(values),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "mean": round(sum(values) / len(values), 6) if values else None,
    }


def make_models() -> list[Model]:
    return [
        Model(
            name="shared_8_workers",
            description=(
                "One work-conserving shared queue/pool of eight workers. AI is "
                "also limited to six concurrent external calls, matching the other models."
            ),
            pools={"shared": Pool(workers=TOTAL_WORKERS)},
            queue_limits={"shared": SHARED_QUEUE_CAPACITY},
            shared_workers=True,
        ),
        Model(
            name="isolated_6_ai_2_erp",
            description=(
                "Six AI workers and two ERP workers, with separate bounded queues. "
                "AI external concurrency is six."
            ),
            pools={"AI": Pool(workers=6), "ERP": Pool(workers=2)},
            queue_limits={"AI": AI_QUEUE_CAPACITY, "ERP": ERP_QUEUE_CAPACITY},
            shared_workers=False,
        ),
        Model(
            name="async_orchestrator_6_ai_2_erp",
            description=(
                "A zero-cost asynchronous dispatcher with the same six AI workers, "
                "two ERP workers, queue limits, and six-call external cap as isolated. "
                "It is included to show that async dispatch alone adds no model capacity."
            ),
            pools={"AI": Pool(workers=6), "ERP": Pool(workers=2)},
            queue_limits={"AI": AI_QUEUE_CAPACITY, "ERP": ERP_QUEUE_CAPACITY},
            shared_workers=False,
            async_dispatch=True,
        ),
    ]


def eligible(model: Model, pool_key: str, job: Job, active_ai: int) -> bool:
    pool = model.pools[pool_key]
    if pool.busy_workers >= pool.workers:
        return False
    return job.kind != "AI" or active_ai < AI_EXTERNAL_CAPACITY


def dispatch(
    model: Model,
    now: float,
    completions: list[tuple[float, int, Job, str, float]],
    service_seconds: dict[str, float],
    active_ai: int,
    completion_sequence: int,
    started: dict[str, int],
    waits: dict[str, list[float]],
) -> tuple[int, int]:
    """Start every eligible queued job using eligible-FCFS.

    Eligible-FCFS preserves arrival order among jobs that can start, while
    allowing an ERP job to use an idle shared worker if an earlier AI job is
    blocked solely by the common external-call cap.  This avoids inventing
    head-of-line blocking as a property of a shared architecture.
    """
    made_progress = True
    while made_progress:
        made_progress = False
        for pool_key, pool in model.pools.items():
            while pool.busy_workers < pool.workers and pool.queue:
                chosen_index = next(
                    (
                        index
                        for index, job in enumerate(pool.queue)
                        if eligible(model, pool_key, job, active_ai)
                    ),
                    None,
                )
                if chosen_index is None:
                    break
                job = pool.queue[chosen_index]
                del pool.queue[chosen_index]
                pool.busy_workers += 1
                if job.kind == "AI":
                    active_ai += 1
                started[job.kind] += 1
                completion_sequence += 1
                heapq.heappush(
                    completions,
                    (
                        now + service_seconds[job.kind],
                        completion_sequence,
                        job,
                        pool_key,
                        now - job.arrived_at,
                    ),
                )
                made_progress = True
    return active_ai, completion_sequence


def scheduled_arrivals(rate: float, kind: str, sequence_start: int) -> Iterable[tuple[float, int, Job]]:
    sequence = sequence_start
    index = 0
    while True:
        at = index / rate
        if at >= ARRIVAL_HORIZON_SECONDS - 1e-12:
            return
        # At a tied timestamp ERP is inserted before AI. It only changes a
        # deterministic tie-break, and is recorded in the report.
        priority = 1 if kind == "ERP" else 2
        yield at, priority, Job(kind=kind, arrived_at=at, sequence=sequence)
        sequence += 1
        index += 1


def run_case(model_template: Model, ai_rate: float, ai_service: float) -> dict:
    # Build fresh pools; templates are never reused for mutable state.
    model = make_models()[[item.name for item in make_models()].index(model_template.name)]
    service_seconds = {"AI": ai_service, "ERP": ERP_SERVICE_SECONDS}
    arrivals: list[tuple[float, int, int, Job]] = []
    sequence = 0
    for at, priority, job in scheduled_arrivals(ERP_RATE_PER_SECOND, "ERP", sequence):
        heapq.heappush(arrivals, (at, priority, job.sequence, job))
        sequence = job.sequence + 1
    for at, priority, job in scheduled_arrivals(ai_rate, "AI", sequence):
        heapq.heappush(arrivals, (at, priority, job.sequence, job))
        sequence = job.sequence + 1

    completions: list[tuple[float, int, Job, str, float]] = []
    completion_sequence = 0
    active_ai = 0
    admitted = {"AI": 0, "ERP": 0}
    rejected = {"AI": 0, "ERP": 0}
    started = {"AI": 0, "ERP": 0}
    completed = {"AI": 0, "ERP": 0}
    completed_by_horizon = {"AI": 0, "ERP": 0}
    waits = {"AI": [], "ERP": []}
    responses = {"AI": [], "ERP": []}
    max_queue = {"AI": 0, "ERP": 0, "shared": 0}

    def queue_for(job: Job) -> tuple[str, Pool, int]:
        pool_key = "shared" if model.shared_workers else job.kind
        return pool_key, model.pools[pool_key], model.queue_limits[pool_key]

    now = 0.0
    # Stop at horizon + drain. Events at the same virtual time complete before
    # arrivals, then eligible work is dispatched.
    drain_deadline = ARRIVAL_HORIZON_SECONDS + DRAIN_SECONDS
    while arrivals or completions:
        next_arrival = arrivals[0][0] if arrivals else math.inf
        next_completion = completions[0][0] if completions else math.inf
        now = min(next_arrival, next_completion)
        if now > drain_deadline + 1e-12:
            break

        while completions and completions[0][0] <= now + 1e-12:
            completed_at, _, job, pool_key, wait = heapq.heappop(completions)
            pool = model.pools[pool_key]
            pool.busy_workers -= 1
            if job.kind == "AI":
                active_ai -= 1
            completed[job.kind] += 1
            if completed_at <= ARRIVAL_HORIZON_SECONDS + 1e-12:
                completed_by_horizon[job.kind] += 1
            waits[job.kind].append(wait)
            responses[job.kind].append(completed_at - job.arrived_at)

        while arrivals and arrivals[0][0] <= now + 1e-12:
            _, _, _, job = heapq.heappop(arrivals)
            pool_key, pool, limit = queue_for(job)
            if len(pool.queue) >= limit:
                rejected[job.kind] += 1
            else:
                pool.queue.append(job)
                admitted[job.kind] += 1
                max_queue[pool_key] = max(max_queue[pool_key], len(pool.queue))

        active_ai, completion_sequence = dispatch(
            model, now, completions, service_seconds, active_ai, completion_sequence, started, waits
        )

        # Record the post-dispatch state at the close of the arrival horizon.
        if now >= ARRIVAL_HORIZON_SECONDS and "unfinished_at_horizon" not in locals():
            unfinished_at_horizon = {
                kind: admitted[kind] - completed_by_horizon[kind] for kind in ("AI", "ERP")
            }

    if "unfinished_at_horizon" not in locals():
        unfinished_at_horizon = {kind: admitted[kind] - completed_by_horizon[kind] for kind in ("AI", "ERP")}
    unfinished_after_drain = {kind: admitted[kind] - completed[kind] for kind in ("AI", "ERP")}
    elapsed = ARRIVAL_HORIZON_SECONDS + DRAIN_SECONDS
    return {
        "ai_rate_per_second": round(ai_rate, 6),
        "ai_service_seconds": ai_service,
        "arrival_horizon_seconds": ARRIVAL_HORIZON_SECONDS,
        "drain_seconds": DRAIN_SECONDS,
        "drain_deadline_seconds": drain_deadline,
        "model": model.name,
        "metrics": {
            "AI": {
                "arrivals": admitted["AI"] + rejected["AI"],
                "admitted": admitted["AI"],
                "rejected": rejected["AI"],
                "completed_by_horizon": completed_by_horizon["AI"],
                "completed_by_drain": completed["AI"],
                "unfinished_at_horizon": unfinished_at_horizon["AI"],
                "unfinished_after_drain": unfinished_after_drain["AI"],
                "max_queued": max_queue["shared"] if model.shared_workers else max_queue["AI"],
                "completed_throughput_per_second_by_drain": round(completed["AI"] / elapsed, 6),
                "queue_wait_seconds_completed_only": summarize(waits["AI"]),
                "response_seconds_completed_only": summarize(responses["AI"]),
            },
            "ERP": {
                "arrivals": admitted["ERP"] + rejected["ERP"],
                "admitted": admitted["ERP"],
                "rejected": rejected["ERP"],
                "completed_by_horizon": completed_by_horizon["ERP"],
                "completed_by_drain": completed["ERP"],
                "unfinished_at_horizon": unfinished_at_horizon["ERP"],
                "unfinished_after_drain": unfinished_after_drain["ERP"],
                "max_queued": max_queue["shared"] if model.shared_workers else max_queue["ERP"],
                "completed_throughput_per_second_by_drain": round(completed["ERP"] / elapsed, 6),
                "queue_wait_seconds_completed_only": summarize(waits["ERP"]),
                "response_seconds_completed_only": summarize(responses["ERP"]),
            },
        },
    }


def main() -> None:
    models = make_models()
    results = [
        run_case(model, rate, latency)
        for latency in AI_SERVICE_SCENARIOS
        for rate in AI_RATES
        for model in models
    ]
    # This is a deliberate modeling guardrail. With zero dispatcher cost and
    # exactly identical bounded resources, async must not look faster merely
    # because it was named "async".
    grouped: dict[tuple[float, float], dict[str, dict]] = {}
    for result in results:
        grouped.setdefault(
            (result["ai_rate_per_second"], result["ai_service_seconds"]), {}
        )[result["model"]] = result
    for scenario in grouped.values():
        assert (
            scenario["isolated_6_ai_2_erp"]["metrics"]
            == scenario["async_orchestrator_6_ai_2_erp"]["metrics"]
        ), "A zero-cost async dispatcher must retain the isolated model's result."
    for result in results:
        for metric in result["metrics"].values():
            assert metric["arrivals"] == (
                metric["rejected"]
                + metric["completed_by_drain"]
                + metric["unfinished_after_drain"]
            ), "Every arrival must be rejected, completed by drain, or unfinished."
            assert metric["queue_wait_seconds_completed_only"]["count"] == metric["completed_by_drain"]
            assert metric["response_seconds_completed_only"]["count"] == metric["completed_by_drain"]
    payload = {
        "title": "Synthetic discrete-event load model (not a production benchmark)",
        "assumptions": {
            "virtual_time_only": True,
            "no_network_or_real_services": True,
            "arrival_horizon_seconds": ARRIVAL_HORIZON_SECONDS,
            "drain_seconds": DRAIN_SECONDS,
            "ai_external_capacity_shared_across_models": AI_EXTERNAL_CAPACITY,
            "erp_rate_per_second": ERP_RATE_PER_SECOND,
            "erp_service_seconds": ERP_SERVICE_SECONDS,
            "queue_limits": {
                "shared_total": SHARED_QUEUE_CAPACITY,
                "isolated_or_async_ai": AI_QUEUE_CAPACITY,
                "isolated_or_async_erp": ERP_QUEUE_CAPACITY,
            },
            "arrival_process": "deterministic periodic arrivals beginning at virtual time zero",
            "tie_break": "completion, then ERP arrival, then AI arrival at the same timestamp",
            "scheduling": "eligible-FCFS; jobs blocked only by AI external cap do not prevent eligible ERP work",
            "completed_only_bias": "Latency percentiles exclude rejected and unfinished jobs and can understate overload harm.",
        },
        "models": [{"name": model.name, "description": model.description} for model in models],
        "results": results,
    }
    output = Path(__file__).with_name("load_model_results.json")
    output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {output}")


if __name__ == "__main__":
    main()
