"""Immutable cross-slice feedback delivery identity read contract."""
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class FeedbackJobBinding:
    event_id: UUID
    site: str
    owner_user_id: str
    identity_epoch: str


class FeedbackJobProjection(Protocol):
    def candidate(self, session, *, now: datetime) -> FeedbackJobBinding | None: ...
    def lock_binding(self, session, *, event_id: UUID) -> FeedbackJobBinding | None: ...
