# Modal model services and local API gateway

This directory contains the NVIDIA GPU services deployed to Modal and one
CPU-only FastAPI gateway run through Docker Desktop on a Mac.

| Directory | Model | Deployment |
| --- | --- | --- |
| `query_path_inference` | **live**: MedMO + BGE-M3 + BGE-reranker co-resident in one replica (`rag-query-path-inference`) | see its own `README.md` |
| `medmo_8b_fp8_inference` | `prepare` only: fills the `medmo-model` Volume the live app mounts | no serving app |
| `bge_m3_embedding_inference` | `BAAI/bge-m3` via SGLang | L4 by default |
| `bge_reranker_v2_m3_inference` | `BAAI/bge-reranker-v2-m3` via SGLang | L4 by default |
| `gateway` | OpenAI-compatible proxy | Docker on the Mac; no GPU |

The standalone `medmo-8b-fp8-inference` app and the legacy `gpu_function`
presets were removed on 2026-10-06; `docs/modal-retired-gpu-profiles.md`
records their profiles. The separate BGE apps are needed only for deployments
that do not use `rag-query-path-inference`.

Modal supplies the NVIDIA driver and GPU. Do not install CUDA or NVIDIA drivers
on the Mac. The Docker Compose file launches only the gateway and does not
declare an NVIDIA runtime.

## Prepare and deploy a model

Install and authenticate the Modal CLI once, then prepare only the model needed:

```bash
modal run -m scr.gpu_modal.medmo_8b_fp8_inference.prepare
modal run -m scr.gpu_modal.bge_m3_embedding_inference.prepare
modal run -m scr.gpu_modal.bge_reranker_v2_m3_inference.prepare
```

Deploying contacts Modal and can incur cost; check `CLAUDE.md` §2 and run
`tools/check_modal_runtime_cost.py` first. Each command produces a separate
HTTPS URL in Modal. The live generation app is the first one:

```bash
modal deploy -m scr.gpu_modal.query_path_inference.deployment
modal deploy -m scr.gpu_modal.bge_m3_embedding_inference.modal_app
modal deploy -m scr.gpu_modal.bge_reranker_v2_m3_inference.modal_app
```

Copy the Modal URLs and secrets into the repository `.env`:

```dotenv
MEDMO_SERVER_URL=https://<rag-query-path-inference-url>
BGE_SERVER_URL=https://<embedding-modal-url>
RERANKER_SERVER_URL=https://<reranker-modal-url>
MODAL_PROXY_TOKEN=<modal-proxy-token>
GATEWAY_API_KEY=<long-random-client-key>
```

The Modal proxy token remains inside the gateway; clients use only
`GATEWAY_API_KEY`.

For the existing RAG/FastAPI application, add these two separate variables.
This makes its MedMO, embedding, and reranker clients use the gateway, so the
application no longer needs `MODAL_PROXY_TOKEN` or the three Modal URLs:

```dotenv
MODEL_GATEWAY_URL=http://localhost:8000
MODEL_GATEWAY_API_KEY=<same-value-as-GATEWAY_API_KEY>
```

## Run the gateway on macOS

Install Docker Desktop, start it, then from this directory run:

```bash
docker compose --env-file ../../.env up --build gateway
```

The API is available at `http://localhost:8000`. A first request after a model
has scaled to zero is retried by the gateway for up to 90 seconds. If Modal is
still unavailable, the client receives `503`; it should retry that status. Stop
the local gateway with `docker compose down`.

## API examples

The model routes require `Authorization: Bearer $GATEWAY_API_KEY`. `/healthz`
and `/readyz` are local liveness/readiness routes for Docker orchestration.

```bash
curl http://localhost:8000/v1/models \
  -H "Authorization: Bearer $GATEWAY_API_KEY"

curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"medmo-8b-fp8","messages":[{"role":"user","content":"Explain anemia simply."}]}'

curl http://localhost:8000/v1/embeddings \
  -H "Authorization: Bearer $GATEWAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"bge-m3","input":"medical retrieval text"}'

curl http://localhost:8000/v1/rerank \
  -H "Authorization: Bearer $GATEWAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"bge-reranker-v2-m3","query":"iron deficiency","documents":["Iron supports hemoglobin.","Kidney stones can hurt."]}'
```

Use the chat and embeddings APIs from the OpenAI Python client:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="YOUR_GATEWAY_API_KEY")
reply = client.chat.completions.create(
    model="medmo-8b-fp8",
    messages=[{"role": "user", "content": "Hello"}],
)
```

`/v1/rerank` is a documented gateway extension because OpenAI does not define a
reranking endpoint. It accepts `query`, `documents`, and optional `top_n`.
