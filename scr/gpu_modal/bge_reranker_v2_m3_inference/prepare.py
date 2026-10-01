"""Prepare the reranker once: modal run -m scr.gpu_modal.bge_reranker_v2_m3_inference.prepare."""

from pathlib import Path
import modal

from ..shared.model_files import validate_model_artifacts

app = modal.App("bge-reranker-v2-m3-preparation")
image = modal.Image.debian_slim(python_version="3.11").pip_install("huggingface-hub>=0.27")
volume = modal.Volume.from_name("rag-models", create_if_missing=True)
DESTINATION = Path("/models/source/bge-reranker-v2-m3")


@app.function(image=image, volumes={"/models": volume})
def prepare(force: bool = False) -> str:
    from huggingface_hub import snapshot_download
    snapshot_download(repo_id="BAAI/bge-reranker-v2-m3", local_dir=str(DESTINATION), force_download=force)
    validate_model_artifacts(DESTINATION)
    volume.commit()
    return str(DESTINATION)
