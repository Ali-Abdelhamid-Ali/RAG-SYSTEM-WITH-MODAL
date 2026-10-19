"""The MariaDB test baseline must never be mistaken for having run.

A suite that skips its only database-backed tests and still prints a green
summary is worse than having no such tests, because it looks like coverage.
These checks are the guard on that: they prove the harness in
`test/conftest.py` either runs the MariaDB set, visibly skips it, or refuses
the run outright -- and that it rejects a marked test which would assert
against no database at all.

Nothing here opens a socket, starts a container, reads a `.env` file, or
reaches any provider.  The two subprocess runs invoke this repository's own
pytest with the MariaDB configuration removed from the environment.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from test.conftest import (
    MARIADB_HARNESS_FIXTURES,
    MARIADB_MARKER,
    MARIADB_REQUIRED_ENV,
    pytest_collection_modifyitems,
)


ROOT = Path(__file__).resolve().parents[2]
# A marked test owned by this change, used only as a known-marked target for
# the two subprocess runs below.
TARGET = "test/scr/stores/library/test_core.py::test_sqlite_accepted_a_resource_owner_mariadb_rejects"


class _Marker:
    def __init__(self, name: str) -> None:
        self.name = name


class _Item:
    """The narrow slice of `pytest.Item` the collection hook actually uses."""

    def __init__(self, nodeid: str, *, marked: bool, fixturenames: tuple[str, ...]) -> None:
        self.nodeid = nodeid
        self.fixturenames = fixturenames
        self._markers = [_Marker(MARIADB_MARKER)] if marked else []
        self.added: list[object] = []

    def get_closest_marker(self, name: str):
        return next((marker for marker in self._markers if marker.name == name), None)

    def add_marker(self, marker) -> None:
        self.added.append(marker)
        self._markers.append(_Marker(getattr(marker, "name", "")))


class _Config:
    def __init__(self, configured: str | None) -> None:
        self._configured = configured
        self.stash: dict = {}

    def getoption(self, name: str):
        assert name == "--non-rag-mariadb-config"
        return self._configured


def _run(items: list[_Item], *, configured: str | None) -> _Config:
    config = _Config(configured)
    pytest_collection_modifyitems(session=None, config=config, items=items)
    return config


def test_a_marked_test_without_a_harness_fixture_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Such a test would execute with no database and report a pass."""

    monkeypatch.delenv(MARIADB_REQUIRED_ENV, raising=False)
    items = [_Item("test/fake.py::test_pretends", marked=True, fixturenames=("tmp_path",))]
    with pytest.raises(pytest.UsageError, match="assert against no"):
        _run(items, configured="/dev/null")


def test_a_harness_fixture_without_the_marker_is_marked_so_the_census_is_honest() -> None:
    """Otherwise `-m non_rag_mariadb` and the required-mode gate miss it."""

    for fixture in sorted(MARIADB_HARNESS_FIXTURES):
        item = _Item(f"test/fake.py::test_{fixture}", marked=False, fixturenames=(fixture,))
        config = _run([item], configured="/dev/null")
        assert item.get_closest_marker(MARIADB_MARKER) is not None
        assert config.stash  # it is counted in the census


def test_an_unconfigured_run_skips_every_marked_test_rather_than_running_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MARIADB_REQUIRED_ENV, raising=False)
    monkeypatch.delenv("NON_RAG_MARIADB_CONFIG", raising=False)
    item = _Item("test/fake.py::test_real", marked=True, fixturenames=("migrated_native_schema",))
    _run([item], configured=None)
    reasons = [getattr(marker, "kwargs", {}).get("reason", "") for marker in item.added]
    assert any("did NOT run" in reason for reason in reasons), reasons
    assert any("provision_non_rag_mariadb.py up" in reason for reason in reasons), reasons


def test_required_mode_refuses_an_unconfigured_run_instead_of_skipping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CI job that sets this can never go green while the set did not run."""

    monkeypatch.setenv(MARIADB_REQUIRED_ENV, "1")
    monkeypatch.delenv("NON_RAG_MARIADB_CONFIG", raising=False)
    item = _Item("test/fake.py::test_real", marked=True, fixturenames=("migrated_native_schema",))
    with pytest.raises(pytest.UsageError, match="refusing to report a run that skipped them"):
        _run([item], configured=None)


def _pytest(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"NON_RAG_MARIADB_CONFIG", "NON_RAG_MARIADB_CONFIRM", MARIADB_REQUIRED_ENV}
    }
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:randomly", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )


@pytest.mark.integration
def test_end_to_end_an_unconfigured_run_reports_a_skip_and_never_a_pass() -> None:
    """The real suite, really run, with the MariaDB configuration removed."""

    result = _pytest(TARGET, "-q")
    assert result.returncode == 0, result.stdout[-4000:]
    assert "1 skipped" in result.stdout, result.stdout[-4000:]
    assert "DID NOT RUN" in result.stdout, result.stdout[-4000:]
    assert "1 passed" not in result.stdout, result.stdout[-4000:]


@pytest.mark.integration
def test_end_to_end_required_mode_fails_the_run_it_cannot_honour() -> None:
    result = _pytest(TARGET, "-q", env_extra={MARIADB_REQUIRED_ENV: "1"})
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "refusing to report a run that skipped them" in combined, combined[-4000:]
