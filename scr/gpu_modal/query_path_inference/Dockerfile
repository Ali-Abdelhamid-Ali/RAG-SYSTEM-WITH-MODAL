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
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/__init__.py /app/scr/gpu_modal/query_path_inference/__init__.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/bootstrap_http.py /app/scr/gpu_modal/query_path_inference/bootstrap_http.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/config.py /app/scr/gpu_modal/query_path_inference/config.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/deployment.py /app/scr/gpu_modal/query_path_inference/deployment.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/execution_evidence.py /app/scr/gpu_modal/query_path_inference/execution_evidence.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/generation_http.py /app/scr/gpu_modal/query_path_inference/generation_http.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/snapshot_runtime.py /app/scr/gpu_modal/query_path_inference/snapshot_runtime.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/http_server.py /app/scr/gpu_modal/query_path_inference/http_server.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/image_build.py /app/scr/gpu_modal/query_path_inference/image_build.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/medmo_content_manifest.json /app/scr/gpu_modal/query_path_inference/medmo_content_manifest.json
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/modal_server.py /app/scr/gpu_modal/query_path_inference/modal_server.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/model_contract.json /app/scr/gpu_modal/query_path_inference/model_contract.json
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/providers.py /app/scr/gpu_modal/query_path_inference/providers.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/runtime.py /app/scr/gpu_modal/query_path_inference/runtime.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/serving_metrics.py /app/scr/gpu_modal/query_path_inference/serving_metrics.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/startup_timeline.py /app/scr/gpu_modal/query_path_inference/startup_timeline.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/vision_contract.py /app/scr/gpu_modal/query_path_inference/vision_contract.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/vision_wire_diagnostic.py /app/scr/gpu_modal/query_path_inference/vision_wire_diagnostic.py
COPY --chown=appuser:appuser scr/gpu_modal/shared/__init__.py scr/gpu_modal/shared/model_files.py scr/gpu_modal/shared/server_process.py /app/scr/gpu_modal/shared/
# Policy is mounted here by Modal, never baked into the approved image.
RUN mkdir -p /app/infrastructure/modal && chown -R appuser:appuser /app/infrastructure
USER 10001
ENTRYPOINT []
