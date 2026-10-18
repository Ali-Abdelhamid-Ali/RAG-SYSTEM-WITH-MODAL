# Builder supplies a reviewed Python image digest and hash-locked wheelhouse.
ARG PYTHON_BASE
FROM ${PYTHON_BASE}
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 \
    DO_NOT_TRACK=1 TOKENIZERS_PARALLELISM=false PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY infrastructure/retrieval/requirements-lock.txt /build/requirements-lock.txt
COPY infrastructure/retrieval/requirements.in /build/requirements.in
COPY infrastructure/retrieval/wheelhouse/ /build/wheelhouse/
RUN python -m pip install --no-index --find-links=/build/wheelhouse --require-hashes -r /build/requirements-lock.txt -c /build/requirements.in \
    && python -c "import importlib.metadata as m; import torch; assert m.version('torch') == '2.14.1+cpu' and torch.version.cuda is None; assert m.version('transformers') == '4.57.6'; assert m.version('safetensors') == '0.8.0'" \
    && rm -rf /build
COPY infrastructure/retrieval/*.py /app/infrastructure/retrieval/
COPY infrastructure/retrieval/MODEL_PINS.json /app/infrastructure/retrieval/MODEL_PINS.json
# Deployment bind-mounts /models read-only; weights are never baked into this image.
USER 10001:10001
ENTRYPOINT ["python", "-m", "infrastructure.retrieval.server"]
