"""Actual inbox notice and reconciler paths keep the identity flock through I/O."""
import asyncio
from datetime import datetime, timezone
from collections import OrderedDict
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.integrations.frappe_rest.inbox import (RavenInboxPoller, RavenInboxReconciler, InboxQuestion,
    InboxAcceptance, InboxUnavailable, OpenAnswerJob, PollReport, _SeenSet, _PendingFile)
from scr.integrations.frappe_rest.inbox_identity_barrier import InboxIdentityBarrier
from scr.integrations.frappe_rest.job_identity_epoch import AccountEpochEvidence
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier


class Publisher:
    def __init__(self): self.entered=asyncio.Event(); self.release=asyncio.Event(); self.calls=[]
    async def post_placeholder(self, **kwargs):
        self.calls.append('post'); self.entered.set(); await self.release.wait()
        return SimpleNamespace(message_id='reply',channel_id='channel')
    async def publish_final(self, **kwargs): self.calls.append('final')
    async def find_reply(self, **kwargs): return SimpleNamespace(message_id='reply',channel_id='channel')


class InboxBarrierTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine('sqlite:///'+self.tmp.name+'/db'); self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine,'connect')
        def collation(conn,_): conn.create_collation('utf8mb4_unicode_ci',lambda a,b:(a>b)-(a<b))
        for model in (IdentityRetirementSubject,IdentityRetirementOperation, RetirementCompletion): model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine,expire_on_commit=False)
        self.barrier = RetirementWorkerBarrier(self.tmp.name,self.factory)
        self.epoch = 'a'*64; self.owner = 'student@example.org'
        self.guard = InboxIdentityBarrier(barrier=self.barrier,identity_client=object(),site='site')
        self.identity = patch('scr.integrations.frappe_rest.inbox_identity_barrier.job_account_evidence',
            return_value=AccountEpochEvidence(self.epoch,datetime(2020,1,1,tzinfo=timezone.utc)))
        self.identity.start(); self.addCleanup(self.identity.stop)
        self.publisher = Publisher()
        self.poller = object.__new__(RavenInboxPoller)
        self.poller._identity_barrier=self.guard; self.poller._assistant='bot'; self.poller._zone=timezone.utc
        self.poller._publisher=self.publisher; self.poller._seen=_SeenSet(20)
        question=InboxQuestion(owner_user_id=self.owner,channel_id='channel',message_id='question',source_revision=0,question='hello')
        async def question_for(row, report): return question
        async def refused(question): return InboxAcceptance('skipped',reason='rate_limited',status=429,notice='limited')
        self.poller._question=question_for; self.poller._acceptor=SimpleNamespace(accept=refused)
        self.row={'owner':self.owner,'name':'question','channel_id':'channel','creation':'2025-01-01 00:00:00'}

    def retire(self):
        with self.factory.begin() as session:
            start_retirement(session,reference='operation-123',site='site',owner_user_id=self.owner,identity_epoch=self.epoch)

    async def test_notice_inflight_drains_and_late_notice_is_blocked(self):
        report=PollReport(); task=asyncio.create_task(self.poller._handle(self.row,report))
        await asyncio.wait_for(self.publisher.entered.wait(),2); self.retire()
        self.assertIsNone(self.barrier.acquire_retirement(reference='operation-123'))
        self.publisher.release.set(); await task
        self.assertEqual(self.publisher.calls,['post','final'])
        await self.poller._handle(dict(self.row,name='another'),PollReport())
        self.assertEqual(self.publisher.calls,['post','final'])
        token=self.barrier.acquire_retirement(reference='operation-123'); self.assertIsNotNone(token); token.close()

    async def test_cancellation_keeps_barrier_until_inflight_publish_returns(self):
        task=asyncio.create_task(self.poller._handle(self.row,PollReport()))
        await asyncio.wait_for(self.publisher.entered.wait(),2); self.retire(); task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done()); self.assertIsNone(self.barrier.acquire_retirement(reference='operation-123'))
        self.publisher.release.set()
        with self.assertRaises(asyncio.CancelledError): await task
        token=self.barrier.acquire_retirement(reference='operation-123'); self.assertIsNotNone(token); token.close()

    async def test_old_source_and_identity_outage_do_not_publish(self):
        await self.poller._handle(dict(self.row,creation='2019-01-01 00:00:00'),PollReport())
        self.assertEqual(self.publisher.calls,[])
        from scr.integrations.frappe_rest.errors import FrappeUnavailable
        with patch('scr.integrations.frappe_rest.inbox_identity_barrier.job_account_evidence',
                   side_effect=FrappeUnavailable('offline')):
            with self.assertRaises(InboxUnavailable): await self.poller._handle(self.row,PollReport())
        self.assertEqual(self.publisher.calls,[])

    async def test_pending_file_reply_stays_guarded_through_publish(self):
        async def state(**kwargs): return SimpleNamespace(status='ready')
        async def publish_final(**kwargs):
            self.publisher.calls.append('final'); self.publisher.entered.set(); await self.publisher.release.wait()
        self.publisher.publish_final = publish_final
        self.poller._file_intake = SimpleNamespace(state=state)
        self.poller._clock = lambda: datetime.now(timezone.utc)
        self.poller._settings = SimpleNamespace(file_max_age_seconds=3600,file_status_poll_seconds=1,seen_entries=20)
        pending = _PendingFile(message_id='file',owner=self.owner,channel_id='channel',parent_channel_id=None,
            file_url='/private/file',created_at=datetime.now(timezone.utc),
            reply=SimpleNamespace(message_id='reply',channel_id='channel'))
        self.poller._pending_files = OrderedDict([('file',pending)]); self.poller._finished_files = _SeenSet(20)
        task = asyncio.create_task(self.poller.check_pending_files(PollReport()))
        await asyncio.wait_for(self.publisher.entered.wait(),2); self.retire()
        self.assertIsNone(self.barrier.acquire_retirement(reference='operation-123'))
        self.publisher.release.set(); await task
        self.assertEqual(self.publisher.calls,['final'])
        token=self.barrier.acquire_retirement(reference='operation-123'); self.assertIsNotNone(token); token.close()

    async def test_reconciler_uses_saved_epoch_and_rejects_another_account(self):
        jobs_list = [OpenAnswerJob(job_id='one',owner_user_id=self.owner,channel_id='channel',question_message_id='q',
            source_revision=0,reply_key='key',state='pending',owner_identity_epoch=self.epoch)]
        jobs=SimpleNamespace(list_waiting_for_model=lambda **_: jobs_list, is_waiting_for_model=lambda **_: True)
        client=SimpleNamespace(settings=SimpleNamespace(placeholder_text='waiting'),get_message=lambda _: {'content':'waiting'})
        settings=SimpleNamespace(reconcile_batch_size=10,cold_start_text='warming')
        reconciler=RavenInboxReconciler(poller=self.poller,jobs=jobs,client=client,settings=settings)
        report=await reconciler.announce_model_waits()
        self.assertEqual(report.notices,1); self.assertEqual(self.publisher.calls,['final'])
        jobs_list[0] = OpenAnswerJob(job_id='two',owner_user_id=self.owner,channel_id='channel',question_message_id='q',
            source_revision=0,reply_key='key',state='pending',owner_identity_epoch='b'*64)
        report=await reconciler.announce_model_waits()
        self.assertEqual(report.notices,0); self.assertEqual(self.publisher.calls,['final'])

    async def test_reconciler_null_epoch_never_publishes(self):
        job=OpenAnswerJob(job_id='one',owner_user_id=self.owner,channel_id='channel',question_message_id='q',
                          source_revision=0,reply_key='key',state='pending',owner_identity_epoch=None)
        jobs=SimpleNamespace(list_waiting_for_model=lambda **_: [job])
        client=SimpleNamespace(settings=SimpleNamespace(placeholder_text='waiting'))
        settings=SimpleNamespace(reconcile_batch_size=10,cold_start_text='warming')
        reconciler=RavenInboxReconciler(poller=self.poller,jobs=jobs,client=client,settings=settings)
        report=await reconciler.announce_model_waits()
        self.assertEqual((report.waiting,report.notices),(1,0)); self.assertEqual(self.publisher.calls,[])


if __name__ == '__main__': unittest.main()
