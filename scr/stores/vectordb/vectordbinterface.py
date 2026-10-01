from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class VectorMatch:
    id: str
    score: float
    payload: dict[str, Any]


class VectorDatabaseInterface(ABC):
    """A vector database returns data, never model-ready prompts."""

    @abstractmethod
    def search(
        self,
        collection_name: str,
        query_vector: list[float],
        limit: int,
        filters: dict[str, str | bool | list[str]] | None = None,
    ) -> list[VectorMatch]:
        raise NotImplementedError

    @abstractmethod
    def upsert(
        self,
        *,
        collection_name: str,
        points: list[tuple[str, list[float], dict[str, Any]]],
    ) -> None:
        """Write chunks to an existing Qdrant collection."""
        raise NotImplementedError

    @abstractmethod
    def delete_by_filter(
        self,
        *,
        collection_name: str,
        filters: dict[str, str | bool | list[str]],
    ) -> None:
        """Delete only the points matching an ownership/resource scope."""
        raise NotImplementedError

    @abstractmethod
    def set_payload_by_filter(
        self,
        *,
        collection_name: str,
        payload: dict[str, Any],
        filters: dict[str, str | bool | list[str]],
    ) -> None:
        """Update a small metadata field without re-embedding document text."""
        raise NotImplementedError
