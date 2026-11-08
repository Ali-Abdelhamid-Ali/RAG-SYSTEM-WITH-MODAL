FROM lmsysorg/sglang:v0.5.19-cu129

# One process co-loads SGLang, BGE-M3, and the reranker.  Models are supplied
# only through read-only Modal volumes; this image never downloads checkpoints.
RUN pip install --no-cache-dir "FlagEmbedding==1.4.2" "fastapi>=0.115,<1.0" "uvicorn[standard]>=0.30,<1.0" "pillow>=10,<12"
# Build gate for the server-injected decoding guard (2026-11-08): the pinned
# SGLang must ship the no-repeat processor and serialize it (dill).
RUN python -c "from sglang.srt.sampling.custom_logit_processor import DeepseekOCRNoRepeatNGramLogitProcessor as P; assert P.to_str()"
ENTRYPOINT []
