# Supply a reviewed, digest-pinned CUDA base with Python3.12, torch2.14.1
# (CUDA build) and Modal1.6.2. Release engineering records its SBOM/digest.
ARG GPU_RUNTIME_IMAGE
FROM ${GPU_RUNTIME_IMAGE}
RUN python -c "import sys,torch,modal; assert sys.version_info[:2] == (3,12); assert torch.__version__.split('+')[0] == '2.14.1'; assert torch.version.cuda; assert modal.__version__ == '1.6.2'"
# Reuse the reviewed hash lock for non-torch dependencies; do not install
# CPU torch over the university CUDA runtime. All resolved wheels are hashed.
COPY infrastructure/retrieval/requirements-lock.txt /tmp/requirements-retrieval.txt
RUN python -c "from pathlib import Path; p=Path('/tmp/requirements-retrieval.txt'); p.write_text(''.join(line for line in p.read_text().splitlines(keepends=True) if not line.startswith('torch==')))" \
    && pip install --no-cache-dir --require-hashes -r /tmp/requirements-retrieval.txt
COPY scr/gpu_modal/manifest.py /root/scr/gpu_modal/manifest.py
COPY scr/gpu_modal/retrieval_server /root/scr/gpu_modal/retrieval_server
COPY scr/gpu_modal/shared/server_process.py /root/scr/gpu_modal/shared/server_process.py
# Generation approval validates this public content inventory, never MedMo weights.
COPY scr/gpu_modal/query_path_inference/medmo_content_manifest.json /root/scr/gpu_modal/query_path_inference/medmo_content_manifest.json
COPY infrastructure/retrieval/MODEL_PINS.json /root/infrastructure/retrieval/MODEL_PINS.json
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 DO_NOT_TRACK=1 PYTHONDONTWRITEBYTECODE=1 TOKENIZERS_PARALLELISM=false
WORKDIR /root
ENTRYPOINT []
