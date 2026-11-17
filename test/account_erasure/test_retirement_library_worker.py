"""Run real operation-scoped library cleanup on SQLite and temporary files."""
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest
from retirement_sql_trace_fixture import create_synthetic_trace_tables, synthetic_empty_trace_service
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion, RagLibrarySearchLease
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, _key
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence
from scr.stores.access.retirement_library_worker import run_retirement_cleanup_batch
from scr.stores.access.retirement_operation import RetirementOperationConflict, start_retirement
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.stores.library.semantic_checkpoint import SemanticCheckpoint, checkpoint_scope, semantic_scope_directory
from scr.stores.library.storage import LibraryOriginalStore


class Qdrant:
    def __init__(self): self.deleted = []; self.fail = False
    def delete_version(self, *, collection_name, version_id):
        if self.fail: raise OSError('unavailable')
        self.deleted.append(version_id)


class ScopedLibraryWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = create_engine('sqlite:///' + str(self.root/'db'))
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, 'connect')
        def collation(connection, _):
            connection.create_collation('utf8mb4_unicode_ci', lambda a,b: (a>b)-(a<b))
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation,
                      QuestionImageReservation, RetirementSemanticReceipt, RetirementCacheDrain,
                      RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease, RagChatJob, MobileAssistantTurn):
            model.__table__.create(self.engine)
        RetirementRavenManifest.__table__.create(self.engine, checkfirst=True)
        create_synthetic_trace_tables(self.engine)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        self.originals = LibraryOriginalStore(self.root/'originals'); self.originals.root.mkdir()
        self.image_root = self.root/'images'; self.image_root.mkdir()
        self.image_store = FileMobileImageStore(self.image_root, min_free_bytes=0, sweep_seconds=60)
        self.semantic_root = self.root/'semantic'; self.semantic_root.mkdir()
        self.owner, self.epoch = 'student@example.com', 'a'*64
        self.barrier = RetirementWorkerBarrier(str(self.originals.root), self.factory)
        self.qdrant = Qdrant()
        self.args = dict(ports=create_erasure_ports(), reference='operation-123', original_store=self.originals, image_store=self.image_store,
                         image_root=str(self.image_root), semantic_root=str(self.semantic_root),
                         worker_barrier=self.barrier, hybrid_qdrant=self.qdrant,
                         trace_service=synthetic_empty_trace_service(self.originals.root))
        with self.factory.begin() as session:
            start_retirement(session, reference=self.args['reference'], site='site',
                             owner_user_id=self.owner, identity_epoch=self.epoch)

    def seed(self, *, owner=None, epoch=None, shared_path=None, pending=False):
        owner = owner or self.owner
        resource, version = uuid4(), uuid4()
        path, digest = self.originals.write_private_original(resource_id=resource, version_id=version,
                                                             filename='x.txt', content=b'private')
        if shared_path is not None: path = shared_path
        with checkpoint_scope(version, digest):
            SemanticCheckpoint(str(self.semantic_root), 'profile').write(['private'], [[1.0]])
        with self.factory.begin() as session:
            session.add(RagLibraryResource(id=resource, scope='private', owner_user_id=owner,
                owner_identity_epoch=epoch, course_ref='course', title='private', publication_state='private',
                created_by_user_id=owner))
            session.add(RagLibraryVersion(id=version, resource_id=resource, version_number=1, state='staged',
                original_digest=digest, original_relative_path=path, original_retention='private',
                index_profile='hybrid-v1', created_by_user_id=owner))
            if pending:
                session.add(RagLibraryJob(id=uuid4(), resource_id=resource, version_id=version, kind='cleanup',
                    state='pending', job_key=uuid4().hex, attempts=0, max_attempts=3, lease_fence=0))
        return resource, version, path, digest

    def ack(self):
        with self.factory.begin() as session:
            session.add(RetirementCacheDrain(reference=self.args['reference'], revoked_at=datetime.now(UTC)))

    def test_no_ack_blocks_all_effects(self):
        _, version, path, digest = self.seed(epoch=self.epoch)
        evidence = QuestionImageEvidence('mobile:'+'a'*64, 'mobile:'+str(uuid4()), 0)
        reservation = uuid4()
        with self.factory.begin() as session:
            session.add(QuestionImageReservation(id=reservation, site='site', owner_user_id=self.owner,
                identity_epoch=self.epoch, channel_id=evidence.channel_id, message_id=evidence.message_id,
                image_index=evidence.index, state='reserved'))
        image_key = _key(evidence.channel_id, evidence.message_id, evidence.index)
        self.image_store.put_reserved(image_key, b'image', ttl_seconds=3600, reservation_id=reservation)
        with self.assertRaises(RetirementOperationConflict): run_retirement_cleanup_batch(self.factory, **self.args)
        self.assertTrue((self.originals.root/path).exists())
        self.assertEqual(self.image_store.get(image_key), b'image')
        self.assertTrue((self.semantic_root/semantic_scope_directory(version,digest)).exists())
        with self.factory() as session:
            self.assertEqual(session.get(IdentityRetirementOperation, self.args['reference']).state, 'accepted')
            self.assertEqual(list(session.scalars(select(RagLibraryJob))), [])

    def test_scopes_worker_to_operation_and_cleans_legacy_but_retains_foreign(self):
        _, version, path, digest = self.seed(epoch=self.epoch)
        _, other_version, other_path, other_digest = self.seed(owner='other@example.com',epoch=self.epoch,pending=True)
        _, legacy_version, legacy_path, legacy_digest = self.seed(epoch=None)
        self.ack()
        result = run_retirement_cleanup_batch(self.factory, **self.args)
        self.assertEqual(result.state, 'checkpoint_store_pending')
        self.assertFalse((self.originals.root/path).exists())
        self.assertFalse((self.semantic_root/semantic_scope_directory(version,digest)).exists())
        self.assertFalse((self.originals.root/legacy_path).exists())
        self.assertFalse((self.semantic_root/semantic_scope_directory(legacy_version,legacy_digest)).exists())
        self.assertTrue((self.originals.root/other_path).exists())
        self.assertTrue((self.semantic_root/semantic_scope_directory(other_version,other_digest)).exists())
        self.assertEqual(set(self.qdrant.deleted), {version, legacy_version})
        with self.factory() as session:
            self.assertEqual(session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id==other_version)).state, 'pending')
            subject=session.get(IdentityRetirementSubject, {'site':'site','owner_user_id':self.owner})
            self.assertEqual(subject.active_reference, self.args['reference'])

    def test_failed_worker_retries_without_releasing_subject_fence(self):
        _, version, path, _ = self.seed(epoch=self.epoch)
        self.ack(); self.qdrant.fail = True
        self.assertEqual(run_retirement_cleanup_batch(self.factory, **self.args).state, 'library_cleanup_pending')
        self.assertTrue((self.originals.root/path).exists())
        with self.factory.begin() as session:
            job=session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id==version))
            job.available_at=datetime.now(UTC)-timedelta(seconds=1)
            subject=session.get(IdentityRetirementSubject, {'site':'site','owner_user_id':self.owner})
            self.assertEqual(subject.active_reference,self.args['reference'])
        self.qdrant.fail = False
        result=run_retirement_cleanup_batch(self.factory, **self.args)
        self.assertFalse((self.originals.root/path).exists())
        self.assertNotEqual(result.state,'complete')
