FROM lmsysorg/sglang:v0.5.19-cu129
# The reranker is a cross-encoder. SGLang's embedding server does not expose
# a compatible rerank endpoint, so this service uses FlagEmbedding directly.
RUN pip install --no-cache-dir "FlagEmbedding==1.4.2" "fastapi>=0.115,<1.0" "uvicorn[standard]>=0.30,<1.0"
ENTRYPOINT []
