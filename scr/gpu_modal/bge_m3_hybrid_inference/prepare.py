"""Prepare the pinned BGE-M3 hybrid model once on the shared Modal volume."""

from pathlib import Path
import json

import modal

from ..shared.model_files import validate_model_artifacts
from .model_provenance import MODEL_REVISION, PROVENANCE_FILE, REPOSITORY

app = modal.App("bge-m3-hybrid-preparation")
image = modal.Image.debian_slim(python_version="3.11").pip_install("huggingface-hub>=0.27")
volume = modal.Volume.from_name("rag-models", create_if_missing=True)
# Keep the pinned hybrid comparison weights separate from the dense SGLang
# service's existing volume path.  Preparing or validating this revision must
# never rewrite files served by the live dense endpoint.
DESTINATION = Path("/models/source/bge-m3-hybrid-5617a9f61b028005")


@app.function(image=image, volumes={"/models": volume})
def prepare(force: bool = False) -> str:
    from huggingface_hub import snapshot_download

    snapshot_download(repo_id=REPOSITORY, revision=MODEL_REVISION, local_dir=str(DESTINATION), force_download=force)
    validate_model_artifacts(DESTINATION)
    (DESTINATION / PROVENANCE_FILE).write_text(
        json.dumps({"repository": REPOSITORY, "revision": MODEL_REVISION}, separators=(",", ":")),
        encoding="utf-8",
    )
    volume.commit()
    return str(DESTINATION)
