"""An OS-exited worker releases its shared barrier without a timeout guess."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier

_CHILD = r'''
import sys, time
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
engine = create_engine("sqlite:///" + sys.argv[1])
@event.listens_for(engine, "connect")
def collation(connection, _record):
    connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
token = RetirementWorkerBarrier(sys.argv[2], sessionmaker(engine)).acquire_worker(site="site", owner_user_id="student@example.com", identity_epoch="a" * 64)
assert token is not None
print("ready", flush=True)
time.sleep(30)
'''


class WorkerBarrierProcessTests(unittest.TestCase):
    def test_process_death_releases_shared_barrier(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "db.sqlite")
            engine = create_engine("sqlite:///" + db)
            self.addCleanup(engine.dispose)
            @event.listens_for(engine, "connect")
            def collation(connection, _record):
                connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
            IdentityRetirementSubject.__table__.create(engine)
            IdentityRetirementOperation.__table__.create(engine)
            RetirementCompletion.__table__.create(engine)
            factory = sessionmaker(engine)
            barrier = RetirementWorkerBarrier(tmp, factory)
            env = dict(os.environ, PYTHONPATH=str(ROOT))
            child = subprocess.Popen([sys.executable, "-c", _CHILD, db, tmp], stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, env=env)
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                with factory.begin() as session:
                    start_retirement(session, reference="operation-123", site="site",
                                     owner_user_id="student@example.com", identity_epoch="a" * 64)
                self.assertIsNone(barrier.acquire_retirement(reference="operation-123"))
                child.terminate()
                child.wait(timeout=5)
                token = barrier.acquire_retirement(reference="operation-123")
                self.assertIsNotNone(token)
                token.close()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
                child.stdout.close()
                child.stderr.close()


if __name__ == "__main__": unittest.main()
