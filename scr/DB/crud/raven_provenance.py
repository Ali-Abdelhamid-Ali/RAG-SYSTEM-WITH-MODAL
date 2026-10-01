"""Repository-side validation for complete native Raven provenance groups."""

from __future__ import annotations

from hashlib import sha256
from typing import Iterable

from ..schemas.raven_provenance import RavenConversationRef, RavenMessageRef


class RavenProvenanceError(ValueError):
    """Raised before a partial or conflicting native row reaches persistence."""


def canonical_raven_provenance_key(*, record_type: str, values: Iterable[str]) -> str:
    """Hash a length-prefixed exact identity without relying on delimiter escaping."""

    if not isinstance(record_type, str) or not record_type:
        raise RavenProvenanceError("record_type is required")
    encoded = [record_type.encode("utf-8")]
    for value in values:
        if not isinstance(value, str) or not value:
            raise RavenProvenanceError("native provenance values must be non-empty strings")
        raw = value.encode("utf-8")
        encoded.append(len(raw).to_bytes(4, "big") + raw)
    return sha256(b"".join(encoded)).hexdigest()


def validate_native_conversation(*, reference: RavenConversationRef, provenance_key: str, record_type: str, identity: str) -> None:
    expected = canonical_raven_provenance_key(
        record_type=record_type,
        values=(reference.owner_user_id, reference.site, reference.channel_id, identity),
    )
    if provenance_key != expected:
        raise RavenProvenanceError("native Raven provenance key does not match its exact fields")


def validate_native_message(*, reference: RavenMessageRef, provenance_key: str, record_type: str, identity: str) -> None:
    expected = canonical_raven_provenance_key(
        record_type=record_type,
        values=(reference.owner_user_id, reference.site, reference.channel_id, reference.message_id, identity),
    )
    if provenance_key != expected:
        raise RavenProvenanceError("native Raven message provenance key does not match its exact fields")

