"""ASGI instrumentation around LOAD-owned fakes; no fake protocol/content is duplicated."""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib
import os
from pathlib import Path
from threading import Thread
import time

from prometheus_client import CollectorRegistry, Counter, Histogram, ProcessCollector, generate_latest


def instrument(application, name, registry):
    requests=Counter('rag_fake_requests_total','Synthetic backend HTTP requests',['fake','method','status'],registry=registry)
    duration=Histogram('rag_fake_request_duration_seconds','Synthetic backend latency',['fake'],registry=registry)
    async def wrapped(scope,receive,send):
        if scope['type']!='http':
            return await application(scope,receive,send)
        start=time.monotonic();status='500'
        method=scope['method'] if scope['method'] in {'GET','POST','PUT','PATCH','DELETE','HEAD','OPTIONS'} else 'OTHER'
        async def response(message):
            nonlocal status
            if message['type']=='http.response.start':status=str(message['status'])
            await send(message)
        try:
            await application(scope,receive,response)
        finally:
            requests.labels(name,method,status).inc()
            duration.labels(name).observe(time.monotonic()-start)
    return wrapped


def create_app():
    name=os.environ['FAKE_MODULE']
    if name not in {'fake_frappe','fake_modal'}:raise ValueError('unknown LOAD fake')
    application=importlib.import_module(name).app
    registry=CollectorRegistry();ProcessCollector(registry=registry)
    token=Path('/run/metrics/token').read_text().strip().encode()
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path!='/metrics' or not hmac.compare_digest(self.headers.get('Authorization','').encode(),b'Bearer '+token):
                self.send_response(403);self.end_headers();return
            body=generate_latest(registry)
            self.send_response(200);self.send_header('Content-Type','text/plain; version=0.0.4')
            self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def log_message(self,*args):pass
    server=HTTPServer(('0.0.0.0',9108),Handler)
    Thread(target=server.serve_forever,daemon=True).start()
    return instrument(application,name,registry)
