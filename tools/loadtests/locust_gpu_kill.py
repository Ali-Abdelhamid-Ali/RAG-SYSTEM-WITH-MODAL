"""GPU pool killed mid-test -- RAG load test scenario ``gpu_kill``.

NOT EXECUTED -- requires an approved paid allocation.

Holds RAG_LOADTEST_USERS students.  At RAG_LOADTEST_KILL_AT_SECONDS the script
prints an instruction for the OPERATOR to stop the GPU upstream; at
RAG_LOADTEST_RESTORE_AT_SECONDS, to restore it.  The script never stops,
starts or deploys anything itself.  It records, per phase, how each request
ended (ok / refused_not_dispatched / upstream_error / client_error) and how
long refusals took, which shows whether the breaker turned the outage into
fast, explicit, requeue-safe refusals.

Every safeguard runs when Locust imports this file: see
``tools/loadtests/README.md`` and ``rag_loadtest_guard.py``.  Without the
required environment, Locust exits before spawning a user.

    locust -f tools/loadtests/locust_gpu_kill.py --headless \
        --host "$RAG_LOADTEST_TARGET" --run-time "${RAG_LOADTEST_RUN_TIME_SECONDS}s"
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.loadtests.rag_locust_common import RagParticipant, RagScenarioShape, install  # noqa: E402

SCENARIO = "gpu_kill"
PLAN = install(SCENARIO)

__all__ = ["PLAN", "RagParticipant", "RagScenarioShape", "SCENARIO"]
