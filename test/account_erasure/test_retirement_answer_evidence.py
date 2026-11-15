"""Native evidence deletion follows exact job provenance and fails closed."""
from uuid import uuid4
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.shared.retirement_erasure_ports import RetirementBinding


def remove_attributed_answer_evidence(session, *, owner, site, epoch):
    binding = RetirementBinding(reference='test-reference', site=site, owner_user_id=owner, identity_epoch=epoch)
    ports = create_erasure_ports()
    return {'retrieval_results': ports.retrieval.remove_evidence(session, binding),
            'message_feedback': ports.conversation.remove_evidence(session, binding)}


class AnswerEvidenceTests(SQLFinalizerFixture):
    def seed(self, *, case='good', owner=None):
        owner = owner or self.owner
        job_id, retrieval_id, feedback_id = uuid4(), uuid4(), uuid4()
        with self.factory.begin() as s:
            s.add(RagChatJob(id=job_id, job_key=job_id.hex, kind='answer', owner_user_id=owner,
                owner_identity_epoch=None if case == 'null_epoch' else self.epoch, site='site', channel_id='channel',
                question_message_id='question', source_revision=1, raven_reply_message_id='reply'))
            s.add(RetrievalResult(id=retrieval_id, raven_owner_user_id=owner,
                raven_site='other' if case == 'site' else 'site', raven_channel_id='channel',
                raven_query_message_id='question', raven_source_revision=None if case == 'null_revision' else (0 if case == 'revision' else 1),
                raven_provenance_key=uuid4().hex, retrieval_request_id=uuid4(), provider='test',
                collection_name='test', chunk_id='chunk', selected_rank=1))
            s.add(MessageFeedback(id=feedback_id, raven_owner_user_id=owner, raven_site='site',
                raven_channel_id='channel', raven_message_id='reply', raven_provenance_key=uuid4().hex))
        return job_id, retrieval_id, feedback_id

    def test_attributed_rows_removed_and_other_owner_preserved(self):
        mine = self.seed(); other = self.seed(owner='two@example.invalid')
        counts = self.run_final()
        self.assertEqual((counts['retrieval_results'], counts['message_feedback'], counts['jobs']), (1,1,1))
        with self.factory() as s:
            for model, ident in zip((RagChatJob, RetrievalResult, MessageFeedback), mine): self.assertIsNone(s.get(model, ident))
            for model, ident in zip((RagChatJob, RetrievalResult, MessageFeedback), other): self.assertIsNotNone(s.get(model, ident))

    def test_bad_provenance_refuses_and_rolls_back(self):
        for case in ('null_revision', 'revision', 'null_epoch'):
            with self.subTest(case=case):
                job, retrieval, feedback = self.seed(case=case)
                with self.assertRaises(RetirementOperationConflict): self.run_final()
                with self.factory.begin() as s:
                    self.assertIsNotNone(s.get(RetrievalResult, retrieval)); self.assertIsNotNone(s.get(MessageFeedback, feedback))
                    self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))
                    s.delete(s.get(RetrievalResult, retrieval)); s.delete(s.get(MessageFeedback, feedback)); s.delete(s.get(RagChatJob, job))

    def test_matching_revisions_all_same_epoch_allowed_and_mixed_epoch_refused(self):
        job, retrieval, feedback = self.seed()
        other = uuid4()
        with self.factory.begin() as s:
            s.add(RagChatJob(id=other, job_key=other.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=self.epoch, site='site', channel_id='channel', question_message_id='another',
                raven_reply_message_id='reply'))
        with self.factory.begin() as s:
            s.get(RagChatJob, other).owner_identity_epoch = 'b'*64
        with self.assertRaises(RetirementOperationConflict):
            with self.factory.begin() as s:
                remove_attributed_answer_evidence(s, owner=self.owner, site='site', epoch=self.epoch)
        with self.factory.begin() as s:
            self.assertIsNotNone(s.get(RetrievalResult, retrieval))
            s.get(RagChatJob, other).owner_identity_epoch = self.epoch
        with self.factory.begin() as s:
            counts = remove_attributed_answer_evidence(s, owner=self.owner, site='site', epoch=self.epoch)
            self.assertEqual((counts['retrieval_results'], counts['message_feedback']), (1, 1))

    def test_201_matching_jobs_are_paginated_and_checked(self):
        _job, retrieval, feedback = self.seed()
        with self.factory.begin() as s:
            for _ in range(200):
                ident = uuid4()
                s.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                    owner_identity_epoch=self.epoch, site='site', channel_id='channel',
                    question_message_id=ident.hex, raven_reply_message_id='reply'))
        with self.factory.begin() as s:
            counts = remove_attributed_answer_evidence(s, owner=self.owner, site='site', epoch=self.epoch)
            self.assertEqual((counts['retrieval_results'], counts['message_feedback']), (1, 1))
        with self.factory() as s:
            self.assertIsNone(s.get(RetrievalResult, retrieval)); self.assertIsNone(s.get(MessageFeedback, feedback))

    def test_invalid_last_page_rolls_back_previous_evidence_batch(self):
        from uuid import UUID
        _job, retrieval, feedback = self.seed()
        with self.factory.begin() as s:
            for number in range(1, 202):
                ident = UUID(int=number)
                s.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                    owner_identity_epoch='b'*64 if number == 201 else self.epoch, site='site', channel_id='channel',
                    question_message_id=ident.hex, raven_reply_message_id='reply'))
        with self.assertRaises(RetirementOperationConflict):
            with self.factory.begin() as s:
                remove_attributed_answer_evidence(s, owner=self.owner, site='site', epoch=self.epoch)
        with self.factory() as s:
            self.assertIsNotNone(s.get(RetrievalResult, retrieval)); self.assertIsNotNone(s.get(MessageFeedback, feedback))

    def test_mixed_matching_epochs_refuse_feedback(self):
        job, retrieval, feedback = self.seed()
        with self.factory.begin() as s:
            other = uuid4()
            s.add(RagChatJob(id=other, job_key=other.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch='b'*64, site='site', channel_id='channel', question_message_id='another',
                raven_reply_message_id='reply'))
        with self.assertRaises(RetirementOperationConflict): self.run_final()
        with self.factory() as s:
            self.assertIsNotNone(s.get(MessageFeedback, feedback)); self.assertIsNotNone(s.get(RetrievalResult, retrieval))

    def test_other_site_evidence_is_preserved(self):
        job, retrieval, feedback = self.seed(case='site')
        self.run_final()
        with self.factory() as session:
            self.assertIsNotNone(session.get(RetrievalResult, retrieval))
            self.assertIsNone(session.get(MessageFeedback, feedback))
            self.assertIsNone(session.get(RagChatJob, job))

    def test_mixed_null_epoch_is_bound_before_evidence_cleanup(self):
        job, retrieval, feedback = self.seed()
        legacy = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=legacy, job_key=legacy.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=None, site='site', channel_id='channel', question_message_id='question',
                source_revision=1, raven_reply_message_id='reply'))
        self.run_final()
        with self.factory() as session:
            for model, ident in ((RagChatJob, job), (RagChatJob, legacy), (RetrievalResult, retrieval),
                                 (MessageFeedback, feedback)):
                self.assertIsNone(session.get(model, ident))
            self.assertIsNotNone(session.get(RetirementSQLReceipt, 'operation-123'))
