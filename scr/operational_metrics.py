"""Opt-in private Prometheus export of existing safe stage events.

One exporter per process/container; do not use with multiple Uvicorn workers.
No request identifiers, exception strings or content become metric labels.
"""
from __future__ import annotations

import hmac
import atexit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
from threading import BoundedSemaphore, Lock, Thread
from types import MappingProxyType

from scr.telemetry.vocabulary import SQL_QUERY_NAMES, JOB_KINDS, JOB_STATES, FAILURE_KINDS, REDIS_OPERATIONS, QDRANT_OPERATIONS

from prometheus_client import CollectorRegistry, Counter, Histogram, ProcessCollector, generate_latest


class PrivateMetricsServer(ThreadingHTTPServer):
    """Bound slow or unauthenticated peers without blocking application threads."""
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, *args, **kwargs):
        self._slots = BoundedSemaphore(8)
        super().__init__(*args, **kwargs)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(3)
        return connection, address

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # No peer-controlled details or authentication headers in diagnostics.
        pass


def _exemplar(payload):
    import re
    trace_id = payload.get("trace_id")
    return {"trace_id": trace_id} if isinstance(trace_id, str) and re.fullmatch(r"[0-9a-f]{32}", trace_id) and trace_id != "0" * 32 else None


def _status_class(status):
    return f"{status // 100}xx" if isinstance(status, int) and 100 <= status < 600 else "unknown"


class StageMetrics:
    def __init__(self):
        self.registry = CollectorRegistry()
        ProcessCollector(registry=self.registry)
        self.events = Counter('rag_stage_events', 'Existing stage events (not unique requests)', ['stage', 'event', 'outcome'], registry=self.registry)
        self.duration = Histogram('rag_stage_duration_seconds', 'Terminal stage duration', ['stage', 'outcome'], buckets=(.01,.05,.1,.5,1,2,5,10,30,60,120,300,600,900), registry=self.registry)
        self.http_requests = Counter('rag_http_requests_total', 'API requests including errors', ['method', 'route', 'status_class'], registry=self.registry)
        self.http_errors = Counter('rag_http_errors_total', 'API responses with error or cancellation', ['method', 'route', 'status_class'], registry=self.registry)
        self.http_duration = Histogram('rag_http_request_duration_seconds', 'API time through final response body', ['method', 'route', 'status_class'], registry=self.registry)
        self.transitions = Counter('rag_job_transitions_total', 'Committed durable job state changes', ['kind', 'from', 'to', 'failure_kind'], registry=self.registry)
        self.frappe_requests = Counter('rag_frappe_requests_total', 'Frappe logical requests including retries', ['method', 'status_class'], registry=self.registry)
        self.frappe_duration = Histogram('rag_frappe_request_duration_seconds', 'Frappe logical request duration including retries', ['method', 'status_class'], registry=self.registry)
        self.db_duration = Histogram('rag_db_query_duration_seconds', 'DB execute duration by fixed query name', ['query'], registry=self.registry)
        self.qdrant_duration = Histogram('rag_qdrant_request_duration_seconds', 'Qdrant operation duration', ['operation', 'outcome'], registry=self.registry)
        self.redis_duration = Histogram('rag_redis_request_duration_seconds', 'Redis command duration', ['operation', 'outcome'], registry=self.registry)

    def observe(self, payload):
        from scr.observability import _STAGES
        stage = payload.get('stage')
        event = payload.get('event')
        outcome = payload.get('outcome', 'unknown')
        if outcome not in {'success', 'failure', 'cancelled'}:
            outcome = 'unknown'
        exemplar = _exemplar(payload)
        duration = payload.get('duration_ms')
        duration = duration / 1000 if isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0 else None
        if event == 'frappe_call' and duration is not None:
            method = payload.get('http_method', 'unknown')
            method = method if method in {'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'} else 'unknown'
            status = _status_class(payload.get('http_status'))
            self.frappe_requests.labels(method, status).inc(exemplar=exemplar)
            self.frappe_duration.labels(method, status).observe(duration, exemplar=exemplar)
        if stage not in _STAGES or event not in {'stage_begin', 'stage_end', 'stage_failure'}:
            return
        self.events.labels(stage, event, outcome).inc(exemplar=exemplar)
        if event == 'stage_begin' or duration is None:
            return
        self.duration.labels(stage, outcome).observe(duration, exemplar=exemplar)
        if stage == 'sql_query':
            query = payload.get('sql_name')
            self.db_duration.labels(query if query in SQL_QUERY_NAMES else 'other').observe(duration, exemplar=exemplar)
        if payload.get('provider') == 'qdrant' and stage == 'qdrant_request':
            operation = payload.get('qdrant_operation')
            self.qdrant_duration.labels(operation if operation in QDRANT_OPERATIONS else 'unknown', outcome).observe(duration, exemplar=exemplar)
        if payload.get('provider') == 'redis' and stage == 'redis_request':
            operation = payload.get('redis_operation')
            self.redis_duration.labels(operation if operation in REDIS_OPERATIONS else 'unknown', outcome).observe(duration, exemplar=exemplar)


