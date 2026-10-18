"""Pure deterministic identities retained across the v2 cutover.

All delivery callbacks and legacy request models are retired. Wire models are
owned exclusively by contracts.assistant_v2.models.
"""
from __future__ import annotations
import json
from typing import Literal
from uuid import UUID, uuid5
RAVEN_PERSISTENCE_NAMESPACE = UUID("6e0b4d40-0dfd-5a56-9760-1df29b4e380b")

def deterministic_job_id(site: str, channel_id: str, question_message_id: str, source_revision: int = 0) -> UUID:
    """Stable native job identity, revision-aware after the legacy revision.

    Revision zero deliberately remains byte-for-byte compatible with v1 so
    existing accepted work and callback receipts keep their original IDs.
    """

    return _stable_uuid(
        "raven-job-v1" if source_revision == 0 else "raven-job-v2",
        site,
        channel_id,
        question_message_id,
        source_revision=source_revision,
    )


def deterministic_reply_id(site: str, channel_id: str, question_message_id: str, source_revision: int = 0) -> UUID:
    return _stable_uuid(
        "raven-reply-v1" if source_revision == 0 else "raven-reply-v2",
        site,
        channel_id,
        question_message_id,
        source_revision=source_revision,
    )


def deterministic_generation_job_id(
    kind: Literal["title", "summary"],
    site: str,
    channel_id: str,
    question_message_id: str,
    source_revision: int = 0,
) -> UUID:
    """Stable IDs for low-priority work tied to the accepted source event."""

    return _stable_uuid(
        f"raven-{kind}-v1" if source_revision == 0 else f"raven-{kind}-v2",
        site,
        channel_id,
        question_message_id,
        source_revision=source_revision,
    )


def _stable_uuid(
    kind: str, site: str, channel_id: str, question_message_id: str, *, source_revision: int = 0
) -> UUID:
    if isinstance(source_revision, bool) or not isinstance(source_revision, int) or not 0 <= source_revision <= 2_147_483_647:
        raise ValueError("source_revision must be a non-negative 32-bit integer")
    values = (kind, site.strip(), channel_id.strip(), question_message_id.strip())
    if not all(values):
        raise ValueError("stable Raven identifiers require non-empty site, channel, and message IDs")
    if source_revision:
        values = (*values, source_revision)
    return uuid5(
        RAVEN_PERSISTENCE_NAMESPACE,
        json.dumps(values, ensure_ascii=False, separators=(",", ":")),
    )
