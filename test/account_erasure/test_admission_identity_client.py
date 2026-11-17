"""Admission checks use a separate bounded client without changing the shared one."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scr.integrations.frappe_rest.composition import RavenIntegration
from scr.integrations.frappe_rest.settings import FrappeRestSettings


class AdmissionIdentityClientTests(unittest.TestCase):
    def test_dedicated_client_is_no_retry_bounded_and_closed(self):
        settings = FrappeRestSettings(base_url="https://example.invalid", assistant_key_file=Path("/unused/a"),
            service_key_file=Path("/unused/s"), assistant_user="assistant", request_timeout_seconds=15,
            connect_timeout_seconds=5, max_retries=2)
        shared, admission = Mock(), Mock()
        integration = RavenIntegration(mode="rest", rest_settings=settings, rest_client=shared)
        with patch("scr.integrations.frappe_rest.composition.FrappeRestClient.from_settings", return_value=admission) as build:
            self.assertIs(integration.admission_identity_client(), admission)
            self.assertIs(integration.admission_identity_client(), admission)
            self.assertEqual(build.call_count, 1)
            bounded = build.call_args.args[0]
            self.assertEqual((bounded.request_timeout_seconds, bounded.connect_timeout_seconds, bounded.max_retries),
                             (3.0, 3.0, 0))
            self.assertEqual((settings.request_timeout_seconds, settings.connect_timeout_seconds, settings.max_retries),
                             (15, 5, 2))
            self.assertEqual(bounded.service_key_file, settings.service_key_file)
        integration.close()
        shared.close.assert_called_once()
        admission.close.assert_called_once()


if __name__ == "__main__": unittest.main()
