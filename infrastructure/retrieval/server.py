"""TLS-only, offline BGE-M3 + reranker contracts; no request logging."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from infrastructure.retrieval.models import PINS, verify_models
from infrastructure.retrieval.scheduler import Busy, ProcessLane, Scheduler, cpu_cores, interactive_concurrency, single_process

MODELS = {'embeddings': 'bge-m3', 'hybrid/embeddings': 'bge-m3-hybrid-v1', 'rerank': 'bge-reranker-v2-m3'}
MAX_BYTES = 256 * 1024


def create_app(scheduler=None, *, credential=None, configuration=None):
    @asynccontextmanager
    async def lifespan(app):
        nonlocal scheduler, credential, configuration
        lanes = []
        try:
            if scheduler is None:
                credential = Path(os.environ['RETRIEVAL_TOKEN_FILE']).read_text().strip()
                if len(credential) < 32:
                    raise ValueError('retrieval credential unavailable')
                configuration_bytes = Path(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE']).read_bytes()
                configuration = json.loads(configuration_bytes)
                app.state.manifest_sha256 = hashlib.sha256(configuration_bytes).hexdigest()
                artifacts = verify_models(Path(os.environ['RETRIEVAL_MODELS_ROOT']), os.environ['RETRIEVAL_MANIFEST_SHA256'])
                for role, model in (('embedding', 'bge-m3'), ('reranker', 'bge-reranker-v2-m3')):
                    files = artifacts['models'][model]['files']
                    model_digest = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                    pin = configuration[role]
                    if pin['model'] != model or pin['model_digest'] != model_digest or pin['tokenizer_digest'] != files.get('tokenizer.json'):
                        raise ValueError('retrieval artifact pins mismatch')
                # The CPU pool can run several independent jobs. Preserve one
                # GPU model copy when the optional CUDA profile is selected.
                shared = single_process()
                concurrency = 1 if shared else interactive_concurrency() if os.getenv('RETRIEVAL_DEVICE', 'cpu') == 'cpu' else 1
                # Match torch intra-op threads to cores available per active
                # interactive worker, respecting container quota/affinity.
                os.environ['OMP_NUM_THREADS'] = str(max(1, cpu_cores() // concurrency))
                for index in range(1 if shared else concurrency + 1):
                    device = os.environ.get('RETRIEVAL_DEVICE', 'cpu') if index < concurrency else 'cpu'
                    dtype = os.environ.get('RAG_RETRIEVAL_DTYPE') or os.environ.get('RETRIEVAL_DTYPE', 'int8')
                    if index == concurrency and os.environ.get('RETRIEVAL_DEVICE') == 'cuda:0':
                        dtype = 'int8'
                    lane = ProcessLane(os.environ['RETRIEVAL_MODELS_ROOT'], os.environ['RETRIEVAL_MANIFEST_SHA256'], dtype, device)
                    lanes.append(lane)
                    await lane.receive(timeout=900)
                scheduler = Scheduler(lanes if shared else lanes[:-1], lanes[-1],
                    limit=int(os.getenv('RETRIEVAL_QUEUE_LIMIT', '32')),
                    queue_timeout=float(os.getenv('RETRIEVAL_QUEUE_TIMEOUT_SECONDS', '30')))
            await scheduler.start()
            app.state.ready = True
            yield
        finally:
            app.state.ready = False
            if scheduler:
                await scheduler.close()
            for lane in lanes:
                lane.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ready = False
    # Tests may inject a configuration; production fingerprints the bytes
    # actually loaded and validated above, never the caller's expected digest.
    app.state.manifest_sha256 = hashlib.sha256(json.dumps(configuration, sort_keys=True, separators=(',', ':')).encode()).hexdigest() if configuration else None

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _error):
        return JSONResponse({'error': 'invalid_request'}, status_code=422)

    @app.get('/health')
    @app.get('/healthz')
    async def health():
        return {'status': 'ok'}

    @app.get('/readyz')
    @app.get('/health/ready')
    async def ready():
        available = app.state.ready and getattr(scheduler, 'healthy', True)
        return JSONResponse({'status': 'ready' if available else 'unavailable', 'manifest_sha256': app.state.manifest_sha256},
                            status_code=200 if available else 503, headers={'Cache-Control': 'no-store'})

    async def handle(route, request):
        if not app.state.ready or not getattr(scheduler, 'healthy', True):
            raise HTTPException(503, 'retrieval unavailable', headers={'Retry-After': '1'})
        if credential is not None:
            authorization = request.headers.getlist('authorization')
            if len(authorization) != 1 or not secrets.compare_digest(authorization[0], 'Bearer ' + credential):
                raise HTTPException(401, 'retrieval authorization required')
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_BYTES:
                raise HTTPException(413, 'request too large')
        try:
            body = json.loads(raw)
            model = 'bge-m3' if configuration and route == 'hybrid/embeddings' else MODELS[route]
            allowed_models = {model}
            if route == 'hybrid/embeddings':
                allowed_models.add(MODELS[route])
                if not configuration:
                    allowed_models.add('bge-m3-hybrid')  # Preserve the original local contract.
            if not isinstance(body, dict) or body.get('model') not in allowed_models:
                raise ValueError()
            model = body['model']
            priority = body.get('priority') if configuration else request.headers.get('x-retrieval-priority', 'interactive')
            if configuration:
                pin = configuration['reranker' if route == 'rerank' else 'embedding']
                if (body.get('model_digest'), body.get('tokenizer_digest')) != (pin['model_digest'], pin['tokenizer_digest']):
                    raise ValueError()
                if route != 'rerank' and body.get('normalization') != pin['normalization']:
                    raise ValueError()
                if request.headers.get('x-retrieval-priority') != priority:
                    raise ValueError()
            if priority not in {'interactive', 'batch'}:
                raise ValueError()
            values = body.get('documents') if route == 'rerank' else body.get('input')
            if route != 'rerank' and isinstance(values, str):
                values = [values]
            if not isinstance(values, list) or not 1 <= len(values) <= (20 if route == 'rerank' else 32):
                raise ValueError()
            query = body.get('query', '')
            if not isinstance(query, str) or (route == 'rerank' and not query.strip()) or len(query) > 16384:
                raise ValueError()
            if any(not isinstance(v, str) or not v.strip() or len(v) > 16384 for v in values):
                raise ValueError()
        except (ValueError, TypeError, UnicodeDecodeError):
            raise HTTPException(422, 'invalid request') from None
        try:
            # Batch documents are individual tasks so interactive work can run
            # between them; a long forward pass can also be OS-suspended.
            if priority == 'batch':
                rows = []
                for value in values:
                    result = await scheduler.submit(priority, 'rerank' if route == 'rerank' else 'embedding', [value], query)
                    rows.extend(result)
                for i, row in enumerate(rows):
                    row['index'] = i
            else:
                rows = await scheduler.submit(priority, 'rerank' if route == 'rerank' else 'embedding', values, query)
        except Busy:
            raise HTTPException(429, 'retrieval admission refused', headers={'Retry-After': '1'}) from None
        except Exception:  # noqa: BLE001 - student content must not enter logs/errors
            raise HTTPException(503, 'retrieval unavailable', headers={'Retry-After': '1'}) from None
        if route == 'embeddings':
            rows = [{k: v for k, v in row.items() if k != 'sparse_embedding'} for row in rows]
        response = {'object': 'list', 'model': model, 'data': rows}
        if configuration:
            response.update(model_digest=pin['model_digest'], tokenizer_digest=pin['tokenizer_digest'])
            if route != 'rerank':
                response['normalization'] = pin['normalization']
        if route != 'embeddings':
            response['model_revision'] = PINS['bge-reranker-v2-m3' if route == 'rerank' else 'bge-m3'][1]
        return response

    @app.post('/v1/embeddings')
    async def embeddings(request: Request):
        return await handle('embeddings', request)

    @app.post('/v1/hybrid/embeddings')
    async def hybrid(request: Request):
        return await handle('hybrid/embeddings', request)

    @app.post('/v1/rerank')
    async def rerank(request: Request):
        return await handle('rerank', request)

    return app


def main():
    import uvicorn  # noqa: PLC0415 - entrypoint only

    # No access/error tracebacks from uvicorn: model errors use stable codes.
    uvicorn.run(create_app(), host='0.0.0.0', port=8443, workers=1, access_log=False, log_config=None, log_level='critical', ssl_certfile=os.environ['RETRIEVAL_TLS_CERT'], ssl_keyfile=os.environ['RETRIEVAL_TLS_KEY'])


if __name__ == '__main__':
    main()
