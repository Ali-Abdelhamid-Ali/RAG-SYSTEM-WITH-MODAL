"""Stable native identities shared by source validation and answering."""
from uuid import UUID, uuid5
import json
from scr.shared.persistence_limits import MAX_DATABASE_INTEGER

RAVEN_PERSISTENCE_NAMESPACE = UUID("6e0b4d40-0dfd-5a56-9760-1df29b4e380b")

def stable_uuid(
    kind: str, site: str, channel_id: str, question_message_id: str, *, source_revision: int = 0
) -> UUID:
    if isinstance(source_revision, bool) or not isinstance(source_revision, int) or not 0 <= source_revision <= MAX_DATABASE_INTEGER:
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



def deterministic_job_id(site: str, channel_id: str, question_message_id: str, source_revision: int = 0) -> UUID:
    return stable_uuid('raven-job-v1' if source_revision == 0 else 'raven-job-v2', site,
                       channel_id, question_message_id, source_revision=source_revision)
