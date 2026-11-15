"""The signed jobs dependency drains in-flight owner-scoped HTTP work."""
import asyncio
from pathlib import Path
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi import Depends
from fastapi.testclient import TestClient
from scr.integrations.raven_chat_service import _require_mounted_bridge
import test_retirement_http_barrier as fixture


class JobsHttpBarrierTests(unittest.TestCase):
    setUp = fixture.HttpBarrierTests.setUp
    retire = fixture.HttpBarrierTests.retire

    def test_signed_jobs_dependency_drains_and_blocks_late_work(self):
        principal = SimpleNamespace(owner_user_id=self.owner)
        @self.app.get('/jobs')
        async def route(_principal=Depends(_require_mounted_bridge)):
            self.entered.set(); await asyncio.to_thread(self.release.wait); return {'ok':True}
        client = TestClient(self.app); results = []
        with patch('scr.integrations.raven_chat_service._mounted_settings', return_value=SimpleNamespace(site='site',service_token='x')), \
             patch('scr.integrations.raven_chat_service.require_service_request', AsyncMock(return_value=principal)):
            thread = threading.Thread(target=lambda: results.append(client.get('/jobs')))
            thread.start(); self.addCleanup(lambda: (self.release.set(), thread.join(2)))
            self.assertTrue(self.entered.wait(3)); self.retire()
            self.release.set(); thread.join(3)
            self.assertEqual(results[0].status_code, 200)
            self.assertEqual(client.get('/jobs').status_code, 503)


    def test_configured_missing_account_evidence_refuses_before_effect(self):
        principal = SimpleNamespace(owner_user_id=self.owner)
        self.app.state.retirement_http_configured = True
        self.app.state.account_epoch_evidence = None
        calls = []
        @self.app.get('/missing-evidence')
        async def route(_principal=Depends(_require_mounted_bridge)):
            calls.append(True)
            return {'ok': True}
        with patch('scr.integrations.raven_chat_service._mounted_settings', return_value=SimpleNamespace(site='site', service_token='x')), \
             patch('scr.integrations.raven_chat_service.require_service_request', AsyncMock(return_value=principal)):
            with TestClient(self.app) as client:
                self.assertEqual(client.get('/missing-evidence').status_code, 503)
        self.assertEqual(calls, [])


if __name__ == '__main__': unittest.main()
