"""Synthetic SQLite coverage of the conservative SQL finalizer."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from hashlib import sha256
import os
import tempfile
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.browser_session import BrowserAuthFamily, BrowserAuthIdentity
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.stores.access.retirement_operation import start_retirement, RetirementOperationConflict
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.stores.access.retirement_sql_finalizer import finalize_retirement_sql


from retirement_sql_fixture import SQLFinalizerFixture


class SQLFinalizerTests(SQLFinalizerFixture):
    def test_finalizes_empty_scope_and_replays_without_releasing_fence(self):
        result = self.run_final()
        self.assertEqual(result, self.run_final())
        with self.factory() as s:
            self.assertEqual(s.get(IdentityRetirementOperation, 'operation-123').state, 'sql_pass_completed')
            self.assertEqual(s.get(IdentityRetirementSubject, {'site':'site','owner_user_id':self.owner}).active_reference, 'operation-123')
            self.assertNotIn(self.owner, s.get(RetirementSQLReceipt, 'operation-123').counts_json)

    def test_unattributed_resource_rolls_back_without_receipt(self):
        with self.factory.begin() as s:
            s.add(RagLibraryResource(id=uuid4(), scope='private', owner_user_id=self.owner,
                owner_identity_epoch=None, course_ref='course', title='private', publication_state='deleted', created_by_user_id=self.owner))
        with self.assertRaises(RetirementOperationConflict): self.run_final()
        with self.factory() as s:
            self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))
            self.assertEqual(s.get(IdentityRetirementOperation, 'operation-123').state, 'known_checkpoints_swept')

    def seed_jobs_and_shared(self):
        mine, other, public = uuid4(), uuid4(), uuid4()
        with self.factory.begin() as s:
            for ident, owner in ((mine, self.owner), (other, 'two@example.invalid')):
                s.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=owner,
                    owner_identity_epoch=self.epoch, site='site', channel_id='channel', question_message_id=ident.hex))
            s.add(RagLibraryResource(id=public, scope='public', owner_user_id=None, course_ref='course',
                title='shared academic material', publication_state='published', created_by_user_id=self.owner))
        return mine, other, public

    def test_unbound_shared_provenance_refuses_without_touching_other_epoch(self):
        mine, other, public = self.seed_jobs_and_shared()
        with self.assertRaisesRegex(RetirementOperationConflict, 'provenance'):
            self.run_final()
        with self.factory() as s:
            self.assertIsNotNone(s.get(RagChatJob, mine))
            self.assertIsNotNone(s.get(RagChatJob, other))
            resource = s.get(RagLibraryResource, public)
            self.assertEqual(resource.title, 'shared academic material')
            self.assertEqual(resource.created_by_user_id, self.owner)
            self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))

    def test_unbound_private_version_provenance_refuses(self):
        resource, version = uuid4(), uuid4()
        with self.factory.begin() as s:
            s.add(RagLibraryResource(id=resource, scope='private', owner_user_id='two@example.invalid',
                owner_identity_epoch='b'*64, course_ref='course', title='other', publication_state='private',
                created_by_user_id='two@example.invalid'))
            s.flush()
            s.add(RagLibraryVersion(id=version, resource_id=resource, version_number=1, state='staged',
                original_retention='private', created_by_user_id='two@example.invalid', approved_by_user_id=self.owner))
        with self.assertRaisesRegex(RetirementOperationConflict, 'version provenance'):
            self.run_final()
        with self.factory() as s:
            self.assertEqual(s.get(RagLibraryVersion, version).approved_by_user_id, self.owner)
            self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))

    def test_deletes_bound_job_without_touching_other_owner(self):
        mine, other, public = self.seed_jobs_and_shared()
        with self.factory.begin() as s:
            s.get(RagLibraryResource, public).created_by_user_id = 'two@example.invalid'
        self.assertEqual(self.run_final()['jobs'], 1)
        with self.factory() as s:
            self.assertIsNone(s.get(RagChatJob, mine))
            self.assertIsNotNone(s.get(RagChatJob, other))
            self.assertEqual(s.get(RagLibraryResource, public).title, 'shared academic material')

    def test_cleans_proven_private_resource_without_touching_other_owner(self):
        owned, other, version = uuid4(), uuid4(), uuid4()
        with self.factory.begin() as s:
            for ident, owner, epoch in ((owned, self.owner, self.epoch), (other, 'two@example.invalid', 'b'*64)):
                s.add(RagLibraryResource(id=ident, scope='private', owner_user_id=owner, owner_identity_epoch=epoch,
                    course_ref='course', title='private', publication_state='deleted', created_by_user_id=owner))
            s.flush()
            s.add(RagLibraryVersion(id=version, resource_id=owned, version_number=1, state='deleted',
                original_retention='private', created_by_user_id=self.owner))
            s.flush()
            s.add(RagLibraryJob(id=uuid4(), job_key='cleanup-proof', resource_id=owned, version_id=version,
                kind='cleanup', state='completed'))
            s.add(RetirementSemanticReceipt(reference='operation-123', version_id=version,
                root_fingerprint=sha256(os.path.realpath(self.tmp.name).encode()).hexdigest()))
        result = self.run_final()
        self.assertEqual(result['private_resources'], 1)
        with self.factory() as s:
            self.assertIsNone(s.get(RagLibraryResource, owned))
            self.assertIsNone(s.get(RagLibraryVersion, version))
            self.assertIsNotNone(s.get(RagLibraryResource, other))

    def test_receipt_insert_failure_rolls_back_every_effect(self):
        mine, other, public = self.seed_jobs_and_shared()
        with self.factory.begin() as s:
            s.get(RagLibraryResource, public).created_by_user_id = 'two@example.invalid'
        def fail(_mapper, _connection, _target): raise RuntimeError('receipt failure')
        event.listen(RetirementSQLReceipt, 'before_insert', fail)
        self.addCleanup(lambda: event.remove(RetirementSQLReceipt, 'before_insert', fail))
        with self.assertRaisesRegex(RuntimeError, 'receipt failure'): self.run_final()
        with self.factory() as s:
            self.assertIsNotNone(s.get(RagChatJob, mine))
            self.assertEqual(s.get(RagLibraryResource, public).created_by_user_id, 'two@example.invalid')
            self.assertEqual(s.get(IdentityRetirementOperation, 'operation-123').state, 'known_checkpoints_swept')
            self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))

if __name__ == '__main__': unittest.main()
