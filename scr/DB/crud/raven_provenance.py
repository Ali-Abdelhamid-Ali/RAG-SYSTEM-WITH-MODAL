"""Repository-side validation for complete native Raven provenance groups."""

from __future__ import annotations

from ..schemas.raven_provenance import RavenMessageRef
from scr.shared.provenance_key import RavenProvenanceError, canonical_raven_provenance_key


def validate_native_message(*, reference: RavenMessageRef, provenance_key: str, record_type: str, identity: str) -> None:
    expected = canonical_raven_provenance_key(
        record_type=record_type,
        values=(reference.owner_user_id, reference.site, reference.channel_id, reference.message_id, identity),
    )
    if provenance_key != expected:
        raise RavenProvenanceError("native Raven message provenance key does not match its exact fields")

