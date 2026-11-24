# CI test image (plan 2026-11-24, owner: clean CI/CD on our own runner).
# The whole suite runs inside it on the production host, so the host needs no
# Python packages. Same base and OCR tools as the API image; the test extras
# (pytest, modal stub tests, ...) come from requirements-test.txt.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements-api.txt requirements-chat.txt requirements-test.txt /tmp/reqs/
COPY scr/shared /tmp/reqs/scr/shared
RUN apt-get update \
    && apt-get install --no-install-recommends -y git make poppler-utils tesseract-ocr tesseract-ocr-eng tesseract-ocr-ara \
    && rm -rf /var/lib/apt/lists/* \
    && cd /tmp/reqs \
    && pip install -r requirements-api.txt -r requirements-chat.txt -r requirements-test.txt \
    && useradd --create-home --uid 10002 ci

# gitleaks for `make secret-scan`, pinned by version and by the SHA-256 its
# release publishes (gitleaks_8.30.1_checksums.txt, verified 2026-10-11).
ARG GITLEAKS_VERSION=8.30.1
ARG GITLEAKS_SHA256=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
ADD https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz /tmp/gitleaks.tgz
RUN echo "${GITLEAKS_SHA256}  /tmp/gitleaks.tgz" | sha256sum --check --strict \
    && tar -xzf /tmp/gitleaks.tgz -C /usr/local/bin gitleaks && rm /tmp/gitleaks.tgz

USER ci
WORKDIR /work
