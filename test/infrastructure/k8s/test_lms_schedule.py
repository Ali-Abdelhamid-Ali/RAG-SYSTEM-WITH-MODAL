"""The metadata-only schedule shares the worker's own daily/busy guards."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

PATH = Path(__file__).resolve().parents[3] / "infrastructure/k8s/components/autoscaling/enqueue_lms.py"
spec = spec_from_file_location("k8s_lms_schedule", PATH)
schedule = module_from_spec(spec)
spec.loader.exec_module(schedule)


def test_disabled_sync_does_not_even_open_a_database_session():
    class Forbidden:
        def begin(self):
            raise AssertionError("disabled scheduler opened a database session")

    assert schedule.enqueue_if_due(Forbidden(), SimpleNamespace(enabled=False)) is False


def test_due_check_uses_one_transaction_and_the_existing_interval_guard():
    calls = []

    class Transaction:
        def __enter__(self):
            calls.append("begin")
            return "session"

        def __exit__(self, *args):
            calls.append("commit" if args[0] is None else "rollback")

    class Repository:
        def __init__(self, session):
            assert session == "session"

        def ensure_periodic_lms_sync(self, *, interval_seconds):
            calls.append(interval_seconds)
            return False  # existing full sync is running, or last one is recent

    factory = SimpleNamespace(begin=Transaction)
    assert schedule.enqueue_if_due(factory, SimpleNamespace(enabled=True, interval_seconds=86400), Repository) is False
    assert calls == ["begin", 86400, "commit"]


def test_scheduler_errors_do_not_disclose_exception_or_database_values(monkeypatch, capsys):
    def refused(*args, **kwargs):
        raise RuntimeError("private database failure details")

    monkeypatch.setattr(schedule, "runtime_configuration", refused)
    assert schedule.main() == 1
    assert capsys.readouterr().out == "lms_enqueue_failed\n"
