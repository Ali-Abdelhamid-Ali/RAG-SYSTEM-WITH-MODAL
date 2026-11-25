# Build from the repository root; this is the existing co-resident runtime,
# packaged for Kubernetes instead of Modal. Resolve/sign the resulting digest.
FROM lmsysorg/sglang:v0.5.19-cu129
RUN pip install --no-cache-dir "FlagEmbedding==1.4.2" "fastapi>=0.115,<1.0" "uvicorn[standard]>=0.30,<1.0" "pillow>=12.3.0,<13"
WORKDIR /app
COPY scr/gpu_modal/query_path_inference /app/scr/gpu_modal/query_path_inference
COPY scr/gpu_modal/shared /app/scr/gpu_modal/shared
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT []
USER 10001:10001
CMD ["python", "-m", "scr.gpu_modal.query_path_inference.http_server"]
