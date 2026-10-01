from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

import scr.DB.crud.jobs as jobs
from scr.integrations.raven_metadata_service import RavenMetadataService, _public_job_state, _utc_rfc3339


class _WorkerStore:
    calls: list[tuple[str, dict]] = []
    status = SimpleNamespace(id=uuid4(), state="uncertain", failure_kind=None, updated_at=datetime(2026, 10, 1, 12, 0, tzinfo=UTC))

    def __init__(self, _session_factory) -> None:
        pass

    def get_owned_answer_job(self, **kwargs):
        self.calls.append(("status", kwargs))
        return self.status

    def cancel_uncertain_answer(self, **kwargs):
        self.calls.append(("cancel", kwargs))
        return True

    def list_active_facts(self, **kwargs):
        self.calls.append(("facts", kwargs))
        return (SimpleNamespace(id=uuid4(), kind="preference", content="prefers diagrams"),)


def _service(monkeypatch) -> RavenMetadataService:
    _WorkerStore.calls = []
    monkeypatch.setattr(jobs, "RagChatJobWorkerStore", _WorkerStore)
    return RavenMetadataService(session_factory=object(), adapter=SimpleNamespace(site="raven.localhost"))


def test_metadata_service_binds_status_cancel_and_facts_to_the_native_owner(monkeypatch) -> None:
    service = _service(monkeypatch)

    async def scenario() -> None:
        status = await service.job_status(
            owner_user_id=" student-a ", channel_id=" thread-a ", question_message_id=" source-a ", source_revision=2
        )
        cancelled = await service.cancel_uncertain_job(
            owner_user_id=" student-a ", channel_id=" thread-a ", question_message_id=" source-a ", source_revision=2
        )
        facts = await service.active_facts(owner_user_id=" student-a ", limit=4)
        assert status["status"] == "uncertain"
        assert cancelled is True
        assert facts[0]["kind"] == "preference"

    asyncio.run(scenario())
    status_call, cancel_call, facts_call = _WorkerStore.calls
    assert status_call[1]["access"].user_id == "student-a"
    assert status_call[1]["site"] == "raven.localhost"
    assert status_call[1]["channel_id"] == "thread-a"
    assert status_call[1]["question_message_id"] == "source-a"
    assert status_call[1]["source_revision"] == 2
    assert cancel_call[1]["access"].user_id == "student-a"
    assert facts_call[1]["access"].user_id == "student-a"


def test_metadata_public_state_mapping_and_missing_owner_record_are_safe(monkeypatch) -> None:
    assert _public_job_state("pending", None) == "queued"
    assert _public_job_state("answered", None) == "delivering"
    assert _public_job_state("failed", "stale_source") == "stale"
    assert _public_job_state("failed", "cancelled") == "cancelled"
    assert _public_job_state("failed", "anything_else") == "failed"
    assert _utc_rfc3339(datetime(2026, 10, 1, 12, 0)) == "2026-10-01T12:00:00Z"

    service = _service(monkeypatch)
    _WorkerStore.status = None
    with pytest.raises(PermissionError):
        asyncio.run(service.job_status(owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a"))
