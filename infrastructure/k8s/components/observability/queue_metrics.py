"""Bounded, read-only queue/SLO metrics independent of scaled application workers.

Grant SELECT on the two queue tables only. Never log connection strings,
SQL exceptions, job identifiers, prompts or result rows.
"""
from __future__ import annotations

import hmac
import math
import os
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import BoundedSemaphore

from prometheus_client import CollectorRegistry, Gauge, generate_latest
from sqlalchemy import create_engine, text

from scr.operational_metrics import PrivateMetricsServer

QUERIES = {
    "chat": "SELECT COUNT(*), COALESCE(TIMESTAMPDIFF(SECOND, MIN(accepted_at), UTC_TIMESTAMP()), 0) "
    "FROM rag_chat_jobs WHERE state IN ('pending','processing','generating','answered','delivering','uncertain')",
    "library": "SELECT COUNT(*), COALESCE(TIMESTAMPDIFF(SECOND, MIN(created_at), UTC_TIMESTAMP()), 0) "
    "FROM rag_library_jobs WHERE state IN ('pending','processing')",
}
SAMPLE_LIMIT = 5000
DURATIONS_QUERY = (
    "SELECT TIMESTAMPDIFF(MICROSECOND, accepted_at, completed_at)/1000000.0 "
    "FROM rag_chat_jobs WHERE completed_at >= UTC_TIMESTAMP() - INTERVAL 5 MINUTE "
    f"AND state='delivered' AND kind='answer' ORDER BY completed_at DESC LIMIT {SAMPLE_LIMIT + 1}"
)
OUTCOMES_QUERY = (
    "SELECT COUNT(*), COALESCE(SUM(state='failed'), 0) FROM rag_chat_jobs "
    "WHERE completed_at >= UTC_TIMESTAMP() - INTERVAL 5 MINUTE "
    "AND state IN ('delivered','failed') AND kind='answer'"
)


def collect_metrics(connect) -> bytes:
    """Emit no fabricated empty-queue reading when SQL is unavailable."""
    registry = CollectorRegistry()
    success = Gauge("rag_queue_scrape_success", "Read-only queue query succeeded", registry=registry)
    try:
        with connect() as connection:
            connection.execute(text("SET SESSION max_statement_time=2"))
            for queue, query in QUERIES.items():
                count, age = connection.execute(text(query)).one()
                Gauge(f"rag_{queue}_queue_depth", "Open durable jobs", registry=registry).set(count)
                Gauge(f"rag_{queue}_queue_oldest_seconds", "Oldest open job age", registry=registry).set(max(0, age))
            rows = connection.execute(text(DURATIONS_QUERY)).all()
            samples = sorted(float(row[0]) for row in rows[:SAMPLE_LIMIT] if row[0] is not None and float(row[0]) >= 0)
            percentile = samples[math.ceil(0.95 * len(samples)) - 1] if samples else 0
            Gauge("rag_question_duration_p95_seconds", "Acceptance-to-delivery p95, last 5m, newest 5000 answers", registry=registry).set(percentile)
            Gauge("rag_question_duration_sample_count", "Samples in the p95 window", registry=registry).set(len(samples))
            Gauge("rag_question_duration_samples_truncated", "5m window exceeded the 5000-sample bound", registry=registry).set(len(rows) > SAMPLE_LIMIT)
            total, failed = connection.execute(text(OUTCOMES_QUERY)).one()
            Gauge("rag_question_error_ratio", "Failed / terminal answers in last 5m", registry=registry).set(failed / total if total else 0)
        success.set(1)
    except Exception:
        # Only success=0 is asserted. Earlier successful partial gauges retain
        # their meaning; never label a query outage as an empty queue.
        success.set(0)
    return generate_latest(registry)


def main() -> None:
    token = Path("/run/metrics/token").read_text().strip().encode()
    if not 32 <= len(token) <= 256:
        raise SystemExit("Invalid metrics credential")
    engine = create_engine(os.environ["QUEUE_METRICS_DATABASE_URL"], pool_size=1,
                           max_overflow=0, pool_timeout=3, pool_pre_ping=True,
                           connect_args={"connect_timeout": 3, "read_timeout": 3, "write_timeout": 3})
    slots = BoundedSemaphore(1)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.connection.settimeout(3)
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), b"Bearer " + token):
                self.send_error(401)
                return
            if self.path != "/metrics":
                self.send_error(404)
                return
            if not slots.acquire(blocking=False):
                self.send_error(503)
                return
            try:
                payload = collect_metrics(engine.connect)
            finally:
                slots.release()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args: object) -> None:
            pass

    PrivateMetricsServer(("0.0.0.0", 9108), Handler).serve_forever()


if __name__ == "__main__":
    main()
