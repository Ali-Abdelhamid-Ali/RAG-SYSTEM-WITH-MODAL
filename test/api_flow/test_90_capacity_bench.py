"""Where the application's own CPU goes per question (capacity review 2026-11-09, S4).

api-flow-marker: capacity-bench-v1

Opt-in only (``RAG_CAPACITY_BENCH=1``): a measurement, not a gate.  N students
each ask one mobile question through the real API, acceptance, dispatcher and
library code; the model gateway, Frappe, Qdrant and Redis are the in-process
fakes, so the GPU costs nothing and every second measured is our own code (or
a fake, reported apart).  A sampling profiler (``sys._current_frames`` every
``RAG_CAPACITY_BENCH_SAMPLE_MS``) records which function each busy thread is in;
waiting threads are left out.  The report goes to ``RAG_CAPACITY_BENCH_OUT``.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

from . import _journey as j
from .test_80_raven_rest_inbox import LMS_COURSE, _world

pytestmark = pytest.mark.skipif(os.environ.get("RAG_CAPACITY_BENCH") != "1", reason="opt-in capacity measurement")

_QUESTIONS = int(os.environ.get("RAG_CAPACITY_BENCH_QUESTIONS", "200"))
_SAMPLE_SECONDS = float(os.environ.get("RAG_CAPACITY_BENCH_SAMPLE_MS", "2")) / 1000
_ROOT = str(Path(__file__).resolve().parents[2])
#: A thread whose innermost frame is one of these is waiting, not computing.
_WAITING = {
    "wait", "select", "poll", "_wait_for_tstate_lock", "acquire", "sleep", "get", "recv_into", "recv",
    "read", "readinto", "accept", "_worker", "control", "kqueue", "_poll", "join",
}


class _Sampler:
    def __init__(self) -> None:
        self.own: Counter[str] = Counter()
        self.layers: Counter[str] = Counter()
        self.leaves: Counter[str] = Counter()
        self.ssl_callers: Counter[str] = Counter()
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="capacity-sampler", daemon=True)

    def __enter__(self) -> "_Sampler":
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        me = threading.get_ident()
        while not self._stop.wait(_SAMPLE_SECONDS):
            for ident, frame in sys._current_frames().items():
                if ident == me or frame.f_code.co_name in _WAITING:
                    continue
                self.samples += 1
                self.layers[_layer(frame.f_code.co_filename)] += 1
                self.leaves[f"{Path(frame.f_code.co_filename).name}:{frame.f_code.co_name}"] += 1
                if frame.f_code.co_filename.endswith("/ssl.py"):
                    self.ssl_callers[_first_outside_stdlib(frame)] += 1
                own = frame
                while own is not None and not own.f_code.co_filename.startswith(_ROOT + "/scr/"):
                    own = own.f_back
                if own is not None:
                    path = own.f_code.co_filename[len(_ROOT) + 1:]
                    self.own[f"{path}:{own.f_code.co_name}"] += 1


def _first_outside_stdlib(frame) -> str:
    chain = []
    while frame is not None and len(chain) < 4:
        path = frame.f_code.co_filename
        if "/lib/python3" not in path or "/site-packages/" in path:
            chain.append(f"{Path(path).name}:{frame.f_code.co_name}")
        frame = frame.f_back
    return " <- ".join(chain)


def _layer(path: str) -> str:
    if path.startswith(_ROOT + "/scr/"):
        return "scr (our code)"
    if path.startswith(_ROOT + "/test/"):
        return "test fakes"
    for name in ("qdrant_client", "sqlalchemy", "pymysql", "MySQLdb", "httpx", "httpcore", "anyio", "asyncio",
                 "starlette", "fastapi", "pydantic", "json", "langsmith", "redis", "tokenizers", "ssl", "re"):
        if f"/{name}/" in path or path.endswith(f"/{name}.py"):
            return name
    return "other"


def test_measure_the_applications_cpu_per_question(db, start_api, api_flow_world, tmp_path) -> None:
    ctx = _world(start_api, api_flow_world, tmp_path, ASSISTANT_MOBILE_API_ENABLED="true",
                 ASSISTANT_SYNC_WAIT_SECONDS="0", RAVEN_JOB_DISPATCH_CONCURRENCY="32",
                 RAG_SQL_STAGE_LOG=os.environ.get("RAG_CAPACITY_BENCH_SQL_LOG", "slow"),
                 **{key: os.environ[f"RAG_CAPACITY_BENCH_{key}"] for key in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW")
                    if f"RAG_CAPACITY_BENCH_{key}" in os.environ})
    frappe = ctx.api.world.frappe
    ctx.ids["mobile_course"] = LMS_COURSE
    tokens = []
    for index in range(_QUESTIONS):
        student = f"bench.student.{index}@example.invalid"
        frappe.add_user(student, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
        tokens.append(frappe.issue_token(student))

    queries: Counter[str] = Counter()
    checkouts: Counter[str] = Counter()
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.pool import Pool

    def caller() -> str:
        frame = sys._getframe(2)
        chain: list[str] = []
        while frame is not None and len(chain) < 2:
            path = frame.f_code.co_filename
            if path.startswith(_ROOT + "/scr/") and not path.endswith("/scr/DB/database.py"):
                chain.append(f"{path[len(_ROOT) + 1:]}:{frame.f_code.co_name}")
            frame = frame.f_back
        return " <- ".join(chain) or "-"

    def on_query(*_args) -> None:
        queries[caller()] += 1

    def on_checkout(*_args) -> None:
        checkouts[caller()] += 1

    event.listen(Engine, "before_cursor_execute", on_query)
    event.listen(Pool, "checkout", on_checkout)
    ask_seconds: list[float] = []
    cpu_before, wall_before = time.process_time(), time.perf_counter()
    with _Sampler() as sampler:
        for token in tokens:
            began = time.perf_counter()
            response = j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=token, json_body=j.mobile_body(ctx))
            ask_seconds.append(time.perf_counter() - began)
            assert response.status_code == 200, response.text
        asked = time.perf_counter()
        ctx.api.settle(timeout=1800)
    wall, cpu = time.perf_counter() - wall_before, time.process_time() - cpu_before
    event.remove(Engine, "before_cursor_execute", on_query)
    event.remove(Pool, "checkout", on_checkout)
    ask_seconds.sort()
    total = sum(sampler.layers.values()) or 1
    report = {
        "questions": _QUESTIONS,
        "dispatch_concurrency": 32,
        "wall_seconds": round(wall, 2),
        "ask_phase_seconds": round(asked - wall_before, 2),
        "answer_drain_seconds": round(time.perf_counter() - asked, 2),
        "process_cpu_seconds": round(cpu, 2),
        "cpu_ms_per_question_all_threads_incl_fakes": round(1000 * cpu / _QUESTIONS, 1),
        "ask_latency_ms": {"p50": round(1000 * ask_seconds[len(ask_seconds) // 2], 1),
                           "p95": round(1000 * ask_seconds[int(0.95 * len(ask_seconds))], 1)},
        "busy_samples": total,
        "busy_share_by_layer": {name: round(count / total, 3) for name, count in sampler.layers.most_common()},
        "top_innermost_functions_share_of_busy": {
            name: round(count / total, 3) for name, count in sampler.leaves.most_common(25)
        },
        "ssl_callers_share_of_busy": {
            name: round(count / total, 3) for name, count in sampler.ssl_callers.most_common(8)
        },
        "sql_queries_per_question": round(sum(queries.values()) / _QUESTIONS, 1),
        "pool_checkouts_per_question": round(sum(checkouts.values()) / _QUESTIONS, 1),
        "top_query_callers_per_question": {
            name: round(count / _QUESTIONS, 2) for name, count in queries.most_common(30)
        },
        "top_checkout_callers_per_question": {
            name: round(count / _QUESTIONS, 2) for name, count in checkouts.most_common(20)
        },
        "top_scr_functions_share_of_busy": {
            name: round(count / total, 3) for name, count in sampler.own.most_common(40)
        },
    }
    out = os.environ.get("RAG_CAPACITY_BENCH_OUT")
    if out:
        Path(out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
