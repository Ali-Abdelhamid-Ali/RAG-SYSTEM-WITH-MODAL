"""Native SQL finalizer/readiness/terminal coverage for unclassified image keys.

Raven acknowledgement, trace provider, College receipt and earlier cleanup
states are synthetic. This is not provider, College or whole-account acceptance.
The migrated schema fixture is explicitly guarded and disposable.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from uuid import uuid4

import pytest
from sqlalchemy.orm import sessionmaker

# Reuse the existing synthetic trace/ack fixture, without instantiating the SQLite fixture.
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'account_erasure'))
from retirement_sql_trace_fixture import record_synthetic_raven_receipt, synthetic_empty_trace_service

from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, _key
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.stores.access.retirement_completion_contract import CompletionCommand
from scr.stores.access.retirement_completion_execute import execute_retirement_completion
from scr.stores.access.retirement_completion_ready import prepare_readiness_locked
from scr.stores.access.retirement_operation import RetirementOperationConflict, start_retirement
from scr.stores.access.retirement_sql_finalizer import finalize_retirement_sql
from scr.stores.access.retirement_tenant import RetirementTenantScope
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData

pytestmark = pytest.mark.non_rag_mariadb


def test_unclassified_image_blocks_sql_then_retry_completes_without_touching_foreign(
    migrated_native_schema, tmp_path,
):
    factory = sessionmaker(migrated_native_schema, expire_on_commit=False)
    owner = 'synthetic.student@example.invalid'
    other = 'synthetic.reviewer@example.invalid'
    epoch, reference, site = 'a' * 64, 'operation-123', 'site'
    ident, foreign_id = uuid4(), uuid4()
    channel, message = 'raven-channel', 'raven-question'
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with factory.begin() as session:
        operation = start_retirement(session, reference=reference, site=site,
                                     owner_user_id=owner, identity_epoch=epoch)
        # Earlier cleanup stages are covered elsewhere; exercise the real SQL
        # boundary onward with explicit synthetic revocation/cache evidence.
        operation.state = 'known_checkpoints_swept'
        session.add(RetirementCacheDrain(reference=reference, revoked_at=now - timedelta(hours=3),
            started_at=now - timedelta(hours=2), not_before=now - timedelta(hours=2) + timedelta(seconds=3601)))
        for job_id, user, item_channel, item_message in (
            (ident, owner, channel, message), (foreign_id, other, 'foreign-channel', 'foreign-question'),
        ):
            session.add(RagChatJob(id=job_id, job_key=job_id.hex, kind='answer', site=site,
                owner_user_id=user, owner_identity_epoch=epoch, channel_id=item_channel,
                question_message_id=item_message))

    root = str(tmp_path)
    store = FileMobileImageStore(root, min_free_bytes=0, sweep_seconds=60)
    candidate = store._path(_key(channel, message, 0))
    foreign = store._path(_key('foreign-channel', 'foreign-question', 0))
    candidate.write_bytes(b'unresolved synthetic candidate')
    foreign.write_bytes(b'foreign synthetic data')
    barrier = RetirementWorkerBarrier(root, factory)
    token = barrier.acquire_retirement(reference=reference)
    assert token is not None
    ports = create_erasure_ports()
    try:
        record_synthetic_raven_receipt(factory, reference=reference, barrier_token=token)
        trace = synthetic_empty_trace_service(root)
        assert trace.run(factory, reference=reference, barrier_token=token,
                         job_data=RetirementJobData(), library_data=LibraryLifecycleData()) == 'trace_cleanup_completed'
        with factory() as session:
            manifest = session.get(RetirementRavenManifest, (reference, str(ident)))
            assert manifest.source_kind == 'unclassified'

        def final():
            return finalize_retirement_sql(factory, reference=reference, barrier_token=token,
                semantic_root=root, image_store=store, image_root=root, ports=ports)

        with pytest.raises(RetirementOperationConflict, match='image coverage unresolved'):
            final()
        with factory() as session:
            assert session.get(RagChatJob, ident) is not None
            assert session.get(RagChatJob, foreign_id) is not None
            assert session.get(RetirementSQLReceipt, reference) is None
            assert session.get(IdentityRetirementOperation, reference).state == 'known_checkpoints_swept'
        assert candidate.read_bytes() == b'unresolved synthetic candidate'
        assert foreign.read_bytes() == b'foreign synthetic data'

        # Simulate separate authorized resolution, not a worker ownership guess.
        candidate.unlink()
        counts = final()
        assert counts['unclassified_job_origin_count'] == 1
        assert counts['unclassified_image_keys_checked'] == MAX_QUESTION_IMAGES
        body = dict(reference=reference, site=site, owner_user_id=owner, identity_epoch=epoch)
        ready = prepare_readiness_locked(factory, body, barrier_token=token, ports=ports)
        assert ready['data_erasure_ready'] and not ready['account_deletion_complete']
        command = CompletionCommand(site=site, reference=reference, ready_digest=ready['ready_digest'],
            college_completion_digest='d' * 64, retained_user_name='retired-' + 'c' * 32 + '@account.invalid')
    finally:
        token.close()

    result = execute_retirement_completion(factory, command, request_body=command.wire_bytes(),
        worker_barrier=barrier, tenant_scope=RetirementTenantScope(site=site), ports=ports)
    assert result['account_deletion_complete'] is True
    with factory() as session:
        assert session.get(RagChatJob, ident) is None
        assert session.get(RagChatJob, foreign_id) is not None
    assert foreign.read_bytes() == b'foreign synthetic data'
