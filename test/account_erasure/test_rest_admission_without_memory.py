"""REST account admission is independent of the optional memory feature."""
import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scr.integrations.frappe_rest.job_identity_epoch import compose_job_account_resolver
from scr.integrations.raven_job_service import RavenJobEpochReconciliation, RavenJobIdentityUnavailable
import test_job_epoch_service as fixtures


class _Client:
    settings = SimpleNamespace(zone=ZoneInfo("UTC"))
    def __init__(self):
        self.user = {"name": "student@example.com", "enabled": 1, "creation": "2020-01-01 00:00:00"}
    def get_user(self, _owner): return dict(self.user)


class RestAdmissionWithoutMemoryTests(unittest.TestCase):
    def test_enabled_disabled_and_recreated_account_when_memory_is_off(self):
        fixture = fixtures.ServiceReplayTests("runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        client = _Client()
        integration = SimpleNamespace(mode="rest", admission_identity_client=lambda: client)
        with patch.dict(os.environ, {"RAVEN_LANGGRAPH_MEMORY_ENABLED": "false"}):
            fixture.service._job_identity_epoch_resolver = compose_job_account_resolver(integration)
            first = fixture.accept()
            client.user["enabled"] = 0
            with self.assertRaises(RavenJobIdentityUnavailable): fixture.accept()
            client.user.update(enabled=1, creation="2099-01-01 00:00:00")
            with self.assertRaises(RavenJobEpochReconciliation): fixture.accept()
        with fixture.factory() as session:
            from scr.DB.models.rag_chat_job import RagChatJob
            self.assertIsNotNone(session.get(RagChatJob, first.job_id))

    def test_actual_composition_wires_rest_resolver_when_memory_is_off(self):
        from scr.integrations import raven_chat_app
        client = _Client()
        ports = SimpleNamespace(source_adapter=object(), client=object(), history_provider=object())
        integration = SimpleNamespace(mode="rest", native_ports=lambda **_kwargs: ports,
                                      admission_identity_client=lambda: client)
        state = SimpleNamespace(raven_chat_session_factory=lambda: None,
            chat_service=SimpleNamespace(_adapter=SimpleNamespace(site="site")),
            raven_chat_settings=SimpleNamespace(site="site"))
        app = SimpleNamespace(state=state)
        runtime = SimpleNamespace(global_queue_limit=10, owner_queue_limit=5,
                                  capacity=SimpleNamespace(accept_lock_wait_seconds=0))
        with patch.dict(os.environ, {"RAVEN_LANGGRAPH_MEMORY_ENABLED": "false"}), \
             patch.object(raven_chat_app, "raven_integration_for", return_value=integration), \
             patch.object(raven_chat_app.RavenJobRuntimeSettings, "from_environment", return_value=runtime), \
             patch.object(raven_chat_app, "RavenJobService", return_value=Mock()) as service, \
             patch.object(raven_chat_app, "RavenNativeJobLifecycle"), \
             patch.object(raven_chat_app, "NativeRavenReadFacade"):
            raven_chat_app.install_native_raven_job_lifecycle(app)
        resolver = service.call_args.kwargs["job_identity_epoch_resolver"]
        self.assertEqual(resolver("student@example.com").created_at.year, 2020)

    def test_unsupported_non_rest_does_not_fabricate_evidence(self):
        self.assertIsNone(compose_job_account_resolver(SimpleNamespace(mode="legacy_bridge")))


if __name__ == "__main__": unittest.main()
