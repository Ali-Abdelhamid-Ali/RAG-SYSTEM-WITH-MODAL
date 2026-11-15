"""A restarted coordinator resumes library, semantic and image cleanup locally."""
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from pathlib import Path
from datetime import timedelta
import json
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
from scr.stores.access.retirement_revocation_receipt import receive_oauth_revocation
from test_retirement_cache_receipt import Replay
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from retirement_coordinator_schema_fixture import extra_models
from retirement_sql_trace_fixture import synthetic_empty_trace_service, record_synthetic_raven_receipt
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix
import test_retirement_checkpoint_sweep as checkpoint_fixtures
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion, RagLibrarySearchLease
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence
from scr.integrations.assistant_mobile.question_image_reservation import reserve_image
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, _key
from scr.stores.access.retirement_coordinator import run_retirement_cycle
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.stores.library.semantic_checkpoint import SemanticCheckpoint, checkpoint_scope, semantic_scope_directory
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.library.worker import LibraryWorker

class _Qdrant:
    def __init__(self): self.deleted = []
    def delete_version(self, *, collection_name, version_id): self.deleted.append(version_id)


class RetirementCoordinatorTests(unittest.TestCase):
    def test_failure_then_restart_finishes_known_stores_without_finalizing(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = create_engine("sqlite:///" + str(Path(tmp) / "db.sqlite"))
            self.addCleanup(engine.dispose)
            @event.listens_for(engine, "connect")
            def collation(connection, _record):
                connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
            for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation,
                          QuestionImageReservation, RetirementSemanticReceipt, CheckpointOwnership,
                          RetirementCheckpointReceipt, RetirementCacheDrain, *extra_models(), RagLibraryResource,
                          RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease):
                model.__table__.create(engine)
            factory = sessionmaker(engine, expire_on_commit=False)
            originals = LibraryOriginalStore(Path(tmp) / "originals")
            originals.root.mkdir()
            image_root = Path(tmp) / "images"
            image_root.mkdir()
            image_store = FileMobileImageStore(image_root, min_free_bytes=0, sweep_seconds=60)
            resource, version, digest = uuid4(), uuid4(), "a" * 64
            path, digest = originals.write_private_original(resource_id=resource, version_id=version,
                                                            filename="private.txt", content=b"private")
            semantic_root = str(Path(tmp) / "semantic")
            with checkpoint_scope(version, digest): SemanticCheckpoint(semantic_root, "profile").write(["private"], [[1.0]])
            owner, epoch = "student@example.com", "b" * 64
            evidence = QuestionImageEvidence("mobile:" + "a" * 64, "mobile:" + str(uuid4()), 0)
            with factory.begin() as session:
                session.add(RagLibraryResource(id=resource, scope="private", owner_user_id=owner,
                    owner_identity_epoch=epoch, course_ref="course", title="private", publication_state="private",
                    created_by_user_id=owner))
                session.add(RagLibraryVersion(id=version, resource_id=resource, version_number=1, state="staged",
                    original_digest=digest, original_relative_path=path, original_retention="private",
                    index_profile="hybrid-v1", created_by_user_id=owner))
                rid = reserve_image(session, site="site", owner_user_id=owner, identity_epoch=epoch, evidence=evidence)
            checkpoint_store = checkpoint_fixtures._Store()
            prefix = memory_thread_prefix(owner_user_id=owner, site="site", channel_id="channel", identity_epoch=epoch)
            legacy = memory_thread_prefix(owner_user_id=owner, site="site", channel_id="channel")
            checkpoint_store.saver.tables["checkpoints"].update({prefix + "0", legacy + "0"})
            with factory.begin() as session:
                session.add(CheckpointOwnership(prefix=prefix, owner_user_id=owner, identity_epoch=epoch,
                                                site="site", channel_id="channel"))
            image_key = _key(evidence.channel_id, evidence.message_id, evidence.index)
            image_store.put_reserved(image_key, b"synthetic-image", ttl_seconds=3600, reservation_id=rid)
            barrier = RetirementWorkerBarrier(str(originals.root), factory)
            active_worker = barrier.acquire_worker(site="site", owner_user_id=owner, identity_epoch=epoch)
            self.assertIsNotNone(active_worker)
            with factory.begin() as session:
                start_retirement(session, reference="operation-123", site="site", owner_user_id=owner, identity_epoch=epoch)
            args = dict(ports=create_erasure_ports(), reference="operation-123", original_store=originals, image_store=image_store,
                        image_root=str(image_root), semantic_root=semantic_root, worker_barrier=barrier, trace_service=synthetic_empty_trace_service(originals.root),
                        checkpoint_store=checkpoint_store)
            self.assertEqual(run_retirement_cycle(factory, **args).state, "worker_drain_pending")
            self.assertIsNotNone(image_store.get(image_key))
            active_worker.close()
            app = FastAPI()
            key = ServiceKey("admin", ServicePurpose.ADMIN, "site", b"x" * 32)
            app.state.raven_service_auth_settings = ServiceAuthSettings("signed", "isolated", "testserver", (key,),
                "redis://localhost/0", allow_insecure_same_host_http=True)
            app.state.raven_service_auth_replay_store = Replay()
            @app.post("/receipt")
            async def receipt(request: Request):
                return await receive_oauth_revocation(request, session_factory=factory, expected_site="site")
            body = json.dumps(dict(site="site", owner_user_id=owner, identity_epoch=epoch,
                                   reference="operation-123", state="oauth_revoked"), separators=(",", ":")).encode()
            signed = ServiceAuthRequest("POST", "http", "testserver", "/receipt", "", {}, body)
            headers = sign_http_request(signed, key=key, owner_user_id=None, channel_id=None, nonce=uuid4().hex)
            self.assertEqual(TestClient(app).post("/receipt", content=body, headers=headers).status_code, 200)
            with patch("scr.integrations.assistant_mobile.question_image_reservation.erase_reserved_image", side_effect=OSError("outage")):
                with self.assertRaises(OSError): run_retirement_cycle(factory, **args)
            with factory() as session:
                self.assertEqual(session.get(IdentityRetirementOperation, "operation-123").state, "cleaning")
                self.assertEqual(session.get(QuestionImageReservation, rid).state, "reserved")
            result = run_retirement_cycle(factory, **args)
            self.assertEqual((result.state, result.cleaned_images), ("library_cleanup_pending", 1))
            self.assertIsNone(image_store.get(image_key))
            qdrant = _Qdrant()
            worker = LibraryWorker(session_factory=factory, pipeline=None, originals=originals,
                                   hybrid_qdrant=qdrant, semantic_checkpoint_root=semantic_root)
            self.assertEqual(worker.run_once().outcome, "completed")
            result = run_retirement_cycle(factory, **args)
            self.assertEqual(result.state, "cache_expiry_pending")
            self.assertEqual(run_retirement_cycle(factory, **args).state, "cache_expiry_pending")
            with factory.begin() as session:
                row = session.get(RetirementCacheDrain, "operation-123")
                deadline = row.not_before
            self.assertEqual(run_retirement_cycle(factory, **args).state, "cache_expiry_pending")
            with factory.begin() as session:
                row = session.get(RetirementCacheDrain, "operation-123")
                self.assertEqual(row.not_before, deadline)
                row.started_at = row.started_at - timedelta(hours=2)
                row.not_before = row.started_at + timedelta(seconds=3601)
            self.assertEqual(run_retirement_cycle(factory, **args).state, "raven_ack_pending")
            token = barrier.acquire_retirement(reference="operation-123")
            try:
                record_synthetic_raven_receipt(factory, reference="operation-123", barrier_token=token)
            finally:
                token.close()
            self.assertEqual(run_retirement_cycle(factory, **args).state, "sql_pass_completed")
            self.assertNotIn(prefix + "0", checkpoint_store.saver.tables["checkpoints"])
            self.assertIn(legacy + "0", checkpoint_store.saver.tables["checkpoints"])
            self.assertFalse((originals.root / path).exists())
            self.assertFalse((Path(semantic_root) / semantic_scope_directory(version, digest)).exists())
            with factory() as session:
                self.assertIsNone(session.get(RagLibraryResource, resource))
                self.assertEqual(session.get(IdentityRetirementOperation, "operation-123").state, "sql_pass_completed")
                self.assertIsNotNone(session.get(RetirementCheckpointReceipt, ("operation-123", prefix)))
                self.assertIsNotNone(session.get(IdentityRetirementSubject, {"site": "site", "owner_user_id": owner}).active_reference)


if __name__ == "__main__": unittest.main()
