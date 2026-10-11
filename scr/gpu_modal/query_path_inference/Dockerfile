FROM lmsysorg/sglang:v0.5.19-cu129

# One process co-loads SGLang, BGE-M3, and the reranker.  Models are supplied
# only through read-only Modal volumes; this image never downloads checkpoints.
RUN pip install --no-cache-dir "FlagEmbedding==1.4.2" "fastapi>=0.115,<1.0" "uvicorn[standard]>=0.30,<1.0" "pillow>=10,<12"
ENTRYPOINT []
