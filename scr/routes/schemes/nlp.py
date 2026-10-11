"""Public library-search schemas; identity and history never come from the client."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class LibrarySearchRequest(BaseModel):
    """Explicitly selected, actor-authorized versions for retrieval-only search."""

    model_config = ConfigDict(extra="forbid")

    course_ref: str = Field(min_length=1, max_length=255)
    query: str = Field(min_length=1, max_length=2_000)
    chapter_refs: list[str] = Field(default_factory=list, max_length=50)
    private_resource_ids: list[UUID] = Field(default_factory=list, max_length=50)
    limit: int = Field(default=20, ge=1, le=50)


class LibrarySearchHitResponse(BaseModel):
    """One verified hit with raw vector and ranking evidence kept distinct."""

    resource_id: UUID
    version_id: UUID
    # Dense is nullable for a valid sparse-only hybrid hit.  It is never an
    # RRF ordering score.
    score: float | None
    sparse_score: float | None = None
    fused_rank_score: float | None = None
    score_basis: Literal["raw_dense_cosine", "rrf-v1"]
    collection_policy_version: Literal["qdrant-v1", "hybrid-v1"]
    collection_name: str
    chunk_index: int
    page: int | None = None
    text: str


class LibrarySearchResponse(BaseModel):
    items: list[LibrarySearchHitResponse] = Field(default_factory=list)
