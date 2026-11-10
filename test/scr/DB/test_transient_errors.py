"""Transient MariaDB errors are found anywhere in an exception's cause chain (2026-11-10)."""
from __future__ import annotations

from types import SimpleNamespace

from scr.DB.transient_errors import TRANSIENT_DB_ERRNOS, transient_db_errno


def _driver_error(code: int) -> Exception:
    error = Exception("driver")
    error.orig = SimpleNamespace(args=(code, "message"))  # type: ignore[attr-defined]
    return error


def test_the_three_transient_numbers() -> None:
    assert TRANSIENT_DB_ERRNOS == {1020, 1205, 1213}
    for code in (1020, 1205, 1213):
        assert transient_db_errno(_driver_error(code)) == code


def test_a_deadlock_behind_a_lost_savepoint_is_found() -> None:
    # MariaDB rolls the deadlock victim back with its savepoint, so the
    # surfaced error is 1305 ("SAVEPOINT does not exist") with the 1213 behind it.
    deadlock = _driver_error(1213)
    try:
        try:
            raise deadlock
        except Exception:
            raise _driver_error(1305)
    except Exception as surfaced:
        assert transient_db_errno(surfaced) == 1213


def test_other_errors_are_not_transient() -> None:
    assert transient_db_errno(_driver_error(1062)) is None
    assert transient_db_errno(ValueError("x")) is None
