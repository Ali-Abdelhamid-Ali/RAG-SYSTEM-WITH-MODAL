"""Independent authenticated Modal Server; SDK registration is explicit/lazy."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from scr.gpu_modal.manifest import DEFAULT_MANIFEST as GENERATION_MANIFEST
from scr.gpu_modal.retrieval_server.config import DEFAULT_MANIFEST, VOLUME, WEIGHTS_PATH
from scr.gpu_modal.retrieval_server.config import read_manifest as load_retrieval_manifest
from scr.gpu_modal.shared.server_process import stop_server_process, wait_for_server


def server_options(manifest) -> dict:
    manifest.require_ready()
    return dict(gpu=manifest.gpu, port=8080, min_containers=manifest.min_containers, max_containers=manifest.max_containers,
                buffer_containers=manifest.buffer_containers, target_concurrency=1, max_concurrency=1,
                scaledown_window=manifest.scaledown_window, startup_timeout=manifest.startup_timeout,
                compute_region=manifest.compute_region, routing_region=manifest.routing_region,
                unauthenticated=False, enable_memory_snapshot=False, include_source=False,
                cpu=(0.125, 4), memory=(128, 8192), env=runtime_environment())


def runtime_environment() -> dict[str, str]:
    return {'ASSISTANT_MODAL_RETRIEVAL_MANIFEST': '/root/infrastructure/modal/retrieval-manifest.toml',
            'ASSISTANT_MODAL_MANIFEST': '/root/infrastructure/modal/manifest.toml',
            'ASSISTANT_RETRIEVAL_MANIFEST_FILE': '/root/infrastructure/modal/retrieval-cloud.json',
            'ASSISTANT_RETRIEVAL_MANIFEST_SHA256': os.environ['ASSISTANT_RETRIEVAL_MANIFEST_SHA256'],
            'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1', 'HF_HUB_DISABLE_TELEMETRY': '1', 'DO_NOT_TRACK': '1'}


def policy_image(modal, manifest):
    # Serving code comes exclusively from the approved image digest. Only
    # non-secret deployment policy is mounted; never overlay working-tree code.
    pull_options = {'secret': modal.Secret.from_name(manifest.image_pull_secret)} if manifest.image_pull_secret else {}
    return (modal.Image.from_registry(manifest.image_ref, **pull_options)
            .add_local_file(Path(os.environ.get('ASSISTANT_MODAL_RETRIEVAL_MANIFEST', DEFAULT_MANIFEST)),
                            '/root/infrastructure/modal/retrieval-manifest.toml', copy=False)
            .add_local_file(Path(os.environ.get('ASSISTANT_MODAL_MANIFEST', GENERATION_MANIFEST)),
                            '/root/infrastructure/modal/manifest.toml', copy=False)
            .add_local_file(Path(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE']),
                            '/root/infrastructure/modal/retrieval-cloud.json', copy=False))


class Server:
    def start(self):
        manifest = load_retrieval_manifest()
        manifest.require_ready()
        self.scratch = tempfile.TemporaryDirectory(prefix='reranker-runtime-')
        env = {**os.environ, 'HF_HOME': self.scratch.name, 'TMPDIR': self.scratch.name,
               'PYTHONDONTWRITEBYTECODE': '1', 'TOKENIZERS_PARALLELISM': 'false'}
        try:
            self.process = subprocess.Popen(['python', '-m', 'scr.gpu_modal.retrieval_server.http_server'],
                                            env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            wait_for_server(self.process, 8080, manifest.startup_timeout, engine='reranker')
        except BaseException:
            self.stop()
            raise

    def stop(self):
        stop_server_process(getattr(self, 'process', None))
        if hasattr(self, 'scratch'):
            self.scratch.cleanup()


def build_app():
    manifest = load_retrieval_manifest()
    options = server_options(manifest)
    import modal  # noqa: PLC0415 - offline plan needs no SDK

    application = modal.App(manifest.app_name)
    user_cls = Server if isinstance(Server, type) else Server._get_user_cls()
    if not getattr(user_cls, '_modal_lifecycle_decorated', False):
        user_cls.start = modal.enter()(user_cls.start)
        user_cls.stop = modal.exit()(user_cls.stop)
        user_cls._modal_lifecycle_decorated = True
    globals()['Server'] = application.server(name=manifest.server_class, image=policy_image(modal, manifest),
        volumes={str(WEIGHTS_PATH.parent): modal.Volume.from_name(VOLUME)}, **options)(user_cls)
    return application


def __getattr__(name):
    if name == 'app':
        application = build_app()
        globals()['app'] = application
        return application
    raise AttributeError(name)
