# Builder supplies a reviewed Python image digest and hash-locked wheelhouse.
ARG PYTHON_BASE
FROM ${PYTHON_BASE}
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 \
    DO_NOT_TRACK=1 TOKENIZERS_PARALLELISM=false PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
# Copy the directory so a missing wheelhouse yields our explicit verification error.
COPY infrastructure/retrieval/ /build/
COPY tools/release/build_wheelhouse.py /build/build_wheelhouse.py
RUN python /build/build_wheelhouse.py --lock /build/requirements-lock.txt --wheelhouse /build/wheelhouse --verify-only
RUN python -m pip install --no-index --find-links=/build/wheelhouse --require-hashes -r /build/requirements-lock.txt -c /build/requirements-input.txt \
    && python -c "import importlib.metadata as m; import torch; assert m.version('torch') == '2.14.1+cpu' and torch.version.cuda is None; assert m.version('transformers') == '4.57.6'; assert m.version('safetensors') == '0.8.0'" \
    && rm -rf /build
COPY infrastructure/retrieval/*.py /app/infrastructure/retrieval/
COPY infrastructure/retrieval/MODEL_PINS.json /app/infrastructure/retrieval/MODEL_PINS.json
# Deployment bind-mounts /models read-only; weights are never baked into this image.
USER 10001:10001
ENTRYPOINT ["python", "-m", "infrastructure.retrieval.server"]
