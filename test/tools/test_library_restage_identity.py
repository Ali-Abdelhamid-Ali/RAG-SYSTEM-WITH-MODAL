"""Fail-closed identity preflight for private re-extraction."""
import pytest
import io
import json
from tools import library_restage_private as tool
from test.tools.test_library_restage_private import COURSE, EPOCH


def test_dry_run_never_constructs_frappe_or_writes(monkeypatch):
    from unittest.mock import Mock
    factory = Mock()
    integration = Mock(side_effect=AssertionError("unexpected Frappe"))
    monkeypatch.setattr(tool, "raven_integration_from_environment", integration)
    monkeypatch.setattr(tool, "count_pending", lambda _: 2)
    out = io.StringIO()
    assert tool.main([], stdout=out, session_factory=factory, originals=object()) == tool.EXIT_OK
    assert json.loads(out.getvalue())["pending"] == 2
    integration.assert_not_called()


def test_factory_owned_integration_closes_when_admission_unavailable(monkeypatch):
    from unittest.mock import Mock
    integration = Mock()
    integration.admission_identity_client.side_effect = RuntimeError("unavailable")
    monkeypatch.setattr(tool, "raven_integration_from_environment", lambda: integration)
    out = io.StringIO()
    assert tool.main(["--yes"], stdout=out, session_factory=object(), originals=object(), site="site") == tool.EXIT_FAILED
    integration.close.assert_called_once()

def test_identity_outage_never_copies_original(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from uuid import uuid4
    row = SimpleNamespace(id=uuid4(), active_version_id=uuid4(), owner_user_id="student", course_ref=COURSE,
                          owner_identity_epoch=EPOCH)
    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, _): return [row]
        def get(self, *_): return SimpleNamespace(original_relative_path="private/file", original_digest="a" * 64)
    originals = SimpleNamespace(copy_private_original=Mock())
    monkeypatch.setattr(tool, "count_pending", lambda _: 1)
    def unavailable(_): raise RuntimeError("unavailable")
    report = tool.restage_private_files(Session, originals, batch=1, site="raven.localhost", identity_resolver=unavailable)
    assert report.staged == [] and str(row.id) in report.failed
    originals.copy_private_original.assert_not_called()


def test_old_call_without_identity_refuses_before_copy(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from uuid import uuid4
    row = SimpleNamespace(id=uuid4(), active_version_id=uuid4(), owner_user_id="student", course_ref=COURSE)
    class Session:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, _): return [row]
        def get(self, *_): return SimpleNamespace(original_relative_path="private/file", original_digest="a" * 64)
    originals = SimpleNamespace(copy_private_original=Mock(side_effect=RuntimeError("copy attempted")))
    monkeypatch.setattr(tool, "count_pending", lambda _: 1)
    with pytest.raises((TypeError, ValueError)):
        tool.restage_private_files(Session, originals, batch=1)
    originals.copy_private_original.assert_not_called()
