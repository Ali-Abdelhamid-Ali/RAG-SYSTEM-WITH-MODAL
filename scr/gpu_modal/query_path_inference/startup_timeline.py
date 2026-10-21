"""Metadata-only cold-start phase markers for query and generation runtimes.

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
import os
import time
from collections.abc import Callable

#: Closed vocabulary across normal/capture/restore startup paths. Platform
#: allocation and restoration precede application callbacks; these markers
#: alone cannot split capacity wait or the platform's restore duration.
PHASES: tuple[str, ...] = (
    "http_server_imported",
    "runtime_start_begin",
    "mounted_models_validated",
    "vision_overlay_ready",
    "sglang_spawned",
    "sglang_healthy",
    "query_providers_ready",
    "runtime_measurements_done",
    "hybrid_self_check_done",
    "generation_init_begin",
    "generation_engine_ready",
    "generation_transport_ready",
    "snapshot_prepare_begin",
    "snapshot_prepared",
    "snapshot_restore_begin",
    "snapshot_engine_ready",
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
    descriptor = os.environ.get('ASSISTANT_EXECUTION_AUDIT_FD')
    if descriptor is not None and descriptor.isdecimal():
        fd = int(descriptor)
        os.set_blocking(fd, False)
        os.write(fd, line.encode() + b'\n')
        return
    print(line, flush=True)
