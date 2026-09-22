import modal

app = modal.App("medmo-quantize")

volume = modal.Volume.from_name("medmo-model")

image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "torch",
        "torchvision",
        "transformers",
        "torchao>=0.15",
        "accelerate",
        "pillow",
    )
)

MODEL_PATH = "/models/models/MedMO-8B-Next"
OUTPUT_PATH = "/models/MedMO-8B-FP8"


@app.function(
    image=image,
    volumes={"/models": volume},
)
def check():
    import os
    print("under /models:", os.listdir("/models"))
    print("under model dir:", os.listdir(MODEL_PATH))


@app.function(
    image=image,
    gpu="L4",
    volumes={"/models": volume},
    timeout=3600,
)
def quantize():
    import torch
    from transformers import Qwen3VLForConditionalGeneration, AutoProcessor, TorchAoConfig
    from torchao.quantization import Float8DynamicActivationFloat8WeightConfig, PerRow

    quant_config = TorchAoConfig(
        quant_type=Float8DynamicActivationFloat8WeightConfig(granularity=PerRow()),
        modules_to_not_convert=["lm_head", "visual"],
    )

    model = Qwen3VLForConditionalGeneration.from_pretrained(
        MODEL_PATH,
        dtype=torch.bfloat16,
        device_map="auto",
        low_cpu_mem_usage=True,
        quantization_config=quant_config,
        local_files_only=True,
    )

    processor = AutoProcessor.from_pretrained(MODEL_PATH, local_files_only=True)

    model.save_pretrained(OUTPUT_PATH, safe_serialization=True)
    processor.save_pretrained(OUTPUT_PATH)

    volume.commit()


@app.local_entrypoint()
def main():
    check.remote()
    quantize.remote()