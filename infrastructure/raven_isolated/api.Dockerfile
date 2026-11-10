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
# M13 T14: the LMS sync operator tool, run with
# `docker compose exec <library worker> python -m tools.lms_sync`.  Only this
# package of tools/ ships (it imports scr/ and itself, nothing else).  /app is
# root-owned, so its reports go to RAVEN_LMS_SYNC_REPORT_DIR: a 0700 directory
# owned by appuser that a fresh named volume mounted on it inherits.
COPY --chown=appuser:appuser tools/lms_sync /app/tools/lms_sync
COPY --chown=appuser:appuser tools/production/semantic_preflight.py /app/tools/production/semantic_preflight.py
# M13 F4: the stuck-answer operator tool, run in the dispatcher's container:
# `docker compose -f infrastructure/raven_isolated/api.compose.yml exec
# rag-chat-native-dispatcher python -m tools.chat_jobs list-uncertain`
# (production: `dc exec dispatcher ...`, RUNBOOK §12).
# It imports scr/ and itself only, and writes nothing to disk.
COPY --chown=appuser:appuser tools/chat_jobs /app/tools/chat_jobs
# Release 2026-11-08: the content upload (`dc exec api python -m tools.lms_content ... --target library-local`)
# and the private re-stage (`dc exec library-worker python -m tools.library_restage_private`). Both import
# scr/, httpx and themselves only; the 2026-11-08 deploy had to mount them from the release.
COPY --chown=appuser:appuser tools/lms_content /app/tools/lms_content
COPY --chown=appuser:appuser tools/library_restage_private.py /app/tools/library_restage_private.py
# 2026-11-10: the log tracing tools (`dc exec -T api python -m tools.ops.request_timeline`, RUNBOOK §13)
# and the burst load tool (`python -m tools.load.burst`, RUNBOOK §14). Both import scr/, httpx and
# themselves only; the 2026-11-10 server burst had to mount them from the release.
COPY --chown=appuser:appuser tools/ops /app/tools/ops
COPY --chown=appuser:appuser tools/load /app/tools/load
RUN install -d -m 0700 -o appuser -g appuser /var/lib/raven-lms-sync

USER 10001
CMD ["uvicorn", "scr.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers"]
