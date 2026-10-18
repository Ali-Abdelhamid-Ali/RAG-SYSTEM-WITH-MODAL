FROM lmsysorg/sglang:v0.5.19-cu129
# Generation only. Retrieval dependencies belong to infrastructure/retrieval.
RUN pip install --no-cache-dir "fastapi>=0.115,<1.0" "uvicorn[standard]>=0.30,<1.0" "pillow>=12.3,<13"
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 DO_NOT_TRACK=1
COPY scr/gpu_modal /root/scr/gpu_modal
WORKDIR /root
ENTRYPOINT []
