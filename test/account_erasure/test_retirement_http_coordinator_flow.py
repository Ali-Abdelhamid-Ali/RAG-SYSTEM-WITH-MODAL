"""A real cached HTTP turn drains before signed revocation advances cleanup."""
from scr.integrations.retirement_http_barrier import RetirementHttpAdmission
from scr.integrations.retirement_erasure_composition import create_erasure_ports
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion, RagLibrarySearchLease
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, BearerVerificationPolicy
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore
from scr.integrations.assistant_mobile.routes import router
from scr.integrations.assistant_mobile.service import AssistantMobileService
from scr.integrations.retirement_http_barrier import RetirementHttpBarrierMiddleware
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
from scr.shared.student_principal import StudentPrincipal
from scr.stores.access.retirement_coordinator import run_retirement_cycle
from retirement_sql_trace_fixture import create_synthetic_trace_tables, synthetic_empty_trace_service
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest
from scr.stores.access.retirement_revocation_receipt import receive_oauth_revocation
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.stores.library.storage import LibraryOriginalStore
from test_mobile_image_epoch_auth_independent import Authority, Cache, Limiter
from test_retirement_cache_receipt import Replay
from test_retirement_checkpoint_sweep import _Store


class HttpCoordinatorFlow(unittest.TestCase):
    def test_blocked_http_signed_ack_and_restart_wait(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', RAVEN_LIBRARY_ORIGINAL_ROOT=tmp):
            engine = create_engine('sqlite:///' + tmp + '/db'); self.addCleanup(engine.dispose)
            @event.listens_for(engine, 'connect')
            def collation(conn, _): conn.create_collation('utf8mb4_unicode_ci', lambda a,b: (a>b)-(a<b))
            for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation,
                          QuestionImageReservation, RetirementSemanticReceipt, CheckpointOwnership,
                          RetirementCheckpointReceipt, RetirementCacheDrain, RagLibraryResource, RagLibraryVersion,
                          RagLibraryJob, RagLibrarySearchLease, RagChatJob, MobileAssistantTurn, UserMemoryFact): model.__table__.create(engine)
            RetirementRavenManifest.__table__.create(engine, checkfirst=True)
            create_synthetic_trace_tables(engine)
            factory = sessionmaker(engine, expire_on_commit=False)
            originals = LibraryOriginalStore(Path(tmp) / 'originals'); originals.root.mkdir()
            image_root = Path(tmp) / 'images'; image_root.mkdir()
            semantic_root = Path(tmp) / 'semantic'; semantic_root.mkdir()
            images = FileMobileImageStore(image_root, min_free_bytes=0, sweep_seconds=60)
            barrier = RetirementWorkerBarrier(tmp, factory)
            app = FastAPI(); app.add_middleware(RetirementHttpBarrierMiddleware)
            app.state.raven_chat_settings = SimpleNamespace(site='site')
            app.state.raven_chat_session_factory = factory; app.state.retirement_http_barrier = barrier; app.state.retirement_http_admission = RetirementHttpAdmission()
            owner, epoch, reference = 'user@example.invalid', 'a'*64, 'operation-123'
            principal = StudentPrincipal(sub=owner, role='student', channel='mobile', client_id='client',
                expires_at=datetime.fromtimestamp(2000, timezone.utc), identity_epoch=epoch)
            verifier = BearerIdentityVerifier(Authority([]), policy=BearerVerificationPolicy(frozenset({'client'}),60,1),
                limiter=Limiter(), wall_clock=lambda:1000, positive_cache=Cache(principal))
            service = object.__new__(AssistantMobileService)
            service.settings = SimpleNamespace(client_ip_header='', client_ip_trusted_hops=1, poll_after_seconds=1)
            entered, release = threading.Event(), threading.Event()
            async def identify(token, *, client_ip, require_epoch=False):
                return verifier.verify(token, client_ip=client_ip, require_epoch=require_epoch)
            async def turn(*args, **kwargs):
                entered.set(); await asyncio.to_thread(release.wait); return {'message': {'data': {}}}
            service.identify, service.turn = identify, turn
            app.state.assistant_mobile_service = service; app.include_router(router)
            key = ServiceKey('admin', ServicePurpose.ADMIN, 'site', b'x'*32)
            app.state.raven_service_auth_settings = ServiceAuthSettings('signed','isolated','testserver',(key,),
                'redis://localhost/0',allow_insecure_same_host_http=True)
            app.state.raven_service_auth_replay_store = Replay()
            @app.post('/receipt')
            async def receipt(request: Request):
                return await receive_oauth_revocation(request, session_factory=factory, expected_site='site')
            client = TestClient(app); results = []
            thread = threading.Thread(target=lambda: results.append(client.get('/v1/assistant/turns/123', headers={'authorization':'Bearer token'})))
            thread.start(); self.addCleanup(lambda: (release.set(), thread.join(2)))
            self.assertTrue(entered.wait(3))
            body = json.dumps(dict(site='site',owner_user_id=owner,identity_epoch=epoch,reference=reference,
                                   state='oauth_revoked'), separators=(',',':')).encode()
            signed = ServiceAuthRequest('POST','http','testserver','/receipt','',{},body)
            headers = sign_http_request(signed, key=key, owner_user_id=None, channel_id=None, nonce=uuid4().hex)
            response = client.post('/receipt', content=body, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['body_sha256'], sha256(body).hexdigest())
            args = dict(ports=create_erasure_ports(), reference=reference, original_store=originals, image_store=images, image_root=str(image_root),
                        semantic_root=str(semantic_root), worker_barrier=barrier, checkpoint_store=_Store(),
                        trace_service=synthetic_empty_trace_service(tmp))
            self.assertEqual(run_retirement_cycle(factory, **args).state, 'worker_drain_pending')
            release.set(); thread.join(3); self.assertEqual(results[0].status_code, 200)
            self.assertEqual(client.get('/v1/assistant/turns/123', headers={'authorization':'Bearer token'}).status_code, 503)
            self.assertEqual(run_retirement_cycle(factory, **args).state, 'cache_expiry_pending')
            with factory() as session:
                deadline = session.get(RetirementCacheDrain, reference).not_before
                self.assertEqual(session.get(IdentityRetirementSubject, {'site':'site','owner_user_id':owner}).active_reference, reference)
            self.assertEqual(run_retirement_cycle(factory, **args).state, 'cache_expiry_pending')
            with factory() as session: self.assertEqual(session.get(RetirementCacheDrain, reference).not_before, deadline)


if __name__ == '__main__': unittest.main()
