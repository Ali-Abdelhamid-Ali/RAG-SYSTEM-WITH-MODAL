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

There is no separate provisioning command.  The library worker creates its
collections and payload indexes idempotently when it starts
(`run_library_worker_from_environment` in `scr/stores/library/worker.py` calls
`LibraryQdrantStore.provision()`, and `LibraryHybridQdrantStore.provision()`
when hybrid indexing is enabled).  The API never creates a collection; its
readiness probe only verifies them.

The legacy `python -m scr.stores.vectordb.provision` command, and the
`rag_private_uploads` / `rag_course_materials` / `rag_exam_questions`
collections it created, belonged to the legacy RAG path retired on 2026-10-06;
the module was deleted then, and the `QDRANT_PRIVATE_COLLECTION` /
`QDRANT_MATERIALS_COLLECTION` / `QDRANT_EXAMS_COLLECTION` settings that named
those collections are no longer read (`docs/env-contract.md` §7).  Whether those three
`rag_*` collections were ever created in a given instance cannot be known from
the repository.  If they exist they are orphaned and no live code reads them.

## A0 dedicated VM

This standalone compose is a developer fixture, not the production launch
path. Production uses `infrastructure/production/compose.yml`: Qdrant has no
published ports, runs on its own internal index segment, and receives separate
read-only/write API keys. Only mediated-writer is a write client; API and runner
are read-only. Qdrant carries pseudonymous tuples and never grants access by
itself; current SQL/native permits authorize text access. Snapshots are encrypted
by the RAG DR tooling and external tombstones must replay before startup.
