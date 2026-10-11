"""Prepare the reranker once: modal run -m scr.gpu_modal.bge_reranker_v2_m3_inference.prepare."""

from pathlib import Path
import modal

from ..shared.model_files import validate_model_artifacts
from .model_provenance import MODEL_REVISION, PROVENANCE_FILE, REPOSITORY

app = modal.App("bge-reranker-v2-m3-preparation")
image = modal.Image.debian_slim(python_version="3.11").pip_install("huggingface-hub>=0.27")
volume = modal.Volume.from_name("rag-models", create_if_missing=True)
DESTINATION = Path("/models/source/bge-reranker-v2-m3")


@app.function(image=image, volumes={"/models": volume})
def prepare(force: bool = False) -> str:
    from huggingface_hub import snapshot_download
    snapshot_download(
        repo_id=REPOSITORY, revision=MODEL_REVISION, local_dir=str(DESTINATION), force_download=force
    )
    validate_model_artifacts(DESTINATION)
    (DESTINATION / PROVENANCE_FILE).write_text(
        '{"repository":"BAAI/bge-reranker-v2-m3","revision":"953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"}',
        encoding="utf-8",
    )
    volume.commit()
    return str(DESTINATION)
