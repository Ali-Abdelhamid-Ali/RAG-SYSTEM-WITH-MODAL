"""Immutable evidence locator exchanged without cross-slice ORM objects."""
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class EvidenceKey:
    owner_user_id: str
    site: str
    channel_id: str
    message_id: str
    kind: Literal['question', 'reply']
    source_revision: int | None = None
