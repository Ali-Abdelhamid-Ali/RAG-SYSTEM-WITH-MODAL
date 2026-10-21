# Isolated Raven/FastAPI image.  It deliberately includes Alembic only so the
# explicit one-shot `raven-isolated-migrate` profile can upgrade the synthetic
# Frappe site.  It is never used by the main deployment Compose file.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements-api.txt requirements-chat.txt /tmp/
COPY scr/shared /tmp/raven-service-auth
RUN apt-get update \
    && apt-get install --no-install-recommends -y poppler-utils tesseract-ocr tesseract-ocr-eng tesseract-ocr-ara \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r /tmp/requirements-api.txt -r /tmp/requirements-chat.txt /tmp/raven-service-auth \
    && useradd --create-home --uid 10001 appuser

COPY --chown=appuser:appuser scr /app/scr
COPY --chown=appuser:appuser alembic /app/alembic
COPY --chown=appuser:appuser alembic.ini /app/alembic.ini
# A0 contracts and bounded maintenance helpers; no callback/pull/stream tools.
COPY --chown=appuser:appuser contracts /app/contracts
COPY --chown=appuser:appuser tools/production/semantic_preflight.py /app/tools/production/semantic_preflight.py
COPY --chown=appuser:appuser infrastructure/production/runtime_guard.py infrastructure/production/dr.py /app/infrastructure/production/
# The local production build overlay must ship the same startup policy path.
COPY --chown=appuser:appuser infrastructure/production/runtime_guard.py infrastructure/production/dr.py /opt/rag/

# Private release staging can create owner-only source directories. Recovery
# uses UID 0 with ALL capabilities dropped, so code must be traversable.
# These paths contain only the reviewed COPY allowlist, never runtime secrets.
RUN chmod -R a+rX /app /opt/rag
USER 10001
CMD ["uvicorn", "scr.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers"]
