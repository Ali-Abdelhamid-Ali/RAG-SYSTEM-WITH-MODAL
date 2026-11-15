"""A writer that waited behind cleanup must recheck its fence before writing."""
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scr.stores.library.contracts import LibraryConflict
from scr.stores.library.semantic_scope_lock import semantic_version_lock
from scr.stores.library.worker import LibraryWorker


class SemanticFenceTests(unittest.TestCase):
    def test_writer_waiting_for_lock_checks_fence_again_before_prepare(self):
        with tempfile.TemporaryDirectory() as root:
            version = uuid4()
            first_check, allow = threading.Event(), {"live": True}
            prepared, failures = [], []
            class Lease:
                def __init__(self, *_args, **_kwargs): pass
                def __enter__(self): return self
                def __exit__(self, *_args): pass
                def renew_now(self):
                    if not allow["live"]: raise LibraryConflict("stale fence")
                    first_check.set()
            class Pipeline:
                def prepare(self, _context): prepared.append(True)
            worker = LibraryWorker(session_factory=None, pipeline=Pipeline(), originals=None,
                                   hybrid_qdrant=None, semantic_checkpoint_root=root)
            context = SimpleNamespace(job_id=uuid4(), lease_fence=1, version_id=version)
            def run():
                try: worker._run_index(context, trace_id="test")
                except Exception as error: failures.append(error)
            with patch("scr.stores.library.worker._LeaseHeartbeat", Lease):
                with semantic_version_lock(root, version):
                    thread = threading.Thread(target=run)
                    thread.start()
                    self.assertTrue(first_check.wait(3))
                    allow["live"] = False
                thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(prepared, [])
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], LibraryConflict)


if __name__ == "__main__": unittest.main()
