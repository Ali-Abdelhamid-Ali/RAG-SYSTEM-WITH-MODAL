FROM python:3.12-slim
WORKDIR /app
COPY scr/gpu_modal/gateway/requirements.txt /tmp/requirements.txt
COPY scr/shared /tmp/raven-service-auth
RUN pip install --no-cache-dir -r /tmp/requirements.txt /tmp/raven-service-auth \
    && useradd --create-home --uid 10001 appuser
COPY --chown=appuser:appuser scr/gpu_modal/gateway /app/scr/gpu_modal/gateway
# The Gateway uses the same narrow UTC logger as the API, without importing
# the application runtime or its database dependencies.
COPY --chown=appuser:appuser scr/observability.py /app/scr/observability.py
COPY --chown=appuser:appuser scr/operational_metrics.py /app/scr/operational_metrics.py
COPY --chown=appuser:appuser scr/stores/library/evaluation_budget.py /app/scr/stores/library/evaluation_budget.py
COPY --chown=appuser:appuser scr/gpu_modal/manifest.py /app/scr/gpu_modal/manifest.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/medmo_content_manifest.json /app/scr/gpu_modal/query_path_inference/medmo_content_manifest.json
COPY --chown=appuser:appuser infrastructure/modal/manifest.toml /app/infrastructure/modal/manifest.toml
USER 10001
CMD ["uvicorn", "scr.gpu_modal.gateway.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
