"""The acceptance epoch is derived only from an exact enabled Frappe User."""
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scr.integrations.frappe_rest.job_identity_epoch import job_identity_epoch, job_account_evidence
from scr.stores.library.contracts import identity_epoch_digest


class _Client:
    def __init__(self, user):
        self.user = user
        self.settings = SimpleNamespace(zone=ZoneInfo("UTC"))
        self.calls = []
    def get_user(self, owner):
        self.calls.append(owner)
        return self.user


class FrappeJobEpochTests(unittest.TestCase):
    def test_epoch_uses_exact_creation_from_direct_user_read(self):
        owner = "student@example.com"
        client = _Client({"name": owner, "enabled": 1, "creation": "2026-10-05 12:34:56.123456"})
        self.assertEqual(job_identity_epoch(client, owner),
            identity_epoch_digest(owner_user_id=owner, created="2026-10-05 12:34:56.123456"))
        self.assertEqual(client.calls, [owner])

    def test_timezone_parsing_does_not_change_canonical_digest(self):
        owner, creation = "student@example.com", "2026-10-05 12:34:56.123456"
        client = _Client({"name": owner, "enabled": 1, "creation": creation})
        client.settings.zone = ZoneInfo("Africa/Cairo")
        evidence = job_account_evidence(client, owner)
        self.assertEqual(evidence.epoch, identity_epoch_digest(owner_user_id=owner, created=creation))
        expected = datetime.fromisoformat(creation).replace(tzinfo=ZoneInfo("Africa/Cairo")).astimezone(timezone.utc)
        self.assertEqual(evidence.created_at, expected)

    def test_refuses_disabled_missing_creation_and_wrong_identity(self):
        owner = "student@example.com"
        for doc in ({"name": owner, "enabled": 0, "creation": "2026-01-01"},
                    {"name": owner, "enabled": 1},
                    {"name": "other", "enabled": 1, "creation": "2026-01-01"}):
            with self.subTest(doc=doc), self.assertRaises(ValueError):
                job_identity_epoch(_Client(doc), owner)


if __name__ == "__main__":
    unittest.main()
