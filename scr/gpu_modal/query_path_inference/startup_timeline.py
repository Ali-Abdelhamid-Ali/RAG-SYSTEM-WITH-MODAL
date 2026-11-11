"""Cold-start phase markers for the co-resident query container.

Each marker is one JSON line on stdout, ``{"coldstart_phase": <name>, "unix": <seconds>}``,
so ``modal app logs --timestamps`` can be lined up against SGLang's own
startup log lines and against the client that woke the container.  A marker
carries a fixed phase name from ``PHASES`` and wall-clock time only: never a
path, a model output, a request, an environment value or an exception text.
Unknown names are refused so a typo cannot silently drop a phase from the
timeline.  Printing can never fail startup.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable

#: Every phase the startup path reports, in the order a normal cold start
#: reaches them.  The markers are emitted by the serving process only
#: (``http_server.main`` and ``QueryRuntime.start``); ``deployment.py`` is
#: untouched, so Modal's own container-start log line is the outer boundary.
PHASES: tuple[str, ...] = (
    "http_server_imported",
    "runtime_start_begin",
    "mounted_models_validated",
    "vision_overlay_ready",
    "sglang_spawned",
    # Only with ``query_models_preload=parallel_cpu``; may come before or
    # after ``sglang_healthy``.
    "query_models_loaded",
    "sglang_healthy",
    "query_providers_ready",
    "runtime_measurements_done",
    "hybrid_self_check_done",
)
_KNOWN = frozenset(PHASES)


def mark(phase: str, *, clock: Callable[[], float] = time.time, emit: Callable[[str], None] | None = None) -> None:
    """Print one phase marker; refuse an undeclared phase name."""

    if phase not in _KNOWN:
        raise ValueError("undeclared cold-start phase")
    line = json.dumps({"coldstart_phase": phase, "unix": round(clock(), 3)}, sort_keys=True)
    try:
        (emit or _print)(line)
    except Exception:  # noqa: BLE001 - a marker must never fail startup
        pass


def _print(line: str) -> None:
    print(line, flush=True)
