"""Immutable library selection for transaction-scoped retirement proofs."""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LibraryResourceProof:
    resource_ids: tuple
    version_ids: tuple
