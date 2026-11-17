"""A real poller proof and subject flock surround thread inheritance."""
import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.schemas.course_selection import CourseSelectionState
from scr.integrations import raven_chat_service as service
from scr.integrations.frappe_rest.inbox import PollReport
from scr.integrations.frappe_rest.inbox_identity_barrier import InboxIdentityBarrier
from scr.integrations.frappe_rest.inbox_runtime import NativeJobInboxAcceptor
from scr.integrations.raven_job_contract import RavenJobAccepted
from scr.integrations.raven_native_source import VerifiedRavenSource
from scr.shared.account_epoch_evidence import AccountEpochEvidence
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from test.scr.integrations.frappe_rest import test_inbox as fixtures


@pytest.mark.parametrize("retire", [False, True])
def test_proven_thread_inherits_under_actual_subject_lease(tmp_path, monkeypatch, retire):
    engine = create_engine(f"sqlite:///{tmp_path / 'fence.sqlite'}", connect_args={"check_same_thread": False})
    @event.listens_for(engine, "connect")
    def collation(db, _):
        db.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
    for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion):
        model.__table__.create(engine)
    barrier = RetirementWorkerBarrier(str(tmp_path), sessionmaker(engine))
    evidence = AccountEpochEvidence("a" * 64, datetime(2020, 1, 1, tzinfo=UTC))
    monkeypatch.setattr("scr.integrations.frappe_rest.inbox_identity_barrier.job_account_evidence", lambda *_: evidence)
    world = fixtures._world()
    thread = fixtures._thread(world)
    poller = world.poller()
    poller._identity_barrier = InboxIdentityBarrier(barrier=barrier, identity_client=object(), site=fixtures.SITE)
    row = world.fake.documents["Raven Message"]["t1"]
    created = datetime(2026, 10, 29, 9, 6, tzinfo=UTC)
    source = VerifiedRavenSource(owner_user_id=fixtures.STUDENT, assigned_bot_id="bot", site=fixtures.SITE,
        conversation_channel_id=thread, message_channel_id=thread, source_title=None, channel_created_at=created,
        channel_last_activity_at=created, last_activity_is_creation_fallback=False, message_id="t1",
        content=row["content"], message_created_at=created, role="user", source_key="a" * 64)
    calls = []
    def resolve(**_):
        calls.append("source")
        return source
    async def accept(*args, **kwargs):
        calls.append("accept")
        if retire:
            from scr.stores.access.retirement_operation import require_identity_writable, RetirementOperationConflict
            from scr.integrations.raven_job_service import RavenJobEpochReconciliation
            try:
                with barrier._factory.begin() as session:
                    require_identity_writable(session, site=fixtures.SITE, owner_user_id=fixtures.STUDENT,
                                              identity_epoch=evidence.epoch)
            except RetirementOperationConflict as error:
                raise RavenJobEpochReconciliation("retired") from error
        return RavenJobAccepted(job_id="00000000-0000-0000-0000-000000000001",
            reply_message_id="00000000-0000-0000-0000-000000000002", status="delivered")
    lifecycle = SimpleNamespace(resolve_question=resolve, accept_verified_source=AsyncMock(side_effect=accept))
    app = SimpleNamespace(state=SimpleNamespace(retirement_http_configured=True, retirement_http_barrier=barrier,
        account_epoch_evidence=SimpleNamespace(account_evidence=lambda _: evidence),
        raven_native_job_lifecycle=lifecycle, raven_chat_session_factory=lambda: None,
        raven_chat_settings=SimpleNamespace(site=fixtures.SITE)))
    monkeypatch.setattr(service, "_mounted_settings", lambda _: app.state.raven_chat_settings)
    def inherit(factory, **kwargs):
        calls.append(("inherit", kwargs["parent_channel_id"], kwargs["identity_epoch"]))
        # An exclusive lease cannot coexist with this poller's shared lease.
        assert barrier._lock(fixtures.SITE, fixtures.STUDENT, exclusive=True) is None
        if retire:
            from scr.stores.access.retirement_operation import start_retirement
            with barrier._factory.begin() as session:
                start_retirement(session, reference="synthetic-thread-event", site=fixtures.SITE,
                    owner_user_id=fixtures.STUDENT, identity_epoch=evidence.epoch)
            assert barrier.acquire_retirement(reference="synthetic-thread-event") is None
        return CourseSelectionState()
    monkeypatch.setattr(service, "inherit_native_course_selection", inherit)
    poller._acceptor = NativeJobInboxAcceptor(app)
    try:
        report = PollReport()
        asyncio.run(poller._handle(row, report))
        assert calls == ["source", ("inherit", fixtures.CHANNEL, evidence.epoch), "accept"]
        if retire:
            assert report.accepted == 0
            token = barrier.acquire_retirement(reference="synthetic-thread-event")
        else:
            assert report.accepted == 1
            token = barrier._lock(fixtures.SITE, fixtures.STUDENT, exclusive=True)
        assert token is not None
        token.close()
    finally:
        engine.dispose()
