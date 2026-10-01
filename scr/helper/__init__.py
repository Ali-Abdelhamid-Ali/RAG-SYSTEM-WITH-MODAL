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
MAX_UPLOAD_BYTES = _integer("MAX_UPLOAD_BYTES", 20 * 1024 * 1024)
MAX_EXTRACTED_CHARACTERS = _integer("MAX_EXTRACTED_CHARACTERS", 2_000_000)
MAX_DOCUMENT_CHUNKS = _integer("MAX_DOCUMENT_CHUNKS", 5_000)
MAX_EMBEDDING_BATCH_SIZE = _integer("MAX_EMBEDDING_BATCH_SIZE", 64)
MAX_WEB_RESPONSE_BYTES = _integer("MAX_WEB_RESPONSE_BYTES", 5 * 1024 * 1024)
WEB_FETCH_TIMEOUT_SECONDS = _integer("WEB_FETCH_TIMEOUT_SECONDS", 10)
MAX_PDF_PAGES = _integer("MAX_PDF_PAGES", 1_000)
MAX_DIRECTORY_FILES = _integer("MAX_DIRECTORY_FILES", 1_000)
INGESTION_TIMEOUT_SECONDS = _integer("INGESTION_TIMEOUT_SECONDS", 300)
RAG_MAX_CHUNK_CHARACTERS = _integer("RAG_MAX_CHUNK_CHARACTERS", 3_000)
RAG_HISTORY_TOKEN_BUDGET = _integer("RAG_HISTORY_TOKEN_BUDGET", 2_000)
RAG_CONTEXT_TOKEN_BUDGET = _integer("RAG_CONTEXT_TOKEN_BUDGET", 16_000)
RAG_CHUNK_TOKENS = _integer("RAG_CHUNK_TOKENS", 700)
RAG_CHUNK_OVERLAP_TOKENS = _integer("RAG_CHUNK_OVERLAP_TOKENS", 200, minimum=0)
if RAG_CHUNK_OVERLAP_TOKENS >= RAG_CHUNK_TOKENS:
    raise RuntimeError("RAG_CHUNK_OVERLAP_TOKENS must be smaller than RAG_CHUNK_TOKENS")
RAG_RETRIEVAL_TOP_K = _integer("RAG_RETRIEVAL_TOP_K", 25)
RAG_PRIVATE_FINAL_TOP_K = _integer("RAG_PRIVATE_FINAL_TOP_K", 3)
RAG_MATERIAL_FINAL_TOP_K = _integer("RAG_MATERIAL_FINAL_TOP_K", 4)
RAG_EXAM_FINAL_TOP_K = _integer("RAG_EXAM_FINAL_TOP_K", 3)
DIRECT_SELECTED_TEXT_TOKEN_BUDGET = _integer(
    "DIRECT_SELECTED_TEXT_TOKEN_BUDGET", 8_000
)
MEDMO_DEFAULT_MAX_NEW_TOKENS = _integer("MEDMO_DEFAULT_MAX_NEW_TOKENS", 4_096)
QDRANT_TIMEOUT_SECONDS = _integer("QDRANT_TIMEOUT_SECONDS", 10)

QDRANT_PRIVATE_COLLECTION = os.getenv("QDRANT_PRIVATE_COLLECTION", "rag_private_uploads")
QDRANT_MATERIALS_COLLECTION = os.getenv(
    "QDRANT_MATERIALS_COLLECTION", "rag_course_materials"
)
QDRANT_EXAMS_COLLECTION = os.getenv("QDRANT_EXAMS_COLLECTION", "rag_exam_questions")
