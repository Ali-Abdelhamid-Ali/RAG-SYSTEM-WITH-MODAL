FROM lmsysorg/sglang:v0.5.19-cu129@sha256:1173f6a57ac63209b1bfb054e6a7366896fd3df5539c809bbd6d332694e91d15
# Generation only. Retrieval dependencies belong to infrastructure/retrieval.
COPY scr/gpu_modal/query_path_inference/requirements-generation.txt /tmp/requirements-generation.txt
RUN pip install --no-cache-dir -r /tmp/requirements-generation.txt \
    && useradd --create-home --uid 10001 appuser
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 DO_NOT_TRACK=1 PYTHONDONTWRITEBYTECODE=1 HOME=/home/appuser
WORKDIR /app
# Reviewed serving modules only; no preparation, gateway, credentials or weights.
# Copy the current policy loader verbatim so image and deployer accept the same fields.
COPY --chown=appuser:appuser scr/gpu_modal/__init__.py scr/gpu_modal/manifest.py /app/scr/gpu_modal/
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference /app/scr/gpu_modal/query_path_inference
COPY --chown=appuser:appuser scr/gpu_modal/shared/__init__.py scr/gpu_modal/shared/model_files.py scr/gpu_modal/shared/server_process.py /app/scr/gpu_modal/shared/
# Policy is mounted here by Modal, never baked into the approved image.
RUN mkdir -p /app/infrastructure/modal && chown -R appuser:appuser /app/infrastructure
USER 10001
ENTRYPOINT []
