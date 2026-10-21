"""Generation-only university Modal Server, registered only after policy validation.

Use ``modal deploy -m scr.gpu_modal.query_path_inference.deployment::app``.
Importing configuration/helpers is offline; resolving ``app`` validates residency.
Legacy co-resident runtime modules are retained for migration tests, never deployed.
"""
from __future__ import annotations

import importlib
import os
import subprocess
import threading
import time
from pathlib import Path

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.query_path_inference import execution_evidence
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.image_build import CONTEXT_ENV, DOCKERFILE_ENV, verify_context
from scr.gpu_modal.query_path_inference.snapshot_runtime import SnapshotEngine
from scr.gpu_modal.query_path_inference.startup_timeline import mark
from scr.gpu_modal.shared.model_files import verify_model_content
from scr.gpu_modal.shared.server_process import stop_server_process, wait_for_server

HTTP_PORT = 8080
MODEL_PATH = Path('/weights/medmo/MedMO-8B-FP8')


def settings_environment(settings: QueryPathSettings) -> dict[str, str]:
    return {f'RAG_QUERY_{key.upper()}': str(value).lower() if isinstance(value, bool) else str(value)
            for key, value in settings.model_dump().items() if value is not None}


def server_options(settings: QueryPathSettings, *, bootstrap: bool = False) -> dict[str, object]:
    manifest = load_manifest()
    if bootstrap:
        manifest.require_deployable()
        if manifest.modal_url:
            raise ValueError('bootstrap requires an empty modal_url')
    else:
        manifest.require_ready()
    expected = (manifest.min_containers, manifest.max_containers, manifest.buffer_containers,
                manifest.target_concurrency, manifest.max_concurrency, manifest.scaledown_window)
    actual = (settings.min_containers, settings.max_containers, settings.buffer_containers,
              settings.target_inputs, settings.max_inputs, settings.scaledown_window_seconds)
    if actual != expected or settings.allow_scale_to_zero or not settings.verify_medmo_content:
        raise ValueError('settings must match the approved manifest profile; legacy min0 production path refused')
    if settings.medmo_content_manifest_sha256 != manifest.content_manifest_sha256:
        raise ValueError('model digest must match deployment manifest')
    if (settings.startup_timeout_seconds, settings.request_timeout_seconds) != (manifest.startup_timeout, manifest.request_timeout):
        raise ValueError('startup and request timeouts must match deployment manifest')
    if (settings.sglang_max_running_requests != manifest.max_concurrency
            or settings.enable_memory_snapshot != manifest.memory_snapshot or settings.vision_wire_diagnostic_request_id):
        raise ValueError('unapproved generation concurrency, snapshot or diagnostic')
    if manifest.enable_memory_snapshot and not manifest.memory_snapshot:
        raise ValueError('approved snapshot policy requires explicit memory_snapshot runtime activation')
    if any(gpu != manifest.gpu for gpu in manifest.gpu_fallback):
        raise ValueError('GPU fallback requires actual-GPU execution receipts before deployment')
    # SDK 1.6.2 App.server supports both parameters. CPU-only snapshots cannot
    # capture SGLang's CUDA state; enable the GPU alpha together or neither.
    snapshot_options = {'experimental_options': {'enable_gpu_snapshot': True}} if manifest.memory_snapshot and not bootstrap else {}
    return dict(gpu=manifest.gpu, port=HTTP_PORT, min_containers=manifest.min_containers,
                max_containers=manifest.max_containers, buffer_containers=manifest.buffer_containers,
                target_concurrency=manifest.target_concurrency, max_concurrency=manifest.max_concurrency,
                scaledown_window=manifest.scaledown_window, startup_timeout=manifest.startup_timeout,
                compute_region=manifest.compute_region, routing_region=manifest.routing_region,
                unauthenticated=False, enable_memory_snapshot=manifest.memory_snapshot and not bootstrap,
                env={**settings_environment(settings), 'ASSISTANT_MODAL_PROFILE': manifest.profile,
                     **({'ASSISTANT_MODAL_BOOTSTRAP': '1'} if bootstrap else {})},
                cpu=(0.125, 4), memory=(128, 32768), **snapshot_options)


def diagnostic_options(_settings: QueryPathSettings) -> dict[str, object]:
    raise ValueError('legacy Modal BGE/reranker diagnostic is not deployed; retrieval is local')


