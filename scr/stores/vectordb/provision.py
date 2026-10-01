"""Provision and validate the three BGE-M3 Qdrant collections."""

from __future__ import annotations

import os
from typing import Any

from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PayloadSchemaType, VectorParams

from scr.helper import (
    QDRANT_EXAMS_COLLECTION,
    QDRANT_MATERIALS_COLLECTION,
    QDRANT_PRIVATE_COLLECTION,
    QDRANT_TIMEOUT_SECONDS,
)

load_dotenv()

VECTOR_SIZE = 1024

COLLECTION_SPECS: dict[str, dict[str, PayloadSchemaType]] = {
    QDRANT_PRIVATE_COLLECTION: {
        "owner_user_id": PayloadSchemaType.KEYWORD,
        "file_id": PayloadSchemaType.KEYWORD,
        "resource_type": PayloadSchemaType.KEYWORD,
    },
    QDRANT_MATERIALS_COLLECTION: {
        "course_offering_id": PayloadSchemaType.KEYWORD,
        "resource_type": PayloadSchemaType.KEYWORD,
        "published": PayloadSchemaType.BOOL,
    },
    QDRANT_EXAMS_COLLECTION: {
        "course_offering_id": PayloadSchemaType.KEYWORD,
        "resource_type": PayloadSchemaType.KEYWORD,
        "published": PayloadSchemaType.BOOL,
    },
}


def create_qdrant_client() -> QdrantClient:
    """Use the documented Qdrant constructor; ``from_env`` is not supported."""
    url = os.getenv("QDRANT_URL")
    if not url:
        raise RuntimeError("QDRANT_URL is required")
    return QdrantClient(
        url=url,
        api_key=os.getenv("QDRANT_API_KEY") or None,
        timeout=QDRANT_TIMEOUT_SECONDS,
    )


def provision_collections(client: QdrantClient | None = None) -> None:
    client = client or create_qdrant_client()
    existing = {item.name for item in client.get_collections().collections}
    for collection, indexes in COLLECTION_SPECS.items():
        if collection not in existing:
            client.create_collection(
                collection_name=collection,
                vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
            )
        _validate_collection(client.get_collection(collection), collection)
        for field_name, field_schema in indexes.items():
            client.create_payload_index(
                collection_name=collection,
                field_name=field_name,
                field_schema=field_schema,
                wait=True,
            )


def check_provisioned_collections(client: QdrantClient | None = None) -> None:
    """Readiness-only check: no collection creation and no model inference."""
    client = client or create_qdrant_client()
    existing = {item.name for item in client.get_collections().collections}
    missing = [name for name in COLLECTION_SPECS if name not in existing]
    if missing:
        raise RuntimeError(f"Missing Qdrant collections: {', '.join(missing)}")
    for collection, indexes in COLLECTION_SPECS.items():
        info = client.get_collection(collection)
        _validate_collection(info, collection)
        _validate_payload_indexes(info, collection, indexes)


def _validate_collection(info: Any, collection_name: str) -> None:
    try:
        vectors = info.config.params.vectors
    except AttributeError as error:
        raise RuntimeError(f"Could not read Qdrant configuration for {collection_name}") from error
    # This project uses one unnamed BGE-M3 vector. Named/multi-vector layouts
    # are intentionally rejected because retrieval passes a single query vector.
    if isinstance(vectors, dict):
        raise RuntimeError(f"{collection_name} must use one unnamed BGE-M3 vector")
    size = getattr(vectors, "size", None)
    distance = getattr(vectors, "distance", None)
    if size != VECTOR_SIZE or distance != Distance.COSINE:
        raise RuntimeError(
            f"{collection_name} must use {VECTOR_SIZE} dimensions and Cosine distance"
        )


def _validate_payload_indexes(
    info: Any, collection_name: str, indexes: dict[str, PayloadSchemaType]
) -> None:
    payload_schema = getattr(info, "payload_schema", None)
    if payload_schema is None:
        # Old client/server combinations can expose no payload schema in the
        # response. Do not claim ready in that case because filters are a
        # security boundary for private and course content.
        raise RuntimeError(f"Could not verify payload indexes for {collection_name}")
    missing = [field for field in indexes if field not in payload_schema]
    if missing:
        raise RuntimeError(
            f"Missing payload indexes in {collection_name}: {', '.join(missing)}"
        )


if __name__ == "__main__":
    provision_collections()
    print("Qdrant academic RAG collections are ready.")
