"""Stateless generation transport; no retrieval model, tools or persistent cache."""
from __future__ import annotations

import asyncio
import os
import resource
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.query_path_inference import execution_evidence
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.http_server import _read_json_body, _validate_chat_payload
from scr.gpu_modal.query_path_inference.runtime import QueryRuntime, default_query_model_paths
from scr.gpu_modal.query_path_inference.startup_timeline import mark
from scr.gpu_modal.query_path_inference.vision_contract import prepare_vision_overlay
from scr.gpu_modal.shared.model_files import verify_model_content
from scr.gpu_modal.shared.server_process import stop_server_process, wait_for_server


def child_environment(cache: str) -> dict[str, str]:
    allowed = {'PATH', 'LD_LIBRARY_PATH', 'CUDA_VISIBLE_DEVICES', 'PYTHONPATH', 'HOME'}
    return {**{k: v for k, v in os.environ.items() if k in allowed},
            'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1', 'HF_HUB_DISABLE_TELEMETRY': '1',
            'DO_NOT_TRACK': '1', 'HF_HOME': cache, 'SGLANG_LOGGING_LEVEL': 'warning'}


def generation_command(settings: QueryPathSettings, model: Path) -> list[str]:
    runtime = QueryRuntime(settings=settings, paths=default_query_model_paths(), port=8000)
    command = runtime.sglang_command()
    command[command.index('--model-path') + 1] = str(model)
    command[command.index('--served-model-name') + 1] = load_manifest().model_id
    if '--enable-metrics' in command:
        command.remove('--enable-metrics')
    # No reuse across requests and no request/body logging.
    command += ['--disable-radix-cache', '--log-level', 'warning']
    return command


class RestoredEngineProcess:
    """Liveness only; the Modal parent owns and stops the restored process."""

    def __init__(self, pid: int):
        if pid <= 1:
            raise ValueError('invalid restored engine process')
        self.pid = pid

    def poll(self):
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return 1
        return None


def create_app(*, restored_process=None) -> FastAPI:
    manifest = load_manifest()
    manifest.require_ready()
    settings = QueryPathSettings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if restored_process is not None:
            if not manifest.memory_snapshot:
                raise ValueError('restored engine requires the manifest snapshot opt-in')
            # The parent verified weights and resumed the engine after restore.
            # All HTTP clients and request/execution IDs are created anew here.
            await asyncio.to_thread(wait_for_server, restored_process, 8000, manifest.startup_timeout, engine='generation')
            async with httpx.AsyncClient(base_url='http://127.0.0.1:8000', timeout=manifest.request_timeout,
                                        follow_redirects=False, trust_env=False) as client:
                app.state.process = restored_process
                app.state.client = client
                app.state.settings = settings
                yield
            return
        if manifest.memory_snapshot:
            raise ValueError('snapshot transport requires a restored engine; refusing duplicate weights load')
        mark('generation_init_begin')
        paths = default_query_model_paths()
        verify_model_content(paths.medmo_model, Path(__file__).with_name('medmo_content_manifest.json'),
                             expected_sha256=manifest.content_manifest_sha256,
                             deadline=time.monotonic() + manifest.startup_timeout)
        with tempfile.TemporaryDirectory(prefix='generation-') as directory:
            overlay = Path(directory) / 'model'
            overlay.mkdir()
            prepare_vision_overlay(paths.medmo_model, overlay)
            process = subprocess.Popen(generation_command(settings, overlay), start_new_session=True,
                                       env=child_environment(directory), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                await asyncio.to_thread(wait_for_server, process, 8000, manifest.startup_timeout, engine='generation')
                mark('generation_engine_ready')
                async with httpx.AsyncClient(base_url='http://127.0.0.1:8000', timeout=manifest.request_timeout,
                                            follow_redirects=False, trust_env=False) as client:
                    app.state.process = process
                    app.state.client = client
                    app.state.settings = settings
                    yield
            finally:
                stop_server_process(process)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get('/readyz')
    @app.get('/health')
    async def health(request: Request):
        if request.app.state.process.poll() is not None:
            raise HTTPException(503, 'generation unavailable')
        try:
            result = await request.app.state.client.get('/health', timeout=3)
        except httpx.HTTPError:
            raise HTTPException(503, 'generation unavailable') from None
        if result.status_code != 200:
            raise HTTPException(503, 'generation unavailable')
        return {'status': 'ready'}

    @app.post('/v1/chat/completions')
    async def chat(request: Request):
        if manifest.profile != 'production':
            raise HTTPException(503, 'non-serving-test profile cannot serve generation')
        body = await _read_json_body(request, manifest.request_bytes)
        if body.get('model', manifest.model_id) not in {manifest.model_id, manifest.legacy_model_id}:
            raise HTTPException(400, 'unsupported model')
        body['model'] = 'rag-query-medmo'  # validation helper's internal model identity
        if await _validate_chat_payload(body, max_new_tokens=settings.max_new_tokens):
            raise HTTPException(400, 'streaming is disabled')
        body['model'] = manifest.model_id
        if any(k in body for k in ('tools', 'tool_choice', 'functions', 'logprobs', 'return_logprob', 'lora_path')):
            raise HTTPException(400, 'unsupported generation option')
        started = time.time_ns() // 1_000_000
        try:
            result = await request.app.state.client.post('/v1/chat/completions', json=body)
        except httpx.HTTPError:
            raise HTTPException(503, 'generation unavailable') from None
        if not 200 <= result.status_code < 300:
            raise HTTPException(503, 'generation unavailable')
        receipt = execution_evidence.execution_receipt(manifest, request_id=body.get('rid'),
            http_request_id=request.headers.get('x-request-id'), started_at_ms=started, completed_at_ms=time.time_ns() // 1_000_000)
        headers = {'X-University-Execution-ID': receipt['execution_id']} if execution_evidence.emit(receipt) else {}
        return Response(result.content, media_type='application/json', headers=headers)

    return app


def main():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    pid = os.environ.get('ASSISTANT_GENERATION_ENGINE_PID')
    app = create_app(restored_process=RestoredEngineProcess(int(pid))) if pid is not None else create_app()
    uvicorn.run(app, host='0.0.0.0', port=8080, workers=1, access_log=False, log_level='critical')


if __name__ == '__main__':
    main()
