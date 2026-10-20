"""Bounded rerank wire contract; Modal proxy authenticates before this socket."""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from scr.gpu_modal.retrieval_server.config import WEIGHTS_PATH, reranker_spec, wire_pins
from scr.gpu_modal.retrieval_server.config import read_manifest as load_retrieval_manifest
from scr.gpu_modal.retrieval_server.engine import Engine


def create_app(*, engine=None, manifest=None):
    manifest = manifest or load_retrieval_manifest()
    manifest.require_ready()
    pins = wire_pins()
    pending = None

    @asynccontextmanager
    async def lifespan(app):
        nonlocal engine
        engine = engine or await asyncio.to_thread(Engine, WEIGHTS_PATH, manifest.rerank_max_length)
        app.state.ready = True
        try:
            yield
        finally:
            app.state.ready = False
            # A cancelled HTTP waiter never releases GPU admission early.
            if pending is not None:
                with contextlib.suppress(Exception):
                    await asyncio.shield(pending)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ready = False

    @app.get('/health')
    @app.get('/readyz')
    async def ready():
        return JSONResponse({'status': 'ready' if app.state.ready else 'unavailable'},
                            status_code=200 if app.state.ready else 503, headers={'Cache-Control': 'no-store'})

    @app.post('/v1/rerank')
    async def rerank(request: Request):
        nonlocal pending
        if not app.state.ready:
            raise HTTPException(503, 'retrieval unavailable')
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > manifest.request_bytes:
                raise HTTPException(413, 'request too large')
            raw.extend(chunk)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or any(body.get(key) != value for key, value in pins.items()):
                raise ValueError
            priority = body.get('priority')
            # The existing cloud gateway sets priority in the signed body;
            # its local-only priority header is absent on Modal requests.
            header = request.headers.get('x-retrieval-priority')
            if priority not in {'interactive', 'batch'} or (header is not None and header != priority):
                raise ValueError
            query, documents = body.get('query'), body.get('documents')
            if not isinstance(query, str) or not query.strip() or len(query) > 16384:
                raise ValueError
            if not isinstance(documents, list) or not 1 <= len(documents) <= 20:
                raise ValueError
            if any(not isinstance(v, str) or not v.strip() or len(v) > 16384 for v in documents):
                raise ValueError
        except (ValueError, TypeError, UnicodeDecodeError):
            raise HTTPException(422, 'invalid request') from None
        if pending is not None and not pending.done():
            raise HTTPException(429, 'retrieval admission refused', headers={'Retry-After': '1'})
        # No await between admission and publication of the task; one worker,
        # no queue, no retries, and no opportunity for concurrent GPU calls.
        pending = asyncio.create_task(asyncio.to_thread(engine.infer, query, documents))
        def finished(task):
            nonlocal pending
            # Drop completed tasks, including exception tracebacks that may
            # retain inference arguments. Also consume late exceptions after
            # a cancelled HTTP waiter, without printing their contents.
            if pending is task:
                pending = None
            if not task.cancelled():
                task.exception()

        pending.add_done_callback(finished)
        try:
            rows = await asyncio.wait_for(asyncio.shield(pending), timeout=manifest.request_timeout)
            if not isinstance(rows, list) or len(rows) != len(documents):
                raise ValueError
            safe_rows = []
            for index, row in enumerate(rows):
                score = row['relevance_score']
                if type(row['index']) is not int or row['index'] != index or type(score) not in {int, float} or not math.isfinite(score) or not 0 <= score <= 1:
                    raise ValueError
                safe_rows.append({'index': index, 'relevance_score': score})
        except Exception:  # noqa: BLE001 - never expose input-bearing model exceptions
            raise HTTPException(503, 'retrieval unavailable', headers={'Retry-After': '1'}) from None
        return {'object': 'list', **pins, 'model_revision': reranker_spec()['revision'], 'data': safe_rows}

    return app


def main():
    import uvicorn  # noqa: PLC0415 - child process entrypoint

    uvicorn.run(create_app(), host='0.0.0.0', port=8080, workers=1, access_log=False, log_config=None, log_level='critical')


if __name__ == '__main__':
    main()
