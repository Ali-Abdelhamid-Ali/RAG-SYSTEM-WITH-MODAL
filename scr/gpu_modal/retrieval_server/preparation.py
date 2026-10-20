"""Weight-only preparation; never receives query or passage data."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from scr.gpu_modal.retrieval_server.config import VOLUME, WEIGHTS_PATH, reranker_spec
from scr.gpu_modal.retrieval_server.engine import verify_weights
from scr.gpu_modal.retrieval_server.modal_server import policy_image, runtime_environment


def prepare_weights():
    # These imports/network are reached only by an explicit approved run.
    import modal  # noqa: PLC0415
    from huggingface_hub import snapshot_download  # noqa: PLC0415

    if WEIGHTS_PATH.exists():
        verify_weights(WEIGHTS_PATH)
        return  # Existing corrupt or additional artifacts refuse, never overwrite.
    spec = reranker_spec()
    with tempfile.TemporaryDirectory(prefix='reranker-download-') as scratch:
        source = Path(scratch).resolve() / 'model'
        snapshot_download(repo_id=spec['repository'], revision=spec['revision'], allow_patterns=list(spec['files']),
                          local_dir=source, local_files_only=False)
        shutil.rmtree(source / '.cache', ignore_errors=True)
        verify_weights(source)
        # Publish only a complete verified inventory. Serial deployment tool
        # invocations are required; preparation never sees student payloads.
        staged = WEIGHTS_PATH.with_name('.staging-reranker')
        if staged.exists():
            shutil.rmtree(staged)
        shutil.copytree(source, staged)
        verify_weights(staged)
        staged.rename(WEIGHTS_PATH)
        modal.Volume.from_name(VOLUME).commit()


def prepare(manifest):
    manifest.require_ready()
    import modal  # noqa: PLC0415

    app = modal.App(manifest.app_name + '-prepare')
    # Preparation needs public pinned weights, not inference data. Disable
    # telemetry/offline overrides only here; the serving image stays offline.
    environment = {**runtime_environment(), 'HF_HUB_OFFLINE': '0', 'TRANSFORMERS_OFFLINE': '0',
                   'HF_HUB_DISABLE_PROGRESS_BARS': '1'}
    function = app.function(name='prepare_reranker', image=policy_image(modal, manifest),
                            env=environment, volumes={str(WEIGHTS_PATH.parent): modal.Volume.from_name(VOLUME, create_if_missing=True)},
                            region=manifest.compute_region, timeout=1800, max_containers=1,
                            enable_memory_snapshot=False, include_source=False)(prepare_weights)
    with app.run():
        function.remote()
