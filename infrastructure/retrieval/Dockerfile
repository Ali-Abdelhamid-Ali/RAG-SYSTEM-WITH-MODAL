# Builder supplies a reviewed Python image digest and hash-locked wheelhouse.
ARG PYTHON_BASE
FROM ${PYTHON_BASE}
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 \
    DO_NOT_TRACK=1 TOKENIZERS_PARALLELISM=false PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY infrastructure/retrieval/requirements-lock.txt /build/requirements-lock.txt
COPY infrastructure/retrieval/wheelhouse/ /build/wheelhouse/
RUN python -m pip install --no-index --find-links=/build/wheelhouse --require-hashes -r /build/requirements-lock.txt \
    && rm -rf /build
COPY infrastructure/retrieval/*.py /app/infrastructure/retrieval/
USER 10001:10001
ENTRYPOINT ["python", "-m", "infrastructure.retrieval.server"]
