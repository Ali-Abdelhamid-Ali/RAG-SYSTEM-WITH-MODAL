"""Ingestion burst during live chat -- RAG load test scenario ``ingestion_burst``.

NOT EXECUTED -- requires an approved paid allocation.

RAG_LOADTEST_USERS students chat throughout; RAG_LOADTEST_INGESTION_USERS
ingestion workers send 16-text embedding batches between
RAG_LOADTEST_INGESTION_AT_SECONDS and +RAG_LOADTEST_INGESTION_DURATION_SECONDS,
honouring Retry-After.  The check: chat inter-token latency p99 in phase
'burst' against phase 'baseline' and against
<DECISION REQUIRED: inter-token latency p99 target>.  Run it twice:
RAG_LOADTEST_INGESTION_PRIORITY=absent reproduces today's library worker (no
header, so classed interactive); =batch exercises the gateway's reserve.

Every safeguard runs when Locust imports this file: see
``tools/loadtests/README.md`` and ``rag_loadtest_guard.py``.  Without the
required environment, Locust exits before spawning a user.

    locust -f tools/loadtests/locust_ingestion_burst.py --headless \
        --host "$RAG_LOADTEST_TARGET" --run-time "${RAG_LOADTEST_RUN_TIME_SECONDS}s"
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.loadtests.rag_locust_common import RagParticipant, RagScenarioShape, install  # noqa: E402

SCENARIO = "ingestion_burst"
PLAN = install(SCENARIO)

__all__ = ["PLAN", "RagParticipant", "RagScenarioShape", "SCENARIO"]
