ARG PYTHON_BASE
FROM ${PYTHON_BASE}
WORKDIR /app
COPY scr/gpu_modal/gateway/requirements.txt /tmp/requirements.txt
COPY scr/shared /tmp/raven-service-auth
RUN pip install --no-cache-dir -r /tmp/requirements.txt /tmp/raven-service-auth \
    && useradd --create-home --uid 10001 appuser
COPY --chown=appuser:appuser scr/gpu_modal/gateway /app/scr/gpu_modal/gateway
COPY --chown=appuser:appuser scr/gpu_modal/schedule /app/scr/gpu_modal/schedule
COPY --chown=appuser:appuser scr/gpu_modal/__init__.py /app/scr/gpu_modal/__init__.py
COPY --chown=appuser:appuser contracts /app/contracts
COPY --chown=appuser:appuser scr/DB /app/scr/DB
COPY --chown=appuser:appuser scr/exchange /app/scr/exchange
COPY --chown=appuser:appuser scr/permits /app/scr/permits
COPY --chown=appuser:appuser scr/runner/gateway_app.py /app/scr/runner/gateway_app.py
COPY --chown=appuser:appuser scr/runner/__init__.py /app/scr/runner/__init__.py
COPY --chown=appuser:appuser scr/shared /app/scr/shared
# The Gateway uses the same narrow UTC logger as the API, without importing
# the application runtime or its database dependencies.
COPY --chown=appuser:appuser scr/observability.py /app/scr/observability.py
COPY --chown=appuser:appuser scr/operational_metrics.py /app/scr/operational_metrics.py
# Importing the optional budget adapter executes the library package facade.
COPY --chown=appuser:appuser scr/stores/library /app/scr/stores/library
COPY --chown=appuser:appuser scr/library_errors.py /app/scr/library_errors.py
COPY --chown=appuser:appuser scr/gpu_modal/manifest.py /app/scr/gpu_modal/manifest.py
COPY --chown=appuser:appuser scr/gpu_modal/query_path_inference/medmo_content_manifest.json /app/scr/gpu_modal/query_path_inference/medmo_content_manifest.json
COPY --chown=appuser:appuser infrastructure/modal/manifest.toml /app/infrastructure/modal/manifest.toml
# Keep the startup guard bound to this image, just like the application image.
COPY --chown=appuser:appuser infrastructure/production/runtime_guard.py infrastructure/production/dr.py /opt/rag/
# Private release staging can create owner-only source directories. Recovery
# uses UID 0 with ALL capabilities dropped, so code must be traversable.
# These paths contain only the reviewed COPY allowlist, never runtime secrets.
RUN chmod -R a+rX /app /opt/rag
USER 10001
CMD ["uvicorn", "scr.runner.gateway_app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
