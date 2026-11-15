"""The actual inbox file path uses the same current-account evidence as HTTP."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo
import unittest
from scr.integrations.frappe_rest.inbox_runtime import LibraryInboxFileIntake
from scr.integrations.frappe_rest.job_identity_epoch import job_account_evidence


class IdentityClient:
    settings = SimpleNamespace(zone=ZoneInfo('UTC'))
    def __init__(self): self.lookups = []
    def get_user(self, owner):
        self.lookups.append(owner)
        return {'name': owner, 'enabled': 1, 'creation': '2025-01-01 00:00:00.000000'}


class InboxEpochTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2025, 1, 1, tzinfo=timezone.utc)
        self.client = IdentityClient()
        self.provider = SimpleNamespace(account_evidence=lambda owner: job_account_evidence(self.client, owner))
        self.app = SimpleNamespace(state=SimpleNamespace(rag_library_runtime=object(),
            retirement_http_configured=True, retirement_http_barrier=object(), account_epoch_evidence=self.provider))
        self.seed = AsyncMock(return_value=SimpleNamespace(selected=()))
        self.intake = LibraryInboxFileIntake(self.app)

    def course(self, when):
        return asyncio.run(self.intake.course(owner_user_id='student@example.org', channel_id='thread',
                            parent_channel_id='parent', message_created_at=when))

    def test_fresh_message_uses_current_epoch_and_stale_message_never_copies(self):
        with patch('scr.integrations.frappe_rest.inbox_runtime._seed_thread_courses', self.seed):
            self.assertEqual(self.course(self.now - timedelta(microseconds=1)).outcome, 'retry')
            self.seed.assert_not_awaited()
            self.assertEqual(self.course(self.now).outcome, 'none')
            self.assertEqual(self.seed.await_args.kwargs['identity_epoch'],
                             job_account_evidence(self.client, 'student@example.org').epoch)
            self.assertTrue(self.client.lookups)

    def test_missing_evidence_or_configured_barrier_never_copies(self):
        with patch('scr.integrations.frappe_rest.inbox_runtime._seed_thread_courses', self.seed):
            self.app.state.account_epoch_evidence = None
            self.assertEqual(self.course(self.now).outcome, 'retry')
            self.app.state.account_epoch_evidence = self.provider
            self.app.state.retirement_http_barrier = None
            self.assertEqual(self.course(self.now).outcome, 'retry')
            self.seed.assert_not_awaited()

    def test_missing_message_time_never_copies(self):
        with patch('scr.integrations.frappe_rest.inbox_runtime._seed_thread_courses', self.seed):
            self.assertEqual(self.course(None).outcome, 'retry')
            self.seed.assert_not_awaited()


    def test_acceptor_with_configured_missing_barrier_never_calls_native_acceptance(self):
        from scr.integrations.frappe_rest.inbox_runtime import NativeJobInboxAcceptor
        self.app.state.retirement_http_barrier = None
        question = SimpleNamespace(parent_channel_id='parent')
        with patch('scr.integrations.frappe_rest.inbox_runtime.accept_native_job', new_callable=AsyncMock) as accept:
            result = asyncio.run(NativeJobInboxAcceptor(self.app).accept(question))
        self.assertEqual((result.outcome, result.reason), ('retry', 'identity_unavailable'))
        accept.assert_not_awaited()


    def test_inbox_builder_refuses_missing_provider_before_constructing_client(self):
        from unittest.mock import Mock
        from scr.integrations.frappe_rest.inbox_runtime import build_raven_inbox
        self.app.state.raven_chat_settings = SimpleNamespace(site='site')
        self.app.state.raven_chat_session_factory = Mock()
        integration = SimpleNamespace(mode='rest', rest_client=Mock())
        for barrier, evidence in ((None, self.provider), (object(), None)):
            self.app.state.retirement_http_barrier = barrier
            self.app.state.account_epoch_evidence = evidence
            with self.assertRaisesRegex(RuntimeError, 'identity admission unavailable'):
                build_raven_inbox(self.app, integration=integration, settings=object())
        integration.rest_client.assert_not_called()


if __name__ == '__main__': unittest.main()
