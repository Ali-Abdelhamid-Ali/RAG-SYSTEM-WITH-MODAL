"""Connected inbox recovery with signed RAG and fake Frappe state."""
import unittest
from unittest.mock import patch
import test_frappe_worker_pipeline as pipeline


class InboxRecoveryTests(unittest.TestCase):
    setUp = pipeline.RealWorkerPipelineTest.setUp
    commit_jobs = pipeline.RealWorkerPipelineTest.commit_jobs
    run_next = pipeline.RealWorkerPipelineTest.run_next

    def stage_file(self):
        pipeline.jobs.deliver_job(self.reference); self.commit_jobs()
        self.run_next('eye_college.account_deletion_raven_fetch_job.fetch_manifest_job'); self.commit_jobs()
        self.assertEqual(self.run_next(pipeline.fetch.WORKER),'files_pending'); self.commit_jobs()
        self.run_next('eye_college.account_deletion_raven_file_intents.stage_raven_file_intents_job'); self.commit_jobs()
        path,kwargs=self.queued.pop(0); self.assertEqual(path,pipeline.intents.WORKER)
        kwargs.pop('enqueue_after_commit'); return kwargs['intent_reference']

    def test_file_and_root_rollback_then_restart(self):
        from eye_college.tests.test_account_deletion_raven_delete_pure import Row
        intent = self.stage_file()
        before_file={key:Row(value.copy()) for key,value in self.db.rows.items()}
        pipeline.file_worker.run_raven_file_intent_job(intent)
        self.assertFalse(self.path.exists())
        self.db.rows=before_file  # SQL rollback; actual bytes remain removed.
        pipeline.file_worker.run_raven_file_intent_job(intent)
        before_root={key:Row(value.copy()) for key,value in self.db.rows.items()}
        self.assertEqual(pipeline.apply.apply_manifest_job(self.reference),'file_paths_pending')
        for name in ('root','reply','system','q','a'):
            self.assertNotIn(('Raven Message',name),self.db.rows)
        self.db.rows=before_root; self.pending.clear()
        self.assertEqual(pipeline.apply.apply_manifest_job(self.reference),'file_paths_pending')
        self.assertEqual(pipeline.apply.apply_manifest_job(self.reference),'file_paths_pending')
        self.assertEqual(pipeline.final.finalize_raven_files_job(self.reference),self.reference)
        self.assertIn((pipeline.apply.COMPLETION,self.reference),self.db.rows)

    def test_new_system_or_changed_members_block_before_delete(self):
        from eye_college import account_deletion_raven_local_scope as scope
        from eye_college.tests.test_account_deletion_raven_delete_pure import Row
        intent=self.stage_file()
        pipeline.file_worker.run_raven_file_intent_job(intent)
        system=self.db.rows['Raven Message','system']
        original=system['json']; system['json']='{"event":"members_added","added_by":"other","members":["other"]}'
        with self.assertRaises(ValueError): pipeline.apply.apply_manifest_job(self.reference)
        self.assertIn(('Raven Message','root'),self.db.rows)
        system['json']=original
        with patch.object(scope,'_members',return_value=[self.owner,'third']):
            with self.assertRaises(ValueError): pipeline.apply.apply_manifest_job(self.reference)
        self.assertIn(('Raven Message','root'),self.db.rows)

    def test_foreign_dependent_stops_before_file_and_message_deletion(self):
        from eye_college.tests.test_account_deletion_raven_delete_pure import Row
        pipeline.jobs.deliver_job(self.reference); self.commit_jobs()
        self.run_next('eye_college.account_deletion_raven_fetch_job.fetch_manifest_job'); self.commit_jobs()
        self.db.rows['Raven Reminder','foreign'] = Row(name='foreign',message='root',
            owner='other',user='other',channel_id='dm')
        with self.assertRaisesRegex(ValueError,'dependent'): self.run_next(pipeline.fetch.WORKER)
        self.assertTrue(self.path.exists())
        self.assertIn(('Raven Message','root'),self.db.rows)
        self.assertIn(('Raven Reminder','foreign'),self.db.rows)
