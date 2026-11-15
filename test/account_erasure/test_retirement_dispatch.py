"""Retry active operation pages without one subject starving another."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from scr.stores.access.retirement_dispatch import run_retirement_page, run_retirement_loop
from scr.stores.access.retirement_operation import start_retirement
import test_retirement_operation as fixture


class DispatchTests(unittest.TestCase):
    setUp = fixture.RetirementOperationTests.setUp

    def test_active_pages_wrap_and_isolate_failure(self):
        with self.factory.begin() as session:
            for ref, owner in (('operation-a','a@example.invalid'),('operation-b','b@example.invalid'),
                               ('operation-c','c@example.invalid')):
                start_retirement(session, reference=ref, site='site', owner_user_id=owner, identity_epoch='a'*64)
        seen=[]
        def run(_, *, reference, **kwargs):
            seen.append(reference)
            if reference == 'operation-a': raise ValueError('must not leak')
            return SimpleNamespace(state='legacy_evidence_pending')
        with patch('scr.stores.access.retirement_dispatch.run_retirement_cleanup_batch',side_effect=run):
            first=run_retirement_page(self.factory, worker_arguments={}, page_size=2)
            second=run_retirement_page(self.factory, worker_arguments={}, after=first.next_after, page_size=2)
        self.assertEqual((first.processed,first.pending,first.failed,first.next_after),(2,1,1,'operation-b'))
        self.assertEqual((second.processed,second.pending,second.failed,second.next_after),(1,1,0,''))
        self.assertEqual(seen,['operation-a','operation-b','operation-c'])

    def test_loop_waits_and_retries_page_failure(self):
        class Stop:
            count=0
            def is_set(self): return self.count >= 2
            def wait(self,seconds): self.count += 1
        stop=Stop()
        with patch('scr.stores.access.retirement_dispatch.run_retirement_page',
                   side_effect=[RuntimeError('outage'),SimpleNamespace(next_after='')]) as run:
            run_retirement_loop(self.factory,worker_arguments={},stop_event=stop,poll_seconds=1)
        self.assertEqual(run.call_count,2)
        self.assertEqual(stop.count,2)
