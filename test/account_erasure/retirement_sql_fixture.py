"""Synthetic SQLite coverage of the conservative SQL finalizer."""
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from hashlib import sha256
import os
import json
import tempfile
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_raven_digest import current_raven_manifest_digest, SCOPE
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


class SQLFinalizerFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine('sqlite:///' + self.tmp.name + '/db')
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, 'connect')
        def collation(conn, _):
            conn.create_collation('utf8mb4_unicode_ci', lambda a,b: (a>b)-(a<b))
            conn.execute('PRAGMA foreign_keys=ON')
        models = (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, RetirementCacheDrain,
                  RetirementSQLReceipt, RetirementSemanticReceipt, RetirementCheckpointReceipt,
                  PrivateUploadReservation, QuestionImageReservation, CheckpointOwnership,
                  BrowserAuthFamily, BrowserAuthIdentity, RagLibraryResource, RagLibraryVersion,
                  RagLibraryJob, RagLibrarySearchLease, RagChatJob, MobileAssistantTurn,
                  MessageFeedback, RetrievalResult, UserMemoryFact)
        for model in models: model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        self.owner, self.epoch = 'one@example.invalid', 'a' * 64
        with self.factory.begin() as s:
            op = start_retirement(s, reference='operation-123', site='site', owner_user_id=self.owner, identity_epoch=self.epoch)
            op.state = 'known_checkpoints_swept'
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            s.add(RetirementCacheDrain(reference=op.reference, revoked_at=now-timedelta(hours=3),
                started_at=now-timedelta(hours=2), not_before=now-timedelta(hours=2)+timedelta(seconds=3601)))
        self.barrier = RetirementWorkerBarrier(self.tmp.name, self.factory)
        self.token = self.barrier.acquire_retirement(reference='operation-123')
        self.addCleanup(self.token.close)

    def run_final(self):
        # Unit SQL fixture only: actual HTTP signature verification is tested separately.
        RetirementRavenManifest.__table__.create(self.engine, checkfirst=True)
        RetirementRavenReceipt.__table__.create(self.engine, checkfirst=True)
        with self.factory() as s:
            already = s.get(RetirementRavenReceipt, 'operation-123') is not None
        if not already:
            stage_raven_job_manifest(self.factory, reference='operation-123', barrier_token=self.token, job_data=RetirementJobData())
            with self.factory.begin() as s:
                operation = s.get(IdentityRetirementOperation, 'operation-123')
                digest = current_raven_manifest_digest(s, operation, job_data=RetirementJobData())
                s.add(RetirementRavenReceipt(reference='operation-123', manifest_digest=digest,
                    signed_ack=json.dumps({'scope':SCOPE, 'key_id':'synthetic', 'body_sha256':'a'*64})))
        return finalize_retirement_sql(self.factory, ports=create_erasure_ports(), reference='operation-123', barrier_token=self.token, semantic_root=self.tmp.name,
            image_store=FileMobileImageStore(self.tmp.name,min_free_bytes=0,sweep_seconds=60), image_root=self.tmp.name)
