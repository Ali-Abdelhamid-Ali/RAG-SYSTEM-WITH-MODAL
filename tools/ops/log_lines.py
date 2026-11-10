"""Read the services' JSON log lines and answer two questions from them.

Plan 2026-11-10 (phase 1): every step writes one allowlisted JSON line
(``scr/observability.py``).  This module turns those lines into

* the timeline of one request or job (every line that carries its id, in
  time order, across the api, the dispatcher, the inbox, the gateway and the
  GPU server), and
* a report over a window: errors by stage and code, and p50/p95 per stage.

Input is what ``docker compose logs --no-color`` prints (``service-1  | {json}``)
or bare JSON lines (Modal's ``modal app logs``).  Lines that are not JSON are
counted and skipped; the logs never hold student text, so nothing here
redacts.
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Iterator, Mapping

__all__ = [
    "LogLine",
    "LogReport",
    "parse_lines",
    "percentile",
    "report",
    "timeline",
    "CORRELATION_KEYS",
]

#: The identifiers a line can be found by.
CORRELATION_KEYS = ("request_id", "job_id", "run_id", "trace_id", "client_request_id", "message_id")

_PREFIX = re.compile(r"^(?P<service>[A-Za-z0-9_.-]+?)(?:-\d+)?\s+\|\s(?P<body>\{.*\})\s*$")


@dataclass(frozen=True, slots=True)
class LogLine:
    service: str
    payload: Mapping[str, object]

    @property
    def timestamp(self) -> str:
        value = self.payload.get("timestamp_utc")
        return value if isinstance(value, str) else ""

    @property
    def stage(self) -> str:
        value = self.payload.get("stage") or self.payload.get("job_phase") or self.payload.get("transition")
        return value if isinstance(value, str) else ""

    def ids(self) -> set[str]:
        return {str(self.payload[key]) for key in CORRELATION_KEYS if self.payload.get(key)}


def parse_lines(lines: Iterable[str], *, default_service: str = "unknown") -> Iterator[LogLine]:
    """Yield the JSON lines; everything else is skipped."""

    for raw in lines:
        text = raw.strip()
        if not text:
            continue
        service = default_service
        body = text
        matched = _PREFIX.match(text)
        if matched:
            service, body = matched.group("service"), matched.group("body")
        elif not text.startswith("{"):
            start = text.find("{")
            if start < 0:
                continue
            body = text[start:]
        try:
            payload = json.loads(body)
        except ValueError:
            continue
        if isinstance(payload, dict):
            yield LogLine(service=str(payload.get("service") or service), payload=payload)


def timeline(lines: Iterable[LogLine], identifier: str) -> list[LogLine]:
    """Every line of one request/job, following its ids transitively.

    A request id leads to its job id (the accept line carries both), the job
    id to its run ids and trace id, and so on, so one id finds the whole path.
    """

    pool = list(lines)
    wanted = {identifier}
    while True:
        grown = set(wanted)
        for line in pool:
            ids = line.ids()
            if ids & wanted:
                grown |= ids
        if grown == wanted:
            break
        wanted = grown
    return sorted((line for line in pool if line.ids() & wanted), key=lambda line: line.timestamp)


def percentile(values: list[int], fraction: float) -> int:
    """Nearest-rank percentile of non-empty integer samples."""

    ordered = sorted(values)
    rank = max(1, min(len(ordered), math.ceil(fraction * len(ordered))))
    return ordered[rank - 1]


@dataclass(slots=True)
class LogReport:
    lines: int = 0
    errors: Counter = field(default_factory=Counter)
    durations: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))
    events: Counter = field(default_factory=Counter)
    slowest: list[tuple[int, str, str]] = field(default_factory=list)

    def stage_table(self) -> list[tuple[str, int, int, int]]:
        """``(stage, count, p50_ms, p95_ms)`` per stage, slowest p95 first."""

        rows = [
            (stage, len(values), percentile(values, 0.50), percentile(values, 0.95))
            for stage, values in self.durations.items()
            if values
        ]
        return sorted(rows, key=lambda row: row[3], reverse=True)


def _is_failure(payload: Mapping[str, object]) -> bool:
    return (
        payload.get("event") == "stage_failure"
        or payload.get("outcome") == "failure"
        or payload.get("level") in {"error", "critical"}
    )


def report(lines: Iterable[LogLine], *, slowest: int = 20) -> LogReport:
    """Errors by (service, stage, code) and the duration percentiles per stage."""

    result = LogReport()
    for line in lines:
        result.lines += 1
        payload = line.payload
        result.events[str(payload.get("event", "unknown"))] += 1
        stage = line.stage or str(payload.get("event", "unknown"))
        key = f"{line.service}:{stage}"
        if _is_failure(payload):
            code = payload.get("error_code") or payload.get("error_class") or payload.get("refusal_reason") or "unspecified"
            result.errors[(key, str(code))] += 1
        duration = payload.get("duration_ms")
        if isinstance(duration, int) and not isinstance(duration, bool) and payload.get("event") != "stage_begin":
            result.durations[key].append(duration)
            ident = next((str(payload[k]) for k in CORRELATION_KEYS if payload.get(k)), "")
            result.slowest.append((duration, key, ident))
    result.slowest = sorted(result.slowest, reverse=True)[:slowest]
    return result
