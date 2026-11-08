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

The application reaches this instance only through the isolated library
runtime, which reads `RAVEN_LIBRARY_QDRANT_URL` (and optionally
`RAVEN_LIBRARY_QDRANT_API_KEY`); see `scr/stores/library/qdrant.py`:

```env
RAVEN_LIBRARY_QDRANT_URL=http://localhost:6333
RAVEN_LIBRARY_QDRANT_API_KEY=
```

The library worker creates its two hybrid collections
(`university_materials_hybrid_v1`, `student_materials_hybrid_v1`) and their
payload indexes idempotently when it starts, and the one-shot `qdrant-init`
service (`python -m scr.stores.library.worker --provision-qdrant`) does the same
before the API starts (`LibraryHybridQdrantStore.provision()`).  The API never
creates a collection; its readiness probe only verifies them.  The dense-v1
collections (`university_materials`, `student_materials`) were removed on
2026-11-08 (release track D1); `tools/production/qdrant_rebuild.sh` drops them.

The legacy `python -m scr.stores.vectordb.provision` command, and the
`rag_private_uploads` / `rag_course_materials` / `rag_exam_questions`
collections it created, belonged to the legacy RAG path retired on 2026-10-06;
the module was deleted then, and the `QDRANT_PRIVATE_COLLECTION` /
`QDRANT_MATERIALS_COLLECTION` / `QDRANT_EXAMS_COLLECTION` settings that named
those collections are no longer read (`docs/env-contract.md` §7).  Whether those three
`rag_*` collections were ever created in a given instance cannot be known from
the repository.  If they exist they are orphaned and no live code reads them.
