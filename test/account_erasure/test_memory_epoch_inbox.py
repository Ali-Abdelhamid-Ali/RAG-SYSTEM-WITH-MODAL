"""An inbox file's real creation time gates course-state inheritance."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scr.integrations.frappe_rest.inbox_runtime import LibraryInboxFileIntake
from scr.integrations.frappe_rest.job_identity_epoch import AccountEpochEvidence


class InboxEpochTests(unittest.TestCase):
    def test_current_message_seeds_v2_but_older_message_never_copies(self):
        now = datetime(2025,1,1,tzinfo=timezone.utc)
        app = SimpleNamespace(state=SimpleNamespace(rag_library_runtime=object(), retirement_http_barrier=object()))
        integration = SimpleNamespace(admission_identity_client=lambda: object())
        seed = AsyncMock(return_value=SimpleNamespace(selected=()))
        intake = LibraryInboxFileIntake(app)
        async def course(when):
            return await intake.course(owner_user_id='student@example.org', channel_id='thread',
                                       parent_channel_id='parent', message_created_at=when)
        with patch('scr.integrations.frappe_rest.memory_epoch_evidence.raven_integration_for', return_value=integration), \
             patch('scr.integrations.frappe_rest.memory_epoch_evidence.job_account_evidence',
                   return_value=AccountEpochEvidence('a'*64, now)), \
             patch('scr.integrations.frappe_rest.inbox_runtime._seed_thread_courses', seed):
            self.assertEqual(asyncio.run(course(now - timedelta(microseconds=1))).outcome, 'retry')
            seed.assert_not_awaited()
            self.assertEqual(asyncio.run(course(now)).outcome, 'none')
            self.assertEqual(seed.await_args.kwargs['identity_epoch'], 'a'*64)


if __name__ == '__main__': unittest.main()
