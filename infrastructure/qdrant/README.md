# Project Qdrant service

This Compose project runs only the Qdrant vector database for this repository.
It does not start FastAPI, Modal, or any other application service.

Its two ports are bound to `127.0.0.1`, so Qdrant is reachable only from the
same machine:

- HTTP/API: `http://localhost:6333`
- gRPC: `localhost:6334`

The named Docker volume `rag-system-mvp-uni-qdrant-data` persists vectors and
payloads across container restarts and is dedicated to this project.

## Start

From the repository root:

```bash
docker compose -f infrastructure/qdrant/compose.yaml up -d
```

## Stop or inspect

```bash
docker compose -f infrastructure/qdrant/compose.yaml ps
docker compose -f infrastructure/qdrant/compose.yaml logs -f
docker compose -f infrastructure/qdrant/compose.yaml down
```

`down` removes the container but keeps the project vector data. To permanently
remove every vector and payload stored by this local Qdrant instance, run:

```bash
docker compose -f infrastructure/qdrant/compose.yaml down -v
```

## Application environment

Set these values in the repository-root `.env`:

```env
QDRANT_URL=http://localhost:6333
QDRANT_API_KEY=
QDRANT_PRIVATE_COLLECTION=rag_private_uploads
QDRANT_MATERIALS_COLLECTION=rag_course_materials
QDRANT_EXAMS_COLLECTION=rag_exam_questions
```

Create the three project collections and their payload indexes once, after the
container is healthy:

```bash
python -m scr.stores.vectordb.provision
```

The provisioning command is idempotent. Every collection uses 1024-dimensional
cosine vectors because `BAAI/bge-m3` returns 1024-dimensional dense embeddings.
