"""Metadata-only retrieval port consumed by the v2 runner."""
from typing import Protocol

from contracts.assistant_v2.models import PromptDependency
from scr.shared.assistant_v2 import stable_id, stage_hash  # noqa: F401


class CandidateRetriever(Protocol):
    def search(self, *, question: str, scope) -> list[PromptDependency]:
        """WP4: embedding/search metadata only, under exact fresh tuple filter."""
        ...

    def rerank(self, *, question: str, texts: dict[str, bytes]) -> list[str]:
        """Local reranker. Returned IDs must be a subset of the gated inputs."""
        ...
