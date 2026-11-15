"""Stable, length-prefixed provenance hashing independent of persistence."""
from hashlib import sha256
from typing import Iterable


class RavenProvenanceError(ValueError):
    """An exact provenance identity is incomplete or conflicting."""


def canonical_raven_provenance_key(*, record_type: str, values: Iterable[str]) -> str:
    """Preserve the persisted byte format, including Unicode and field order."""
    if not isinstance(record_type, str) or not record_type:
        raise RavenProvenanceError("record_type is required")
    encoded = [record_type.encode("utf-8")]
    for value in values:
        if not isinstance(value, str) or not value:
            raise RavenProvenanceError("native provenance values must be non-empty strings")
        raw = value.encode("utf-8")
        encoded.append(len(raw).to_bytes(4, "big") + raw)
    return sha256(b"".join(encoded)).hexdigest()
