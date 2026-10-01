FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements-api.txt /tmp/requirements-api.txt
RUN pip install --no-cache-dir -r /tmp/requirements-api.txt \
    && useradd --create-home --uid 10001 appuser

# Only application code is copied.  Deployment secrets are supplied as an
# explicit Compose allow-list at runtime and never enter the image.
COPY --chown=appuser:appuser scr /app/scr

USER 10001
CMD ["uvicorn", "scr.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers"]
