"""A local 3500-question burst through the real code (plan 2026-11-10, phase 4).

api-flow-marker: burst-bench-v1

Opt-in only (``RAG_CAPACITY_BENCH=1``).  ``RAG_BURST_QUESTIONS`` students each
send one mobile question at the same moment through the real API, acceptance,
dispatcher and library code.  Only the GPU and Frappe are fakes, and the GPU
fake plays the measured shape of the real one:

* it is asleep for ``RAG_BURST_COLD_SECONDS`` (175 s measured on 2026-11-10):
  readiness answers "starting" and no model call is served before then;
* it then serves ``RAG_BURST_SLOTS`` model calls at once (containers x the
  concurrent answers one container decodes), each chat call taking
  ``RAG_BURST_CHAT_SECONDS`` and each embedding/rerank call
  ``RAG_BURST_RETRIEVAL_SECONDS``.

The gate is the owner's: every question accepted, every one answered within
``RAG_BURST_DEADLINE_SECONDS`` of its acceptance, none failed.  Timings come
from the job rows (``accepted_at``/``completed_at``), the same columns the
server burst reads (``tools/load/burst.py``), and the report goes to
``RAG_CAPACITY_BENCH_OUT``.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tools.load.burst import JobTiming, gate, summarize

from . import _journey as j
from ._fakes import NetworkRouter
from .test_80_raven_rest_inbox import LMS_COURSE, _world

pytestmark = pytest.mark.skipif(os.environ.get("RAG_CAPACITY_BENCH") != "1", reason="opt-in capacity measurement")

_COUNT = int(os.environ.get("RAG_BURST_QUESTIONS", "3500"))
_COLD = float(os.environ.get("RAG_BURST_COLD_SECONDS", "175"))
_SLOTS = int(os.environ.get("RAG_BURST_SLOTS", "72"))
_CHAT = float(os.environ.get("RAG_BURST_CHAT_SECONDS", "4.8"))
_RETRIEVAL = float(os.environ.get("RAG_BURST_RETRIEVAL_SECONDS", "0.15"))
_DEADLINE = float(os.environ.get("RAG_BURST_DEADLINE_SECONDS", "480"))
_CONCURRENCY = os.environ.get("RAG_BURST_DISPATCH_CONCURRENCY", "128")
_MODEL_PATHS = {"/v1/chat/completions": _CHAT, "/v1/embeddings": _RETRIEVAL,
                "/v1/hybrid/embeddings": _RETRIEVAL, "/v1/rerank": _RETRIEVAL}


class _GpuShape:
    """The measured GPU shape in front of the in-process fake gateway."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.slots = threading.BoundedSemaphore(_SLOTS)
        self.peak = 0
        self.busy = 0
        self.lock = threading.Lock()

    def awake(self) -> bool:
        return time.monotonic() - self.started >= _COLD

    async def hold(self, seconds: float) -> None:
        while not self.awake():
            await asyncio.sleep(0.5)
        while not self.slots.acquire(blocking=False):
            await asyncio.sleep(0.01)
        with self.lock:
            self.busy += 1
            self.peak = max(self.peak, self.busy)
        try:
            await asyncio.sleep(seconds)
        finally:
            with self.lock:
                self.busy -= 1
            self.slots.release()


def test_a_cold_burst_is_all_answered_within_the_deadline(db, start_api, api_flow_world, tmp_path, monkeypatch) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path, ASSISTANT_MOBILE_API_ENABLED="true",
                 ASSISTANT_SYNC_WAIT_SECONDS="0", RAVEN_JOB_DISPATCH_CONCURRENCY=_CONCURRENCY,
                 RAVEN_JOB_GLOBAL_QUEUE_LIMIT="4000", RAVEN_CHAT_MAX_INFLIGHT=_CONCURRENCY,
                 RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW="10",
                 # Production's timeouts (compose.yml), not api_flow's short test
                 # ones: a burst waits for GPU slots far longer than 20 s.
                 RAVEN_CHAT_REQUEST_TIMEOUT_SECONDS="420", RAVEN_CHAT_LOCK_LEASE_SECONDS="460",
                 RAVEN_JOB_GENERATION_LEASE_SECONDS="460")
    frappe = ctx.api.world.frappe
    ctx.ids["mobile_course"] = LMS_COURSE
    tokens = []
    for index in range(_COUNT):
        student = f"burst.student.{index}@example.invalid"
        frappe.add_user(student, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
        tokens.append(frappe.issue_token(student))

    shape = _GpuShape()
    gateway = ctx.api.world.gateway
    original_readyz = gateway._readyz
    gateway._readyz = lambda request, body: (  # noqa: E731 - the cold window only
        original_readyz(request, body) if shape.awake()
        else (gateway.readiness_script.insert(0, "starting") or original_readyz(request, body))
    )
    original_async = NetworkRouter.handle_async

    async def shaped(self, request):  # noqa: ANN001 - httpx signature
        seconds = _MODEL_PATHS.get(request.url.path)
        if seconds is not None and request.url.host == gateway.host:
            await shape.hold(seconds)
        return await original_async(self, request)

    monkeypatch.setattr(NetworkRouter, "handle_async", shaped)
    shape.started = time.monotonic()

    envelopes: Counter[str] = Counter()

    def ask(token: str) -> int:
        response = j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token, json_body=j.mobile_body(ctx))
        try:
            envelopes[str(response.json().get("status"))] += 1
        except Exception:  # noqa: BLE001 - a non-JSON answer is counted by its HTTP status
            envelopes[f"http_{response.status_code}"] += 1
        return response.status_code

    began = time.monotonic()
    with ThreadPoolExecutor(max_workers=64) as pool:
        statuses = list(pool.map(ask, tokens))
    asked = time.monotonic() - began

    from sqlalchemy import text

    factory = ctx.api.app.state.raven_chat_session_factory
    query = text(
        "SELECT id, state, accepted_at, generation_started_at, completed_at, failure_kind "
        "FROM rag_chat_jobs WHERE kind = 'answer' AND owner_user_id LIKE 'burst.student.%'"
    )
    # ``settle`` leaves a job that waits for the cold model (its next try is
    # in the future), so read the rows until every job ended or time ran out.
    stop_at = time.monotonic() + _DEADLINE + _COLD + 120
    while True:
        try:
            ctx.api.settle(timeout=30)
        except AssertionError:
            pass  # still draining: ``settle`` reports unfinished work this way
        with factory() as session:
            rows = session.execute(query).all()
        if all(r[1] in {"delivered", "failed", "uncertain"} for r in rows) and len(rows) >= _COUNT:
            break
        if time.monotonic() > stop_at:
            break
        time.sleep(2)
    jobs = [JobTiming(str(r[0]), r[1], r[2], r[3], r[4], r[5]) for r in rows]
    summary = summarize(jobs, sent=_COUNT, deadline_seconds=_DEADLINE)
    report = {
        **summary, "http_200": statuses.count(200), "envelope_status": dict(envelopes), "ask_phase_seconds": round(asked, 1),
        "gpu_slots": _SLOTS, "gpu_peak_busy": shape.peak, "cold_seconds": _COLD, "chat_seconds": _CHAT,
        "dispatch_concurrency": int(_CONCURRENCY), "problems": gate(summary),
    }
    # The harness runs with its own environment, so the report also lands at a
    # fixed place in the repository's ignored cache.
    out = Path(os.environ.get("RAG_CAPACITY_BENCH_OUT") or (Path(__file__).resolve().parents[2] / ".cache/runs/burst-last.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    assert not report["problems"], report["problems"]
