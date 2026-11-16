"""Unclassified jobs must retain evidence until image coverage is resolved.

Candidate paths are synthetic, not proof of ownership or of a mobile upload.
SQLite, Raven and trace fixtures are local substitutes, not provider proof.
"""
import os
from pathlib import Path
from uuid import uuid4

from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, _key
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.stores.access.retirement_completion_contract import CompletionCommand
from scr.stores.access.retirement_completion_execute import execute_retirement_completion
from scr.stores.access.retirement_completion_ready import prepare_readiness_locked
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_tenant import RetirementTenantScope
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture


class UnclassifiedImageCompletionTest(SyntheticSQLFinalizerFixture):
    def _job_and_path(self):
        ident = uuid4()
        channel, message = 'synthetic-unclassified', 'synthetic-question'
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer',
                owner_user_id=self.owner, owner_identity_epoch=self.epoch, site='site',
                channel_id=channel, question_message_id=message))
        store = FileMobileImageStore(self.tmp.name, min_free_bytes=0, sweep_seconds=60)
        return ident, store._path(_key(channel, message, 0))

    def _attempt(self, ident):
        completed = False
        counts = None
        try:
            counts = self.run_final()
            with self.factory() as session:
                manifest = session.get(RetirementRavenManifest, ('operation-123', str(ident)))
                self.assertEqual(manifest.source_kind, 'unclassified')
            self.assertEqual(counts['unclassified_job_origin_count'], 1)
            body = dict(reference='operation-123', site='site', owner_user_id=self.owner, identity_epoch=self.epoch)
            ready = prepare_readiness_locked(self.factory, body, barrier_token=self.token, ports=create_erasure_ports())
            if ready.get('data_erasure_ready'):
                command = CompletionCommand(site='site', reference='operation-123', ready_digest=ready['ready_digest'],
                    college_completion_digest='d' * 64, retained_user_name='retired-' + 'c' * 32 + '@account.invalid')
                self.token.close()
                result = execute_retirement_completion(self.factory, command, request_body=command.wire_bytes(),
                    worker_barrier=self.barrier, tenant_scope=RetirementTenantScope(site='site'), ports=create_erasure_ports())
                completed = result.get('account_deletion_complete') is True
        except RetirementOperationConflict:
            pass  # A conservative refusal is an acceptable outcome for the unresolved case.
        with self.factory() as session:
            preserved = session.get(RagChatJob, ident) is not None
        return completed, preserved, counts

    def _unresolved(self, kind):
        ident, candidate = self._job_and_path()
        target = Path(self.tmp.name) / 'synthetic-target'
        if kind == 'symlink':
            target.write_bytes(b'synthetic-unknown-owner')
            candidate.symlink_to(target)
        else:
            candidate.write_bytes(b'synthetic-unknown-owner')
            if kind == 'expired':
                os.utime(candidate, (1, 1))
        completed, preserved, counts = self._attempt(ident)
        self.assertTrue(candidate.is_symlink() if kind == 'symlink' else candidate.is_file())
        self.assertEqual(candidate.read_bytes(), b'synthetic-unknown-owner')
        self.assertFalse(completed, f'unresolved {kind} allowed completion; counts={counts!r}, job_preserved={preserved}')
        self.assertTrue(preserved, 'unresolved job evidence was removed before coverage was established')

    def test_present_candidate_keeps_job_and_never_claims_completion(self):
        self._unresolved('present')

    def test_expired_candidate_keeps_job_and_never_claims_completion(self):
        self._unresolved('expired')

    def test_symlink_candidate_keeps_job_and_never_claims_completion(self):
        self._unresolved('symlink')

    def test_absent_candidate_allows_unclassified_raven_job(self):
        ident, candidate = self._job_and_path()
        self.assertFalse(candidate.exists())
        completed, preserved, counts = self._attempt(ident)
        self.assertTrue(completed, f'absent candidate blocked completion; counts={counts!r}')
        self.assertFalse(preserved)

    def test_retry_after_candidate_is_resolved_preserves_foreign_file(self):
        ident, candidate = self._job_and_path()
        candidate.write_bytes(b'unresolved')
        foreign = Path(self.tmp.name) / ('f' * 64)
        foreign.write_bytes(b'foreign')
        completed, preserved, _ = self._attempt(ident)
        self.assertFalse(completed)
        self.assertTrue(preserved)
        self.assertEqual(candidate.read_bytes(), b'unresolved')
        # Simulate a separate authorized resolution; the worker never deletes it.
        candidate.unlink()
        completed, preserved, _ = self._attempt(ident)
        self.assertTrue(completed)
        self.assertFalse(preserved)
        self.assertEqual(foreign.read_bytes(), b'foreign')
