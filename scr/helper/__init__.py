"""Small, environment-backed settings used by the API process."""

import os

from dotenv import load_dotenv


load_dotenv()


def _integer(name: str, default: int, *, minimum: int = 1) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value)
    except ValueError as error:
        raise RuntimeError(f"{name} must be an integer") from error
    if parsed < minimum:
        raise RuntimeError(f"{name} must be at least {minimum}")
    return parsed


MAX_IMAGE_BYTES = _integer("MAX_IMAGE_BYTES", 10 * 1024 * 1024)
MAX_UPLOAD_BYTES = _integer("MAX_UPLOAD_BYTES", 50 * 1024 * 1024)
# Parser-side guard for trusted, worker-staged document files.  HTTP routes may
# keep a lower admission limit (for example the isolated library's 20 MiB
# policy), but a loader must never accept an unbounded local path.
MAX_DOCUMENT_SOURCE_BYTES = _integer("MAX_DOCUMENT_SOURCE_BYTES", MAX_UPLOAD_BYTES)
MAX_EXTRACTED_CHARACTERS = _integer("MAX_EXTRACTED_CHARACTERS", 2_000_000)
# The per-chunk span record a version keeps next to its text (a LONGTEXT
# column); it grows with the number of chunks, not with the text alone.
MAX_EXTRACTION_MANIFEST_CHARACTERS = _integer("MAX_EXTRACTION_MANIFEST_CHARACTERS", 4 * 1024 * 1024)
MAX_DOCUMENT_CHUNKS = _integer("MAX_DOCUMENT_CHUNKS", 5_000)
MAX_EMBEDDING_BATCH_SIZE = _integer("MAX_EMBEDDING_BATCH_SIZE", 64)
MAX_WEB_RESPONSE_BYTES = _integer("MAX_WEB_RESPONSE_BYTES", 5 * 1024 * 1024)
WEB_FETCH_TIMEOUT_SECONDS = _integer("WEB_FETCH_TIMEOUT_SECONDS", 10)
MAX_PDF_PAGES = _integer("MAX_PDF_PAGES", 500)
MAX_DIRECTORY_FILES = _integer("MAX_DIRECTORY_FILES", 1_000)
INGESTION_TIMEOUT_SECONDS = _integer("INGESTION_TIMEOUT_SECONDS", 300)
RAG_CHUNK_TOKENS = _integer("RAG_CHUNK_TOKENS", 700)
RAG_CHUNK_OVERLAP_TOKENS = _integer("RAG_CHUNK_OVERLAP_TOKENS", 200, minimum=0)
if RAG_CHUNK_OVERLAP_TOKENS >= RAG_CHUNK_TOKENS:
    raise RuntimeError("RAG_CHUNK_OVERLAP_TOKENS must be smaller than RAG_CHUNK_TOKENS")
# The answer cap (owner, 2026-11-02: 512 -> 2048, so a detailed question gets a
# complete answer; owner, 2026-11-16: 8000 for every answer, text or image).  ``scr.prompt_budget.MAX_ANSWER_TOKENS`` re-exports it.
MEDMO_DEFAULT_MAX_NEW_TOKENS = _integer("MEDMO_DEFAULT_MAX_NEW_TOKENS", 8_000)
QDRANT_TIMEOUT_SECONDS = _integer("QDRANT_TIMEOUT_SECONDS", 10)
