import os
from threading import Lock
from typing import Any

from scr.helper import QDRANT_TIMEOUT_SECONDS

from ..vectordbinterface import VectorDatabaseInterface, VectorMatch


class QdrantDBProvider(VectorDatabaseInterface):
    """Small Qdrant adapter; it exposes payloads and does not build prompts."""

    def __init__(self, url: str | None = None, api_key: str | None = None):
        self.url = url or os.getenv("QDRANT_URL")
        self.api_key = api_key or os.getenv("QDRANT_API_KEY")
        if not self.url:
            raise RuntimeError("QDRANT_URL is required when use_rag=true")
        self._client: Any | None = None
        self._client_lock = Lock()

    @property
    def client(self):
        if self._client is None:
            # Retrieval searches collections concurrently on their first call.
            with self._client_lock:
                if self._client is None:
                    from qdrant_client import QdrantClient

                    self._client = QdrantClient(
                        url=self.url,
                        api_key=self.api_key or None,
                        timeout=QDRANT_TIMEOUT_SECONDS,
                    )
        return self._client

    def search(
        self,
        collection_name: str,
        query_vector: list[float],
        limit: int,
        filters: dict[str, str | bool | list[str]] | None = None,
    ) -> list[VectorMatch]:
        # qdrant-client renamed ``search`` to ``query_points``. Supporting both
        # keeps this project usable with existing Qdrant installations.
        query_filter = self._build_filter(filters)
        if hasattr(self.client, "query_points"):
            response = self.client.query_points(
                collection_name=collection_name,
                query=query_vector,
                limit=limit,
                with_payload=True,
                query_filter=query_filter,
            )
            points = response.points
        else:
            points = self.client.search(
                collection_name=collection_name,
                query_vector=query_vector,
                limit=limit,
                with_payload=True,
                query_filter=query_filter,
            )

        return [
            VectorMatch(
                id=str(point.id),
                score=float(point.score),
                payload=dict(point.payload or {}),
            )
            for point in points
        ]

    def upsert(
        self,
        *,
        collection_name: str,
        points: list[tuple[str, list[float], dict[str, Any]]],
    ) -> None:
        if not points:
            return
        from qdrant_client.models import PointStruct

        self.client.upsert(
            collection_name=collection_name,
            points=[
                PointStruct(id=point_id, vector=vector, payload=payload)
                for point_id, vector, payload in points
            ],
            wait=True,
        )

    def delete_by_filter(
        self,
        *,
        collection_name: str,
        filters: dict[str, str | bool | list[str]],
    ) -> None:
        if not filters:
            raise ValueError("A non-empty scope filter is required to delete points")
        from qdrant_client.models import FilterSelector

        self.client.delete(
            collection_name=collection_name,
            points_selector=FilterSelector(filter=self._build_filter(filters)),
            wait=True,
        )

    def set_payload_by_filter(
        self,
        *,
        collection_name: str,
        payload: dict[str, Any],
        filters: dict[str, str | bool | list[str]],
    ) -> None:
        if not filters:
            raise ValueError("A non-empty scope filter is required to update points")
        from qdrant_client.models import FilterSelector

        self.client.set_payload(
            collection_name=collection_name,
            payload=payload,
            points=FilterSelector(filter=self._build_filter(filters)),
            wait=True,
        )

    @staticmethod
    def _build_filter(filters: dict[str, str | bool | list[str]] | None):
        if not filters:
            return None
        from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

        return Filter(
            must=[
                FieldCondition(
                    key=key,
                    match=MatchAny(any=value)
                    if isinstance(value, list)
                    else MatchValue(value=value),
                )
                for key, value in filters.items()
            ]
        )