class Server:
    def prepare_snapshot(self) -> None:
        manifest = load_manifest()
        if not manifest.memory_snapshot or os.environ.get('ASSISTANT_MODAL_BOOTSTRAP') == '1':
            return
        manifest.require_ready()
        if hasattr(self, 'process') or hasattr(self, 'snapshot_engine'):
            raise ValueError('snapshot initialization requires a fresh container')
        # No transport, audit pipe/thread, token loader or runtime endpoint file
        # exists yet. Only the loopback model engine enters the clean snapshot.
        self.snapshot_engine = SnapshotEngine(manifest, QueryPathSettings.from_env())
        self.snapshot_engine.prepare()

    def start(self) -> None:
        manifest = load_manifest()
        if not manifest.modal_url and os.environ.get('ASSISTANT_MODAL_BOOTSTRAP') == '1':
            manifest.require_deployable()
            # Publish metadata without opening inference or loading weights.
            self.process = subprocess.Popen(
                ['python', '-m', 'scr.gpu_modal.query_path_inference.bootstrap_http'],
                start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        try:
            manifest.require_ready()
            deadline = time.monotonic() + manifest.startup_timeout
            snapshot_engine = getattr(self, 'snapshot_engine', None)
            if manifest.memory_snapshot:
                mark('snapshot_restore_begin')
                if snapshot_engine is None:
                    raise ValueError('snapshot engine was not prepared; refusing a second model launch')
                snapshot_engine.resume(manifest, deadline=deadline)
            verify_model_content(MODEL_PATH, Path(__file__).with_name('medmo_content_manifest.json'),
                                 expected_sha256=manifest.content_manifest_sha256, deadline=deadline)
            read_fd, write_fd = os.pipe()
            try:
                self.process = subprocess.Popen(
                    ['python', '-m', 'scr.gpu_modal.query_path_inference.generation_http'], start_new_session=True,
                    env={**os.environ, 'ASSISTANT_EXECUTION_AUDIT_FD': str(write_fd),
                         **({'ASSISTANT_GENERATION_ENGINE_PID': str(snapshot_engine.process.pid)} if snapshot_engine else {})},
                    pass_fds=(write_fd,),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except BaseException:
                os.close(read_fd)
                raise
            finally:
                os.close(write_fd)
            self.audit_thread = threading.Thread(target=execution_evidence.relay, args=(read_fd, manifest), daemon=True)
            self.audit_thread.start()
            try:
                wait_for_server(self.process, HTTP_PORT, max(0, deadline - time.monotonic()), engine='generation')
                mark('generation_transport_ready')
            except BaseException:
                stop_server_process(self.process)
                raise
        except BaseException:
            Server.stop(self)
            raise

    def stop(self) -> None:
        stop_server_process(getattr(self, 'process', None))
        thread = getattr(self, 'audit_thread', None)
        if thread:
            thread.join(timeout=1)
        engine = getattr(self, 'snapshot_engine', None)
        if engine:
            engine.close()


def build_app():
    import modal  # noqa: PLC0415 - offline planning must not require the deployment SDK

    # Load the optional SDK adapter only on deployment, keeping configuration
    # and offline plans usable without Modal installed.
    modal_server = importlib.import_module('scr.gpu_modal.query_path_inference.modal_server')

    manifest = load_manifest()
    options = server_options(QueryPathSettings.from_env(), bootstrap=os.environ.get('ASSISTANT_MODAL_BOOTSTRAP') == '1')
    # The approved image contains the reviewed code and content manifest. Only
    # deployment policy is mounted; serving source is never overlaid at deploy.
    if manifest.image_source == 'modal_build':
        context_value, recipe_value = os.environ.get(CONTEXT_ENV), os.environ.get(DOCKERFILE_ENV)
        if not context_value or not recipe_value:
            raise ValueError('Modal builds require the isolated context staged by prepare2 run')
        context, recipe = Path(context_value), Path(recipe_value)
        verify_context(manifest, context, recipe)
        # Explicit ignore disables SDK auto-discovery of checkout .dockerignore.
        image = modal.Image.from_dockerfile(recipe, context_dir=context, ignore=[])
    else:
        pull_options = {'secret': modal.Secret.from_name(manifest.image_pull_secret)} if manifest.image_pull_secret else {}
        image = modal.Image.from_registry(manifest.image_ref, **pull_options)
    image = image.add_local_file(
        Path(os.environ.get('ASSISTANT_MODAL_MANIFEST', Path(__file__).resolve().parents[3] / 'infrastructure/modal/manifest.toml')),
        '/app/infrastructure/modal/manifest.toml', copy=False)
    application = modal.App(manifest.app_name)
    # Modal imports this class afresh in the container. Its lifecycle decorators
    # live in the image too; source inclusion and serialization stay disabled.
    application.server(name='Server', image=image, include_source=False,
        volumes={'/weights/medmo': modal.Volume.from_name('medmo-model')}, **options)(
            modal_server.SnapshotServer if options['enable_memory_snapshot'] else modal_server.Server)
    return application


def __getattr__(name: str):
    if name == 'app':
        application = build_app()
        globals()['app'] = application
        return application
    raise AttributeError(name)
