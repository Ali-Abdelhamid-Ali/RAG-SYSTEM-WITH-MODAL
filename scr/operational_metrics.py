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


class StageMetrics:
    def __init__(self):
        self.registry = CollectorRegistry()
        ProcessCollector(registry=self.registry)
        self.events = Counter('rag_stage_events', 'Existing stage events (not unique requests)', ['stage', 'event', 'outcome'], registry=self.registry)
        self.duration = Histogram('rag_stage_duration_seconds', 'Terminal stage duration', ['stage', 'outcome'], buckets=(.01,.05,.1,.5,1,2,5,10,30,60,120,300,600,900), registry=self.registry)
        # M4.12: the cost ledger is opt-in, so this counter is how paid calls
        # are priced afterwards.  It counts gateway call units, not money.
        self.paid_calls = Counter('rag_paid_calls', 'Paid model calls let through the cost guard (call units, not money)', ['category', 'site', 'ledger_mode'], registry=self.registry)

    def _observe_paid_call(self, payload, finite_values):
        labels = []
        for field in ('paid_category', 'paid_site', 'ledger_mode'):
            value = payload.get(field)
            labels.append(value if value in finite_values[field] else 'unknown')
        count = payload.get('count')
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            count = 1
        self.paid_calls.labels(*labels).inc(count)

    def observe(self, payload):
        from scr.observability import _FINITE_VALUES, _STAGES
        if payload.get('event') == 'paid_call':
            self._observe_paid_call(payload, _FINITE_VALUES)
            return
        stage = payload.get('stage')
        event = payload.get('event')
        outcome = payload.get('outcome', 'unknown')
        if stage not in _STAGES or event not in {'stage_begin', 'stage_end', 'stage_failure'}:
            return
        if outcome not in {'success', 'failure', 'cancelled'}:
            outcome = 'unknown'
        self.events.labels(stage, event, outcome).inc()
        duration = payload.get('duration_ms')
        if event != 'stage_begin' and isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0:
            self.duration.labels(stage, outcome).observe(duration / 1000)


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
            body = generate_latest(metrics.registry)
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; version=0.0.4; charset=utf-8')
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
