import modal
from pathlib import Path
import tempfile

from ....gpu_modal.GPU import gpu_function
from ....gpu_modal.shared.model_files import validate_model_artifacts
from scr.helper import MEDMO_DEFAULT_MAX_NEW_TOKENS
from ..LLMInterface import LLMInterface
from ..LLMEnums import InputType
from ..prompts import MEDMO_SYSTEM_PROMPT

app = modal.App("medmo-8B-fp8-RAG")

image = (
    modal.Image.from_registry(
        "nvidia/cuda:13.0.1-devel-ubuntu22.04",
        add_python="3.11",
    )
    .apt_install("build-essential")
    .pip_install(
        "packaging",
        "setuptools",
        "wheel",
        "ninja",
        "torch==2.11.0",
    )
    .env({
        "CUDA_HOME": "/usr/local/cuda",
        "CC": "gcc",
        "CXX": "g++",
        "TORCH_CUDA_ARCH_LIST": "8.9",
        "FLASH_ATTN_CUDA_ARCHS": "",
        "MAX_JOBS": "8",
        "NVCC_THREADS": "4",
        "FLASH_ATTENTION_FORCE_BUILD": "TRUE",
    })

    .pip_install(
        "accelerate",
        "compressed-tensors",
        "pillow",
        "qwen-vl-utils",
        "numpy",
        "safetensors",
        "transformers==5.5.0",
        "torchao>=0.15",
        "torchvision",
    )
)

# Only the preparation job creates/populates the Volume; an empty volume must
# never masquerade as a prepared deployment.
volume = modal.Volume.from_name("medmo-model")
MODEL_PATH = "/weights/MedMO-8B-FP8"

@app.function(image=image, volumes={"/weights": volume})
def check():
    import os
    for root, dirs, files in os.walk("/weights"):
        print(root, "->", dirs, files[:3])


def _detect_input_type(
    text: str | None,
    image_path: str | None,
) -> InputType:
    if image_path:
        return InputType.IMAGE
    if text:
        return InputType.TEXT
    raise ValueError("No input provided: need text and/or image_path")


@gpu_function(
    app,
    preset="dev",
    cls=True,
    image=image,
    volumes={"/weights": volume},
)
class MedMo8BFP8(LLMInterface):

    @modal.enter()
    def load(self):
        from transformers import (
            Qwen3VLForConditionalGeneration,
            AutoProcessor,
        )

        validate_model_artifacts(Path(MODEL_PATH))
        self.model = Qwen3VLForConditionalGeneration.from_pretrained(
            MODEL_PATH,
            dtype="auto",
            device_map="auto",
        )
        self.model.eval()

        self.processor = AutoProcessor.from_pretrained(MODEL_PATH)

    def _build_messages(
        self,
        input_type: InputType,
        text: str | None,
        image_path: str | None,
    ):
        if input_type is InputType.IMAGE:
            content = [
                {"type": "image", "image": image_path},
                {"type": "text", "text": text or ""},
            ]
        else:
            content = [{"type": "text", "text": text}]

        return [
            {"role": "system", "content": MEDMO_SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]

    @modal.method()
    def predict(
        self,
        text: str | None = None,
        image_bytes: bytes | None = None,
        image_filename: str | None = None,
        max_new_tokens: int = MEDMO_DEFAULT_MAX_NEW_TOKENS,
        log_response: bool = False,
    ) -> str:
        """Generate from prepared text and/or image bytes.

        This is deliberately an inference-only method. The caller is responsible
        for memory, prompt construction, embeddings, and Qdrant retrieval.
        """
        from qwen_vl_utils import process_vision_info
        import torch

        if max_new_tokens < 1:
            raise ValueError("max_new_tokens must be positive")

        image_path: str | None = None
        temporary_image: str | None = None
        if image_bytes:
            suffix = Path(image_filename or "upload.png").suffix or ".png"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
                handle.write(image_bytes)
                temporary_image = handle.name
                image_path = handle.name

        try:
            input_type = _detect_input_type(text, image_path)
            messages = self._build_messages(input_type, text, image_path)

            chat_text = self.processor.apply_chat_template(
                messages,
                tokenize=False,
                add_generation_prompt=True,
            )

            image_inputs, video_inputs = process_vision_info(messages)

            inputs = self.processor(
                text=[chat_text],
                images=image_inputs,
                videos=video_inputs,
                padding=True,
                return_tensors="pt",
            ).to(self.model.device)

            # This cache is local to one generation. Cross-request prefix reuse
            # and session affinity are provided only by the SGLang HTTP service.
            with torch.inference_mode():
                generated_ids = self.model.generate(
                    **inputs,
                    max_new_tokens=max_new_tokens,
                    use_cache=True,
                )

            trimmed = [
                out[len(inp):]
                for inp, out in zip(inputs.input_ids, generated_ids)
            ]

            response = self.processor.batch_decode(
                trimmed,
                skip_special_tokens=True,
                clean_up_tokenization_spaces=False,
            )[0]
            if log_response:
                print(f"SMOKE_TEST_RESPONSE: {response}")
            return response
        finally:
            if temporary_image:
                Path(temporary_image).unlink(missing_ok=True)


@app.local_entrypoint()
def main(
    text: str = "",
    image_path: str = "",
    max_new_tokens: int = MEDMO_DEFAULT_MAX_NEW_TOKENS,
):
    image_bytes = Path(image_path).read_bytes() if image_path else None
    result = MedMo8BFP8().predict.remote(
        text=text or None,
        image_bytes=image_bytes,
        image_filename=Path(image_path).name if image_path else None,
        max_new_tokens=max_new_tokens,
        log_response=True,
    )
    print(result)
