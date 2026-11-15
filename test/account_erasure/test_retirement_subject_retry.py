"""Subject insertion races retry the whole transaction, never the failed session."""
import asyncio
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scr.integrations.raven_job_service import _with_conflict_retry
from scr.stores.access.retirement_operation import RetirementSubjectRace
from scr.stores.library.core import is_transaction_race


class RetirementSubjectRetryTests(unittest.TestCase):
    def test_worker_retries_subject_creation_race(self):
        calls = []
        def invoke():
            calls.append(True)
            if len(calls) == 1: raise RetirementSubjectRace("retry")
            return "recovered"
        self.assertEqual(asyncio.run(_with_conflict_retry("claim_next_generation", invoke)), "recovered")
        self.assertEqual(len(calls), 2)
        self.assertTrue(is_transaction_race(RetirementSubjectRace("retry")))


if __name__ == "__main__": unittest.main()
