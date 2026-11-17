"""Signed private-library actor admission holds the shared HTTP lease."""
import asyncio
from pathlib import Path
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi import Request
from fastapi.testclient import TestClient
from scr.integrations.library_api import resolve_library_actor
from scr.shared.service_auth import ServicePurpose
import test_retirement_http_barrier as fixture


class LibraryHttpBarrierTests(unittest.TestCase):
    setUp = fixture.HttpBarrierTests.setUp
    retire = fixture.HttpBarrierTests.retire

    def test_signed_actor_private_route_is_drained_and_late_request_refused(self):
        actor = SimpleNamespace(identity_epoch=self.epoch)
        resolved = SimpleNamespace(actor=actor)
        principal = SimpleNamespace(owner_user_id=self.owner)
        @self.app.get('/private-library')
        async def route(request: Request):
            await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
            self.entered.set(); await asyncio.to_thread(self.release.wait); return {'ok': True}
        client = TestClient(self.app); results = []
        with patch('scr.integrations.library_api.require_service_request', AsyncMock(return_value=principal)), \
             patch('scr.integrations.library_api.resolve_library_actor_for_owner', AsyncMock(return_value=resolved)):
            thread = threading.Thread(target=lambda: results.append(client.get('/private-library')))
            thread.start(); self.addCleanup(lambda: (self.release.set(), thread.join(2)))
            self.assertTrue(self.entered.wait(3)); self.retire()
            self.release.set(); thread.join(3)
            self.assertEqual(results[0].status_code, 200)
            self.assertEqual(client.get('/private-library').status_code, 503)


if __name__ == '__main__': unittest.main()
