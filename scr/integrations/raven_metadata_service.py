"""Owner-scoped Raven job status and active-memory operations for the S2S bridge."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import anyio

from scr.stores.access.backend_client import StudentAccessContext


class RavenMetadataService:
    def __init__(self, *, session_factory: Any, adapter: Any) -> None:
        self._session_factory = session_factory
        self._adapter = adapter

    async def job_status(
        self, *, owner_user_id: str, channel_id: str, question_message_id: str, source_revision: int = 0
    ) -> dict[str, str]:
        """Return safe state only for the bridge-verified source event."""

        access = _access(owner_user_id)

        def read() -> dict[str, str]:
            from scr.DB.crud.jobs import RagChatJobWorkerStore

            status = RagChatJobWorkerStore(self._session_factory).get_owned_answer_job(
                access=access,
                site=self._adapter.site,
                channel_id=channel_id.strip(),
                question_message_id=question_message_id.strip(),
                source_revision=source_revision,
            )
            if status is None:
                raise PermissionError("job is not accessible")
            state = _public_job_state(status.state, status.failure_kind)
            return {"job_id": str(status.id), "status": state, "updated_at": _utc_rfc3339(status.updated_at)}

        return await anyio.to_thread.run_sync(read)

    async def cancel_uncertain_job(
        self, *, owner_user_id: str, channel_id: str, question_message_id: str, source_revision: int = 0
    ) -> bool:
        """Acknowledge an uncertain answer without reissuing model generation."""

        access = _access(owner_user_id)

        def cancel() -> bool:
            from scr.DB.crud.jobs import RagChatJobWorkerStore

            return RagChatJobWorkerStore(self._session_factory).cancel_uncertain_answer(
                access=access,
                site=self._adapter.site,
                channel_id=channel_id.strip(),
                question_message_id=question_message_id.strip(),
                source_revision=source_revision,
            )

        return await anyio.to_thread.run_sync(cancel)

    async def active_facts(self, *, owner_user_id: str, limit: int) -> list[dict[str, str]]:
        """List only the requesting student's explicitly approved active facts."""

        access = _access(owner_user_id)

        def read() -> list[dict[str, str]]:
            from scr.DB.crud.jobs import RagChatJobWorkerStore

            facts = RagChatJobWorkerStore(self._session_factory).list_active_facts(access=access, limit=limit)
            return [{"fact_id": str(fact.id), "kind": fact.kind, "content": fact.content} for fact in facts]

        return await anyio.to_thread.run_sync(read)



def _access(owner_user_id: str) -> StudentAccessContext:
    return StudentAccessContext(user_id=owner_user_id.strip(), role="student", course_offering_ids=())


def _utc_rfc3339(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _public_job_state(state: str, failure_kind: str | None) -> str:
    if state == "pending":
        return "queued"
    if state == "processing":
        return "dispatching"
    if state == "generating":
        return "generating"
    if state == "answered" or state == "delivering":
        return "delivering"
    if state == "delivered":
        return "delivered"
    if state == "uncertain":
        return "uncertain"
    if state == "failed" and failure_kind == "stale_source":
        return "stale"
    if state == "failed" and failure_kind == "cancelled":
        return "cancelled"
    return "failed"
