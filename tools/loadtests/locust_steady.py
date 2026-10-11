"""Steady load -- RAG load test scenario ``steady``.

NOT EXECUTED -- requires an approved paid allocation.

Holds RAG_LOADTEST_USERS students, each asking a question (search embedding,
rerank of 50, streamed answer) then thinking for an exponential time with mean
RAG_LOADTEST_THINK_TIME_SECONDS.  On one L4 the first useful run is a
knee-finding run against the measured ceiling, not a 3,500-student run
(docs/adr/0001 section 5.8): raise RAG_LOADTEST_USERS across runs and report
which resource saturated first.

Every safeguard runs when Locust imports this file: see
``tools/loadtests/README.md`` and ``rag_loadtest_guard.py``.  Without the
required environment, Locust exits before spawning a user.

    locust -f tools/loadtests/locust_steady.py --headless \
        --host "$RAG_LOADTEST_TARGET" --run-time "${RAG_LOADTEST_RUN_TIME_SECONDS}s"
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.loadtests.rag_locust_common import RagParticipant, RagScenarioShape, install  # noqa: E402

SCENARIO = "steady"
PLAN = install(SCENARIO)

__all__ = ["PLAN", "RagParticipant", "RagScenarioShape", "SCENARIO"]
