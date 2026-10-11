FROM lmsysorg/sglang:v0.5.19-cu129
# Pin the BGE-M3 adapter implementation independently of SGLang's dense-only API.
RUN pip install --no-cache-dir "FlagEmbedding==1.4.2" "fastapi>=0.115,<1.0" "uvicorn[standard]>=0.30,<1.0"
ENTRYPOINT []
