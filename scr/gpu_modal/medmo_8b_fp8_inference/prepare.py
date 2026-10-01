"""Prepare MedMO once: modal run -m scr.gpu_modal.medmo_8b_fp8_inference.prepare."""

from pathlib import Path
import shutil

import modal

from ..shared.model_files import validate_model_artifacts

app = modal.App("medmo-8b-fp8-preparation")
image = modal.Image.debian_slim(python_version="3.11").pip_install(
    "huggingface-hub>=0.27", "torch", "torchvision", "transformers", "torchao>=0.15", "accelerate", "pillow",
)
volume = modal.Volume.from_name("medmo-model", create_if_missing=True)
SOURCE_REPOSITORY = "MBZUAI/MedMO-8B-Next"
SOURCE_PATH = Path("/weights/models/MedMO-8B-Next")
DESTINATION = Path("/weights/MedMO-8B-FP8")


@app.function(image=image, gpu="L4", timeout=60 * 60 * 2, volumes={"/weights": volume})
def prepare(force: bool = False) -> str:
    from huggingface_hub import snapshot_download
    if force or not DESTINATION.exists():
        snapshot_download(repo_id=SOURCE_REPOSITORY, local_dir=str(SOURCE_PATH), force_download=force)
        if DESTINATION.exists():
            shutil.rmtree(DESTINATION)
        import torch
        from torchao.quantization import Float8DynamicActivationFloat8WeightConfig, PerRow
        from transformers import AutoProcessor, Qwen3VLForConditionalGeneration, TorchAoConfig
        quantization_config = TorchAoConfig(
            quant_type=Float8DynamicActivationFloat8WeightConfig(granularity=PerRow()),
            modules_to_not_convert=["lm_head", "visual"],
        )
        model = Qwen3VLForConditionalGeneration.from_pretrained(
            SOURCE_PATH, dtype=torch.bfloat16, device_map="auto", low_cpu_mem_usage=True,
            quantization_config=quantization_config, local_files_only=True,
        )
        model.save_pretrained(DESTINATION, safe_serialization=True)
        AutoProcessor.from_pretrained(SOURCE_PATH, local_files_only=True).save_pretrained(DESTINATION)
    validate_model_artifacts(DESTINATION)
    volume.commit()
    return str(DESTINATION)
