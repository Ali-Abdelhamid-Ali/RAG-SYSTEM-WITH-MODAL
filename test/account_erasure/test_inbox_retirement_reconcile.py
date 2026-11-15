"""The actual inbox reconciler keeps the same shared identity lease."""
import asyncio
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scr.integrations.frappe_rest.inbox import OpenAnswerJob, PollReport, RavenInboxReconciler
import test_inbox_retirement_barrier as fixture


class ReconcileBarrierTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.InboxBarrierTests.asyncSetUp
    retire = fixture.InboxBarrierTests.retire

    async def test_placeholder_reconcile_is_drained_before_retirement(self):
        job = OpenAnswerJob(job_id='job',owner_user_id=self.owner,channel_id='channel',question_message_id='q',
                            source_revision=0,reply_key='key',state='pending',owner_identity_epoch=self.epoch)
        async def rescan(**kwargs): return PollReport()
        async def placeholder(**kwargs):
            self.publisher.calls.append('placeholder'); self.publisher.entered.set(); await self.publisher.release.wait()
            return True
        self.poller.rescan=rescan; self.poller.post_placeholder=placeholder
        jobs=SimpleNamespace(list_open=lambda **_: [job],list_silent_failures=lambda **_: [])
        client=SimpleNamespace(get_message=lambda _: {'name':'q'},settings=SimpleNamespace(placeholder_text='waiting'))
        settings=SimpleNamespace(reconcile_lookback_seconds=60,reconcile_grace_seconds=1,
                                 reconcile_batch_size=10,cold_start_text='warming',superseded_text='stopped')
        reconciler=RavenInboxReconciler(poller=self.poller,jobs=jobs,client=client,settings=settings)
        task=asyncio.create_task(reconciler.reconcile_once())
        await asyncio.wait_for(self.publisher.entered.wait(),2); self.retire()
        self.assertIsNone(self.barrier.acquire_retirement(reference='operation-123'))
        self.publisher.release.set(); report=await task
        self.assertEqual(report.placeholders,1)
        report=await reconciler.reconcile_once()
        self.assertEqual(report.placeholders,0); self.assertEqual(self.publisher.calls,['placeholder'])
        token=self.barrier.acquire_retirement(reference='operation-123'); self.assertIsNotNone(token); token.close()


if __name__ == '__main__': unittest.main()
