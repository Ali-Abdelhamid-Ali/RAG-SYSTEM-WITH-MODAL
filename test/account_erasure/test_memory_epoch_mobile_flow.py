"""A real mobile ask reaches epoch-scoped state and the SQL cleanup pass."""
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from scr.integrations.retirement_erasure_composition import create_erasure_ports
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.integrations.assistant_mobile.composition import LifecycleJobAcceptor, NativeMaterialRelease
from scr.integrations.assistant_mobile.contract import TurnView
from scr.integrations.assistant_mobile.service import AssistantMobileService
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.assistant_mobile.store import MobileTurnStore
from scr.integrations.raven_job_service import NativeRavenConversationStateStore, preselect_native_course
from scr.stores.access import StudentAccessContext
import test_job_epoch_service as fixture


class MobileEpochFlowTests(unittest.TestCase):
    setUp = fixture.ServiceReplayTests.setUp

    def test_real_mobile_ask_selection_and_summary(self):
        MobileAssistantTurn.__table__.create(self.engine)
        self.service._native_state_store_factory = lambda: NativeRavenConversationStateStore(self.factory)
        store = MobileTurnStore(self.factory)
        def source_factory(*, owner_user_id, channel_id, message_id, question, asked_at):
            return replace(self.source, owner_user_id=owner_user_id, conversation_channel_id=channel_id,
                message_channel_id=channel_id, message_id=message_id, content=question, message_created_at=asked_at)
        mobile = AssistantMobileService(settings=AssistantMobileSettings(sync_wait_seconds=0), verifier=None,
            enrollments=None, store=store, acceptor=LifecycleJobAcceptor(self.service), source_factory=source_factory,
            citation_reader=None, answer_text=lambda x:x, cited_lines=lambda _:(), selection_factory=lambda _:None,
            site='site', release_material=NativeMaterialRelease(self.factory))
        async def wait(record, seconds=None):
            return TurnView(status='request_in_progress', request_id=record.request_id, course=None, lesson=None,
                            turn_id=None, created_at=record.created_at)
        mobile._wait = wait
        request_id = uuid4(); owner = self.source.owner_user_id
        payload = json.dumps({'request_id':str(request_id), 'question':'hello', 'material':'none'}).encode()
        result = asyncio.run(mobile.ask(owner,payload,selections=None,identity_epoch='a'*64))
        self.assertEqual(result['message']['data']['status'],'request_in_progress')
        record = store.find(owner_user_id=owner,request_id=request_id)
        access = StudentAccessContext(user_id=owner,role='student',course_offering_ids=(),identity_epoch='a'*64)
        preselect_native_course(self.factory,owner_user_id=owner,site='site',channel_id=record.channel_id,
                                course_key='course-1',identity_epoch=access.identity_epoch)
        with self.factory.begin() as session:
            memory = ChatMemoryRepository(session)
            self.assertEqual(memory.get_course_selection(access=access,site='site',channel_id=record.channel_id).selected,('course-1',))
            summary = RagChatJobRepository(session).accept_or_coalesce_native_summary(access=access, job_id=uuid4(),
                site='site', channel_id=record.channel_id,question_message_id='summary-source',question='hello')
            summary.state='generating'; summary.lease_fence=1
            summary.lease_expires_at=datetime.now(timezone.utc).replace(tzinfo=None)+timedelta(minutes=1)
            sid, version = summary.id, summary.summary_coalesce_version
        with self.factory.begin() as session:
            self.assertTrue(RagChatJobRepository(session).complete_native_summary_if_fenced(access=access, job_id=sid,
                lease_fence=1, expected_coalesce_version=version,expected_version=0,expected_watermark_message_id=None,
                summary='bounded summary',summary_token_count=2,watermark_message_id='reply'))
        with self.factory() as session:
            state = ChatMemoryRepository(session).get_native_conversation_state(access=access,site='site',channel_id=record.channel_id)
            self.assertEqual((state.owner_identity_epoch,state.summary),('a'*64,'bounded summary'))
            self.assertEqual(session.get(RagChatJob,record.job_id).owner_identity_epoch,'a'*64)
            self.assertEqual(session.get(MobileAssistantTurn,record.job_id).owner_user_id,owner)
            state_id = state.id
        # The downstream stores/receipts are synthetic; this checks the SQL pass,
        # not the external deletion workflow or MariaDB concurrency.
        from retirement_sql_fixture import (RetirementCacheDrain, RetirementSQLReceipt, RetirementSemanticReceipt,
            RetirementCheckpointReceipt, PrivateUploadReservation, QuestionImageReservation, CheckpointOwnership,
            BrowserAuthFamily, BrowserAuthIdentity, RagLibraryResource, RagLibraryVersion, RagLibraryJob,
            RagLibrarySearchLease, MessageFeedback, RetrievalResult)
        from scr.stores.access.retirement_operation import start_retirement
        from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
        from scr.stores.access.retirement_sql_finalizer import finalize_retirement_sql
        from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
        from scr.stores.access.retirement_raven_digest import SCOPE, current_raven_manifest_digest
        from scr.stores.access.retirement_raven_receiver import receive_raven_removal
        from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
        from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
        from test_retirement_cache_receipt import Replay
        for model in (RetirementCacheDrain, RetirementSQLReceipt, RetirementSemanticReceipt, RetirementCheckpointReceipt,
                      PrivateUploadReservation, QuestionImageReservation, CheckpointOwnership, BrowserAuthFamily,
                      BrowserAuthIdentity, RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease,
                      MessageFeedback, RetrievalResult, RetirementRavenManifest, RetirementRavenReceipt): model.__table__.create(self.engine)
        from retirement_sql_trace_fixture import create_synthetic_trace_tables, synthetic_empty_trace_service
        create_synthetic_trace_tables(self.engine)
        with tempfile.TemporaryDirectory() as root:
            with self.factory.begin() as session:
                op = start_retirement(session,reference='operation-123',site='site',owner_user_id=owner,identity_epoch='a'*64)
                op.state = 'known_checkpoints_swept'
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                session.add(RetirementCacheDrain(reference=op.reference, revoked_at=now-timedelta(hours=3),
                    started_at=now-timedelta(hours=2),not_before=now-timedelta(hours=2)+timedelta(seconds=3601)))
            token = RetirementWorkerBarrier(root,self.factory).acquire_retirement(reference='operation-123')
            try:
                synthetic_empty_trace_service(root).run(self.factory, reference='operation-123', barrier_token=token, job_data=RetirementJobData(), library_data=LibraryLifecycleData())
                stage_raven_job_manifest(self.factory,reference='operation-123',barrier_token=token, job_data=RetirementJobData())
                with self.factory() as session:
                    from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
                    digest = current_raven_manifest_digest(session,session.get(IdentityRetirementOperation,'operation-123'), job_data=RetirementJobData())
                app = FastAPI(); key = ServiceKey('admin',ServicePurpose.ADMIN,'site',b'x'*32)
                app.state.raven_service_auth_settings = ServiceAuthSettings('signed','isolated','testserver',(key,),
                    'redis://localhost/0',allow_insecure_same_host_http=True)
                app.state.raven_service_auth_replay_store = Replay()
                @app.post('/receipt')
                async def receipt(request: Request):
                    return await receive_raven_removal(request,session_factory=self.factory,expected_site='site',job_data=RetirementJobData())
                body = json.dumps(dict(site='site',owner_user_id=owner,identity_epoch='a'*64,reference='operation-123',
                                       scope=SCOPE,manifest_digest=digest),separators=(',',':')).encode()
                signed = ServiceAuthRequest('POST','http','testserver','/receipt','',{},body)
                headers = sign_http_request(signed,key=key,owner_user_id=None,channel_id=None,nonce=uuid4().hex)
                self.assertEqual(TestClient(app).post('/receipt',content=body,headers=headers).status_code,200)
                counts = finalize_retirement_sql(self.factory, ports=create_erasure_ports(),reference='operation-123',barrier_token=token,semantic_root=root,image_root=root,
                    image_store=FileMobileImageStore(root,min_free_bytes=0,sweep_seconds=60))
            finally: token.close()
            self.assertEqual((counts['memory_states'],counts['mobile_turns']), (1,1))
            with self.factory() as session:
                self.assertIsNone(session.get(UserMemoryFact,state_id))
                self.assertIsNone(session.get(MobileAssistantTurn,record.job_id))
                self.assertIsNone(session.get(RagChatJob,record.job_id))


if __name__ == '__main__': unittest.main()
