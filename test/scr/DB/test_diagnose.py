"""Mirrors the safe optional database diagnostic in ``scr/DB/diagnose.py``.

Renamed from ``scr/DB/test.py``: that name collided with pytest collection
(only ``pytest.ini``'s ``testpaths = test`` kept it from being collected, so
any broader invocation would have imported a production connection entry
point as a test module) and it described a diagnostic tool as a test.
"""
from __future__ import annotations

import scr.DB.diagnose as database_diagnostic


def test_diagnostic_checks_only_select_one_then_disposes(capsys, monkeypatch) -> None:
    calls: list[str] = []

    class Connection:
        def execute(self, statement):
            calls.append(str(statement))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Engine:
        disposed = False

        def connect(self):
            return Connection()

        def dispose(self):
            self.disposed = True

    engine = Engine()
    monkeypatch.setattr(database_diagnostic.DatabaseSettings, "from_environment", classmethod(lambda cls: object()))
    monkeypatch.setattr(database_diagnostic, "create_database_engine", lambda _settings: engine)

    assert database_diagnostic.main() == 0
    assert calls == ["SELECT 1"]
    assert engine.disposed is True
    assert capsys.readouterr().out == "Database connection diagnostic passed.\n"


def test_diagnostic_redacts_configuration_or_connection_values(capsys, monkeypatch) -> None:
    class SyntheticConnectionError(RuntimeError):
        pass

    monkeypatch.setattr(
        database_diagnostic.DatabaseSettings,
        "from_environment",
        classmethod(lambda cls: (_ for _ in ()).throw(SyntheticConnectionError("mysql://user:secret@host/db"))),
    )

    assert database_diagnostic.main() == 1
    output = capsys.readouterr().out
    assert output == "Database diagnostic failed: SyntheticConnectionError\n"
    assert "secret" not in output and "mysql" not in output
