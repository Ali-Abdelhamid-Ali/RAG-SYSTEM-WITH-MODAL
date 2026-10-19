"""Sudden spike -- RAG load test scenario ``spike``.

NOT EXECUTED -- requires an approved paid allocation.

Baseline RAG_LOADTEST_BASE_USERS, then RAG_LOADTEST_SPIKE_USERS arriving over
RAG_LOADTEST_SPIKE_WINDOW_SECONDS from RAG_LOADTEST_SPIKE_AT_SECONDS, held for
RAG_LOADTEST_SPIKE_HOLD_SECONDS, then back to baseline.  The spike size and
window are <DECISION REQUIRED: burst share / burst window>.  Expected design
behaviour (brief section 1, scenario B): absorbed by bounded queues and fast
429/503 not-dispatched refusals, not by unbounded waiting.

Every safeguard runs when Locust imports this file: see
``tools/loadtests/README.md`` and ``rag_loadtest_guard.py``.  Without the
required environment, Locust exits before spawning a user.

    locust -f tools/loadtests/locust_spike.py --headless \
        --host "$RAG_LOADTEST_TARGET" --run-time "${RAG_LOADTEST_RUN_TIME_SECONDS}s"
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.loadtests.rag_locust_common import RagParticipant, RagScenarioShape, install  # noqa: E402

SCENARIO = "spike"
PLAN = install(SCENARIO)

__all__ = ["PLAN", "RagParticipant", "RagScenarioShape", "SCENARIO"]
