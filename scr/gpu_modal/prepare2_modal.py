"""The Modal objects ``prepare2 run`` uses: two ephemeral apps, their images, the Volumes.

Imported only on the ``run`` path (``prepare2._real_prepare``) and inside the
container, so importing ``scr.gpu_modal.prepare2`` -- for ``plan``, ``--help``
or tests -- never touches Modal.  Nothing here is ever deployed: ``prepare2``
enters ``app.run()``, which Modal stops when the block exits.

Two apps, so only the selected work builds an image: ``app`` (CPU downloads,
huggingface-hub + pydantic) runs for every preparation; ``requantize_app``
(one L4, torch/llm-compressor) is entered only for
``--medmo-source requantize``.  An ``Image`` definition is lazy: Modal builds
it only for the functions of the app being run.

Each image carries a snapshot of ``scr/gpu_modal`` copied when the run started
(``include_source=False``; ``prepare2.with_source_snapshot``), never the live
working tree.  ``Volume.from_name(..., create_if_missing=True)`` reuses a
Volume that already exists, empty or not.
"""

from __future__ import annotations

from pathlib import Path

import modal

from . import account_names as ACCOUNT
from . import prepare2 as core

app = modal.App(ACCOUNT.PREPARE2_APP, include_source=False)
requantize_app = modal.App(ACCOUNT.PREPARE2_APP, include_source=False)
download_image = modal.Image.debian_slim(python_version="3.12").pip_install(*core.DOWNLOAD_PACKAGES)
quantize_image = modal.Image.debian_slim(python_version="3.12").pip_install(
    *core.DOWNLOAD_PACKAGES, *core.QUANTIZE_PACKAGES,
)
if modal.is_local():
    download_image = core.with_source_snapshot(download_image)
    quantize_image = core.with_source_snapshot(quantize_image)
volumes = {core.volume_mount(name): modal.Volume.from_name(name, create_if_missing=True) for name in ACCOUNT.VOLUMES}


@app.function(image=download_image, volumes=volumes, cpu=core.PREPARE_CPU_CORES, memory=core.PREPARE_MEMORY_MIB,
              timeout=core.PREPARE_TIMEOUT_SECONDS, max_containers=1, retries=0)
def prepare_artifact(spec: dict, force: bool = False) -> dict:
    if spec.get('volume') != 'medmo-model' or spec.get('key') != 'MedMO-8B-FP8':
        raise ValueError('Modal retrieval preparation is retired')
    result = core.prepare_artifact_at(spec, Path(core.volume_mount(spec["volume"])), force=force,
                                      download=core.downloader_for(spec))
    volumes[core.volume_mount(spec["volume"])].commit()
    return result


@requantize_app.function(image=quantize_image, gpu=core.QUANTIZE_GPU, volumes=volumes, cpu=core.QUANTIZE_CPU_CORES,
                         memory=core.QUANTIZE_MEMORY_MIB, timeout=core.QUANTIZE_TIMEOUT_SECONDS, max_containers=1, retries=0)
def requantize_artifact(spec: dict, force: bool = False) -> dict:
    if spec.get('volume') != 'medmo-model' or spec.get('key') != 'MedMO-8B-FP8':
        raise ValueError('Modal retrieval preparation is retired')
    result = core.prepare_artifact_at(spec, Path(core.volume_mount(spec["volume"])), force=force,
                                      download=core.downloader_for(spec), quantize=core._requantize_medmo)
    volumes[core.volume_mount(spec["volume"])].commit()
    return result
