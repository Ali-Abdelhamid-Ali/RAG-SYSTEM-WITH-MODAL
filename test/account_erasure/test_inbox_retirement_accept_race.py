"""An inbox acceptance rejected after the fence sends no refusal notice."""
import asyncio
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from fastapi import HTTPException
from scr.integrations.frappe_rest.inbox import PollReport
from scr.integrations.frappe_rest.inbox_runtime import NativeJobInboxAcceptor
from scr.stores.access.retirement_operation import require_identity_writable, RetirementOperationConflict
import test_inbox_retirement_barrier as fixture


class AcceptorRaceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.InboxBarrierTests.asyncSetUp
    retire = fixture.InboxBarrierTests.retire

    async def test_fence_after_shared_lease_rejects_before_notice(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def accept(payload, request):
            entered.set(); await release.wait()
            try:
                with self.factory.begin() as session:
                    require_identity_writable(session,site='site',owner_user_id=self.owner,identity_epoch=self.epoch)
            except RetirementOperationConflict as error:
                raise HTTPException(status_code=409,detail='job_epoch_reconciliation_required') from error
            raise AssertionError('acceptance unexpectedly passed the fence')
        app = SimpleNamespace(state=SimpleNamespace(retirement_http_barrier=self.barrier))
        self.poller._acceptor = NativeJobInboxAcceptor(app)
        with patch('scr.integrations.frappe_rest.inbox_runtime.accept_native_job',accept):
            task=asyncio.create_task(self.poller._handle(self.row,PollReport()))
            await asyncio.wait_for(entered.wait(),2); self.retire()
            self.assertIsNone(self.barrier.acquire_retirement(reference='operation-123'))
            release.set(); await task
        self.assertEqual(self.publisher.calls,[])
        token=self.barrier.acquire_retirement(reference='operation-123'); self.assertIsNotNone(token); token.close()


if __name__ == '__main__': unittest.main()
