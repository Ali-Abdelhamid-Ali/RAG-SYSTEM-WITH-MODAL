"""3500 questions accepted in the same second: a measurement (capacity review 2026-11-09, S4).

Opt-in only (``RAG_CAPACITY_BENCH=1``): it is a measurement, not a gate.  It
replays the production acceptance path (``RagChatJobAcceptanceCoordinator``,
the global and owner MariaDB named locks, the nonterminal ``COUNT``) with as
many acceptors at once as production has (the api threads plus the inbox),
and writes the latency of every acceptance, measured from the common burst
start, to ``RAG_CAPACITY_BENCH_OUT`` (JSON).
"""

from __future__ import annotations

import json
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, text
from sqlalchemy.orm import Session, sessionmaker

from scr.DB.crud.jobs import JobQueueFull, RagChatJobAcceptanceCoordinator
from scr.DB.models import RagChatJob
from scr.stores.access.backend_client import StudentAccessContext

pytestmark = [
    pytest.mark.non_rag_mariadb,
    pytest.mark.skipif(os.environ.get("RAG_CAPACITY_BENCH") != "1", reason="opt-in capacity measurement"),
]

_BURST = int(os.environ.get("RAG_CAPACITY_BENCH_BURST", "3500"))
#: ``RAG_API_THREADS`` (40) + ``RAVEN_INBOX_CONCURRENCY`` (8): the acceptors production runs at once.
_ACCEPTORS = int(os.environ.get("RAG_CAPACITY_BENCH_ACCEPTORS", "48"))
_LOCK_WAIT_SECONDS = 30.0


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))] if ordered else 0.0


def _run(engine, *, site: str, global_limit: int) -> dict[str, object]:
    coordinator = RagChatJobAcceptanceCoordinator(sessionmaker(bind=engine))
    start = time.perf_counter()
    service: list[float] = []

    def accept(index: int) -> tuple[str, float]:
        began = time.perf_counter()
        question = f"Synthetic burst question {index}"
        try:
            coordinator.accept_native_answer(
                access=StudentAccessContext(f"bench-{index}@test.invalid", "student", ()),
                job_id=uuid4(), site=site, channel_id=f"bench-dm-{index}", question_message_id=f"bench-q-{index}",
                question=question, question_digest=sha256(question.encode("utf-8")).hexdigest(),
                raven_reply_message_id=None, global_queue_limit=global_limit, owner_queue_limit=8,
                assistant_turn=True, lock_wait_seconds=_LOCK_WAIT_SECONDS,
            )
            outcome = "accepted"
        except JobQueueFull as error:
            outcome = "busy" if "busy" in str(error) else "full"
        except Exception as error:  # noqa: BLE001 - the measurement records every failure kind
            outcome = type(error).__name__
        done = time.perf_counter()
        service.append(done - began)
        return outcome, done - start

    with ThreadPoolExecutor(max_workers=_ACCEPTORS) as pool:
        results = list(pool.map(accept, range(_BURST)))
    total = time.perf_counter() - start
    outcomes: dict[str, int] = {}
    for outcome, _ in results:
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    since_start = [elapsed for _, elapsed in results]
    with Session(engine) as session:
        plan = [dict(row._mapping) for row in session.execute(text(
            "EXPLAIN SELECT count(*) FROM rag_chat_jobs WHERE state NOT IN ('delivered','failed')"
        ))]
        session.execute(delete(RagChatJob).where(RagChatJob.site == site))
        session.commit()
    return {
        "burst": _BURST, "acceptors": _ACCEPTORS, "global_limit": global_limit,
        "outcomes": outcomes, "total_seconds": round(total, 3),
        "accepted_per_second": round(outcomes.get("accepted", 0) / total, 1),
        "since_burst_start_seconds": {
            "p50": round(_percentile(since_start, 0.5), 3), "p95": round(_percentile(since_start, 0.95), 3),
            "max": round(max(since_start), 3),
        },
        "service_seconds": {
            "mean": round(statistics.fmean(service), 4), "p50": round(_percentile(service, 0.5), 4),
            "p99": round(_percentile(service, 0.99), 4),
        },
        "nonterminal_count_plan": [{k: str(v) for k, v in row.items()} for row in plan],
    }


def test_measure_a_3500_acceptance_burst(migrated_native_schema, synthetic_mariadb_target) -> None:
    engine = create_engine(
        synthetic_mariadb_target.url, hide_parameters=True, pool_size=_ACCEPTORS, max_overflow=0, pool_timeout=600,
    )
    try:
        report = {
            "today_limit_600": _run(engine, site="bench-600.example.invalid", global_limit=600),
            "limit_4000": _run(engine, site="bench-4000.example.invalid", global_limit=4000),
        }
    finally:
        engine.dispose()
    out = os.environ.get("RAG_CAPACITY_BENCH_OUT")
    if out:
        Path(out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    assert report["limit_4000"]["outcomes"].get("accepted", 0) > 0