def observe_http_request(*, method, route, status, duration_seconds, failed, trace_id):
    """Route comes only from the matched framework route template, never a URL."""
    try:
        metrics = _metrics
        if metrics is None:
            return
        labels = (method if method in {'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'} else 'unknown', route, _status_class(status))
        exemplar = _exemplar({'trace_id': trace_id})
        metrics.http_requests.labels(*labels).inc(exemplar=exemplar)
        metrics.http_duration.labels(*labels).observe(max(0, duration_seconds), exemplar=exemplar)
        if failed:
            metrics.http_errors.labels(*labels).inc(exemplar=exemplar)
    except Exception:
        pass


def observe_job_transition(*, kind, previous, current, failure_kind, trace_id=None):
    """Called after commit only; unknown taxonomy values collapse to one label."""
    try:
        if _metrics is None or previous == current:
            return
        labels = (kind if kind in JOB_KINDS else 'unknown', previous if previous in JOB_STATES else 'unknown', current if current in JOB_STATES else 'unknown', failure_kind if failure_kind in FAILURE_KINDS else 'unknown')
        _metrics.transitions.labels(*labels).inc(exemplar=_exemplar({'trace_id': trace_id}))
    except Exception:
        pass


def make_handler(metrics, token):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            authorization = self.headers.get('Authorization', '')
            if not hmac.compare_digest(authorization.encode(), ('Bearer ' + token).encode()):
                self.send_response(401)
                self.end_headers()
                return
            if self.path != '/metrics':
                self.send_response(404)
                self.end_headers()
                return
            content_type = 'text/plain; version=0.0.4; charset=utf-8'
            if 'application/openmetrics-text' in self.headers.get('Accept', ''):
                from prometheus_client.openmetrics.exposition import generate_latest as generate_openmetrics
                body = generate_openmetrics(metrics.registry)
                content_type = 'application/openmetrics-text; version=1.0.0; charset=utf-8'
            else:
                body = generate_latest(metrics.registry)
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass
    return Handler


_metrics = None
_server = None
_thread = None
_lock = Lock()


def metrics_active():
    return _metrics is not None


def configure_private_exporter():
    global _metrics, _server, _thread
    if os.getenv('RAG_METRICS_ENABLED', 'false').lower() != 'true':
        return
    with _lock:
        if _server is not None:
            return
        token = Path(os.environ['RAG_METRICS_TOKEN_FILE']).read_text().strip()
        if len(token) < 32 or len(token) > 256 or not token.isascii() or any(c.isspace() for c in token):
            raise ValueError('Invalid metrics credential')
        metrics = StageMetrics()
        server = PrivateMetricsServer((os.getenv('RAG_METRICS_BIND', '127.0.0.1'), int(os.getenv('RAG_METRICS_PORT', '9108'))), make_handler(metrics, token))
        _metrics, _server = metrics, server
        _thread = Thread(target=server.serve_forever, name='private-metrics', daemon=True)
        _thread.start()


def shutdown_private_exporter():
    global _metrics, _server, _thread
    with _lock:
        if _server is None:
            return
        _server.shutdown()
        _server.server_close()
        if _thread is not None:
            _thread.join(timeout=4)
        _metrics = _server = _thread = None


atexit.register(shutdown_private_exporter)


#: In-process observers of the same safe events (M8.1: the trace sink's stage
#: timings).  They receive a read-only view, never a label, and an observer
#: failure is swallowed: telemetry must not make a request or a job fail.
_event_observers: tuple = ()


def add_safe_event_observer(observer):
    global _event_observers
    with _lock:
        if observer not in _event_observers:
            _event_observers = (*_event_observers, observer)


def remove_safe_event_observer(observer):
    global _event_observers
    with _lock:
        _event_observers = tuple(item for item in _event_observers if item != observer)


def observe_safe_event(payload):
    if _metrics is not None:
        _metrics.observe(payload)
    observers = _event_observers
    if observers:
        view = MappingProxyType(dict(payload))
        for observer in observers:
            try:
                observer(view)
            except Exception:
                pass
