"""Exact project-scoped LangSmith cleanup with a fake transport only."""
import os
import tempfile
import unittest
from uuid import uuid4
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.trace_retirement_cleanup import TraceRetirementTarget, remove_verified_trace


class Client:
    def __init__(self, target):
        self.target = target; self.present = True; self.deleted = []; self.stale = False
        self.root = dict(id=target.root_id, session_id=target.project_id, parent_run_id=None,
            trace_id=target.root_id, extra={'metadata': {'job_id': str(target.job_id),
                                                        'student_pseudonym': target.student_pseudonym}})
        self.feedback = [{'id': uuid4(), 'run_id': target.root_id}]
    def list_runs(self, **kwargs): return [self.root] if self.present else []
    def list_feedback(self, **kwargs): return list(self.feedback)
    def delete_feedback(self, ident): self.feedback = [row for row in self.feedback if row['id'] != ident]
    def request_with_retries(self, method, path, **kwargs):
        self.deleted.append((method, path, kwargs))
        if not self.stale: self.present = False


class TraceCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.token = _Lock(os.open(self.tmp.name, os.O_RDONLY)); self.token.retirement_reference = 'operation-123'
        self.addCleanup(self.token.close)
        self.target = TraceRetirementTarget('operation-123', uuid4(), uuid4(), uuid4(), 'pseudonym')
        self.client = Client(self.target)
    def run_cleanup(self):
        return remove_verified_trace(self.client, target=self.target, barrier_token=self.token)
    def test_verified_tree_feedback_and_retry(self):
        self.assertEqual(self.run_cleanup(), 'removed')
        method, path, kwargs = self.client.deleted[0]
        self.assertEqual((method, path), ('POST', '/api/v1/runs/delete'))
        self.assertEqual(kwargs['request_kwargs']['json']['trace_ids'], [str(self.target.root_id)])
        self.assertEqual(self.run_cleanup(), 'absent')
        self.assertEqual(len(self.client.deleted), 1)
    def test_wrong_root_refuses_before_effect(self):
        self.client.root['extra']['metadata']['student_pseudonym'] = 'foreign'
        with self.assertRaises(RetirementOperationConflict): self.run_cleanup()
        self.assertEqual(self.client.deleted, []); self.assertEqual(len(self.client.feedback), 1)
    def test_stale_remote_removal_does_not_claim_success(self):
        self.client.stale = True
        with self.assertRaises(RetirementOperationConflict): self.run_cleanup()
        self.client.stale = False
        self.assertEqual(self.run_cleanup(), 'removed')
    def test_closed_lock_refused_before_query(self):
        self.token.close()
        with self.assertRaises(RetirementOperationConflict): self.run_cleanup()
        self.assertEqual(self.client.deleted, [])

    def test_fake_lease_and_subclass_cannot_authorize_provider_deletion(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from scr.shared.retirement_contract import RetirementLease
        client = Mock()
        fake = SimpleNamespace(fd=0, retirement_reference=self.target.reference, close=lambda: None)
        with self.assertRaises(RetirementOperationConflict):
            remove_verified_trace(client, target=self.target, barrier_token=fake)
        client.list_runs.assert_not_called()
        with self.assertRaises(TypeError):
            type('FakeLease', (RetirementLease,), {'close': lambda self: None})
        self.assertIs(_Lock, RetirementLease)
