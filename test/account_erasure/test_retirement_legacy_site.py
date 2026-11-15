"""Site-specific legacy markers do not block another site's scoped status."""
from scr.integrations.retirement_legacy_projection import SQLLegacyEvidenceProjection
from uuid import uuid4
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.crud.memory import ChatMemoryRepository
from scr.stores.access import StudentAccessContext
from scr.stores.access.retirement_legacy_progress import legacy_evidence_status
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture


class LegacySiteTests(SQLFinalizerFixture):
    def test_other_site_ignored_but_matching_unbound_rows_remain_pending(self):
        ident = uuid4()
        access = StudentAccessContext(user_id=self.owner, role='student', course_offering_ids=(), identity_epoch=None)
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=None, site='other', channel_id='other', question_message_id='question'))
            row = ChatMemoryRepository(session).ensure_native_conversation_state(access=access, state_id=uuid4(),
                site='other', channel_id='channel', enable_default_title=True)
            memory_id = row.id
        self.assertEqual(legacy_evidence_status(self.factory, reference='operation-123', projection=SQLLegacyEvidenceProjection()), 'no_unbound_identity_rows')
        with self.factory.begin() as session: session.get(RagChatJob, ident).site = 'site'
        self.assertEqual(legacy_evidence_status(self.factory, reference='operation-123', projection=SQLLegacyEvidenceProjection()), 'legacy_identity_evidence_pending')
        with self.factory.begin() as session:
            session.get(RagChatJob, ident).site = 'other'
            session.get(UserMemoryFact, memory_id).raven_site = 'site'
        self.assertEqual(legacy_evidence_status(self.factory, reference='operation-123', projection=SQLLegacyEvidenceProjection()), 'legacy_identity_evidence_pending')

    def test_unscoped_memory_is_preserved_as_pending(self):
        from datetime import datetime, timezone
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(UserMemoryFact(id=ident, user_id=self.owner, owner_identity_epoch=None,
                approved_by_user_id=self.owner, source_chat_id=uuid4(), source_message_id=uuid4(),
                record_type='approved_fact', kind='preference', content='legacy',
                approved_at=datetime.now(timezone.utc)))
        self.assertEqual(legacy_evidence_status(self.factory, reference='operation-123', projection=SQLLegacyEvidenceProjection()), 'legacy_identity_evidence_pending')
        with self.factory() as session: self.assertIsNotNone(session.get(UserMemoryFact, ident))
