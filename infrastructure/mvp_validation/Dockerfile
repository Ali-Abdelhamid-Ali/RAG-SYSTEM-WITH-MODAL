FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHON_DOTENV_DISABLED=1
RUN apt-get update && apt-get install -y --no-install-recommends nodejs git make shellcheck poppler-utils tesseract-ocr tesseract-ocr-eng tesseract-ocr-ara && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements-test.txt /app/requirements-test.txt
COPY scr/shared /app/scr/shared
RUN pip install -r requirements-test.txt
