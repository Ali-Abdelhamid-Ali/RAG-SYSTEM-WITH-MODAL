"""The retirement caller: confirmation gate, applied rules, and the audit log.

No autouse ``httpx.Client.send`` guard here: ``fastapi.testclient.TestClient``
is driven through that method.  Nothing in this file opens a socket --
``pytest.ini`` runs with ``--disable-socket``, the API is exercised in process
through the ASGI transport, and the database is an in-memory SQLite file.
"""

from __future__ import annotations

import json
import logging
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from scr.DB.alembic_ownership import CLEAR_REFERENCE, ACTIVE_IDENTITY_COLUMNS as IDENTITY_COLUMNS, PURGE_ROW, RETAIN_ROW
from scr.observability import configure_safe_namespace_logging
from scr.shared.service_auth import ServiceAuthSettings
from scr.stores.access.identity_retirement import (
    IDENTITY_RETIREMENT_PATH,
    RETIRED_STATE,
    RetirementConfirmation,
    RetirementNotConfirmed,
    apply_confirmed_identity_retirement,
    confirmation_from_api_payload,
    install_identity_retirement_route,
)
from scr.stores.access.identity_retirement import (
    logger as retirement_logger,
)

_RETIRED = "retired-student@example.invalid"
_KEPT = "other-student@example.invalid"
# A third identity in every *other* identity column of the same row, so one
# table's rules cannot be confused with another's: ``rag_library_resources``
# holds both a former ``CASCADE`` column and a former ``RESTRICT`` one, and a
# row whose every column named the same person would be deleted before the
# ``RESTRICT`` rule could be observed at all.  (``training_examples`` played
# this role until it was dropped in M8.2.)
_UNRELATED = "unrelated-student@example.invalid"
_REFERENCE = "ticket-2026-0041"
_ADMIN_TOKEN = "a" * 48


@pytest.fixture()
def session_factory():
    """A real SQLAlchemy session over the exact identity columns, in memory.

    ``StaticPool`` with one shared connection is required, not incidental: the
    route applies the purge in a worker thread, and SQLAlchemy's default
    in-memory SQLite pool would hand that thread a second, empty database.
    """

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    columns: dict[str, list[str]] = {}
    for table, column, _rule in IDENTITY_COLUMNS:
        columns.setdefault(table, []).append(column)
    with engine.begin() as connection:
        for table, names in columns.items():
            definition = ", ".join(f"{name} VARCHAR(140)" for name in names)
            connection.execute(
                text(
                    f"CREATE TABLE {table} "
                    f"(row_id INTEGER PRIMARY KEY, subject VARCHAR(300), {definition})"
                )
            )
            # One row per (identity column, identity) pair, so each former
            # foreign-key rule is observed on a row of its own.
            for column in names:
                for owner in (_RETIRED, _KEPT):
                    values = {name: _UNRELATED for name in names}
                    values[column] = owner
                    values["subject"] = f"{column}:{owner}"
                    placeholders = ", ".join(f":{name}" for name in ("subject", *names))
                    connection.execute(
                        text(
                            f"INSERT INTO {table} (subject, {', '.join(names)}) "
                            f"VALUES ({placeholders})"
                        ),
                        values,
                    )
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture()
def emitted_logs():
    """Capture what this module emits, whatever the application did to logging.

    Two pieces of global logging state have to be undone first, and both are
    real conditions this process can be in rather than test scaffolding:

    * ``caplog`` listens on the root logger, and the application's own
      ``configure_safe_namespace_logging("rag", "raven")`` sets
      ``propagate = False`` on the ``rag`` namespace, so a root-attached
      handler sees nothing from this module once the API lifespan has run.
    * ``alembic/env.py`` calls ``logging.config.fileConfig(...)``, which
      defaults to ``disable_existing_loggers=True`` and therefore sets
      ``disabled = True`` on every logger that already exists -- this one
      included.  Any migration run in the same interpreter silences the audit
      record permanently.  (See the hand-back in this task's report: one
      keyword in ``alembic/env.py`` fixes it, and that file is not ours.)

    Attaching directly to the module's logger, with both undone, is a closer
    reading of what actually reaches a log line than ``caplog`` gives.
    """

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture(level=logging.DEBUG)
    targets = [retirement_logger, logging.getLogger("rag"), logging.getLogger()]
    previous = [(target, target.level, target.disabled) for target in targets]
    for target in targets:
        target.addHandler(handler)
        target.setLevel(logging.DEBUG)
        target.disabled = False
    try:
        yield records
    finally:
        for target in targets:
            target.removeHandler(handler)
        for target, level, disabled in previous:
            target.setLevel(level)
            target.disabled = disabled


def _rendered(records: list[logging.LogRecord]) -> str:
    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    seen: set[int] = set()
    lines: list[str] = []
    for record in records:
        if id(record) in seen:
            continue
        seen.add(id(record))
        lines.append(formatter.format(record))
    return "\n".join(lines)


def _confirmation(**overrides: object) -> RetirementConfirmation:
    values: dict[str, object] = {
        "user_id": _RETIRED,
        "confirmation_reference": _REFERENCE,
        "confirmed_at": datetime.now(UTC),
    }
    values.update(overrides)
    return RetirementConfirmation(**values)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# The confirmation gate
# --------------------------------------------------------------------------


def test_a_retirement_must_be_stated_not_inferred() -> None:
    """Only an explicit ``"retired"`` state becomes a confirmation."""

    assert confirmation_from_api_payload(
        {"user_id": _RETIRED, "confirmation_reference": _REFERENCE, "state": RETIRED_STATE}
    ).user_id == _RETIRED


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "retired",
        True,
        [],
        {},
        # Absence of evidence is not evidence of retirement: a payload that
        # simply does not say the identity is retired is refused.
        {"user_id": _RETIRED, "confirmation_reference": _REFERENCE},
        {"user_id": _RETIRED, "confirmation_reference": _REFERENCE, "state": "missing"},
        {"user_id": _RETIRED, "confirmation_reference": _REFERENCE, "state": "disabled"},
        {"user_id": _RETIRED, "confirmation_reference": _REFERENCE, "state": "not_found"},
        {"user_id": _RETIRED, "confirmation_reference": _REFERENCE, "state": True},
        {"user_id": _RETIRED, "confirmation_reference": _REFERENCE, "state": None},
        {"user_id": None, "confirmation_reference": _REFERENCE, "state": RETIRED_STATE},
        {"user_id": _RETIRED, "confirmation_reference": None, "state": RETIRED_STATE},
    ],
)
def test_anything_short_of_a_stated_retirement_is_refused(payload: object) -> None:
    with pytest.raises(RetirementNotConfirmed):
        confirmation_from_api_payload(payload)


@pytest.mark.parametrize(
    "user_id",
    [
        "retired-student@example.invalid ",
        " retired-student@example.invalid",
        "retired student@example.invalid",
        "",
        "x" * 141,
    ],
)
def test_an_identity_with_surrounding_whitespace_cannot_be_retired(user_id: str) -> None:
    """A space is not a typo here; it selects a different set of rows.

    The stored identity column is ``utf8mb4_unicode_ci``, whose comparison
    ignores trailing spaces, so ``"student "`` and ``"student"`` are one
    identity to every index and ``WHERE`` clause and two different strings to
    Python.  A purge keyed by the wrong spelling would either delete nothing
    or -- worse -- match rows the operator did not mean to name.
    """

    with pytest.raises(RetirementNotConfirmed):
        _confirmation(user_id=user_id)


@pytest.mark.parametrize(
    "reference",
    [
        # The reference is the only subject that reaches a log line, so its
        # format is what keeps an identity out of the log.
        "retired-student@example.invalid",
        "ticket 41",
        "short",
        "",
        "ticket\n0041",
        "تذكرة-٤١",
        "t" * 65,
    ],
)
def test_a_confirmation_reference_that_could_carry_an_identity_is_refused(reference: str) -> None:
    with pytest.raises(RetirementNotConfirmed):
        _confirmation(confirmation_reference=reference)


def test_a_naive_confirmation_time_is_refused() -> None:
    with pytest.raises(RetirementNotConfirmed):
        _confirmation(confirmed_at=datetime.now())


def test_the_executor_refuses_a_subject_that_is_not_a_confirmation(session_factory) -> None:
    for candidate in (_RETIRED, {"user_id": _RETIRED}, None, True):
        with pytest.raises(RetirementNotConfirmed):
            apply_confirmed_identity_retirement(
                session_factory=session_factory, confirmation=candidate  # type: ignore[arg-type]
            )


# --------------------------------------------------------------------------
# The applied rules, and the report
# --------------------------------------------------------------------------


def _row(session_factory, table: str, column: str, owner: str) -> tuple[str | None] | None:
    """Return the one row planted for ``(column, owner)``, or ``None`` if purged."""

    with session_factory() as session:
        found = session.execute(
            text(f"SELECT {column} FROM {table} WHERE subject = :subject"),
            {"subject": f"{column}:{owner}"},
        ).all()
    assert len(found) <= 1
    return (found[0][0],) if found else None


def test_each_former_foreign_key_rule_is_reproduced_and_reported(session_factory) -> None:
    report = apply_confirmed_identity_retirement(
        session_factory=session_factory, confirmation=_confirmation()
    )

    for table, column, rule in IDENTITY_COLUMNS:
        retired_row = _row(session_factory, table, column, _RETIRED)
        kept_row = _row(session_factory, table, column, _KEPT)
        assert kept_row == (_KEPT,), f"{table}.{column} must not touch another identity"
        if rule == PURGE_ROW:
            assert retired_row is None, f"{table}.{column} should have purged the retired row"
            assert report[f"{table}.{column}"] == 1
        elif rule == CLEAR_REFERENCE:
            assert retired_row == (None,), f"{table}.{column} should have cleared the reference"
            assert report[f"{table}.{column}"] == 1
        else:
            assert rule == RETAIN_ROW
            # ``RESTRICT`` meant "this must never be lost": library provenance
            # and the audit trail.  The row stays, and is counted.
            assert retired_row == (_RETIRED,), f"{table}.{column} must retain the row"
            assert report[f"retained.{table}.{column}"] == 1
            assert f"{table}.{column}" not in report


def test_a_second_application_is_idempotent_and_still_reports_what_is_retained(
    session_factory,
) -> None:
    first = apply_confirmed_identity_retirement(
        session_factory=session_factory, confirmation=_confirmation()
    )
    second = apply_confirmed_identity_retirement(
        session_factory=session_factory, confirmation=_confirmation()
    )

    assert any(not key.startswith("retained.") for key in first)
    assert all(key.startswith("retained.") for key in second)
    assert second == {key: value for key, value in first.items() if key.startswith("retained.")}


def test_the_returned_mapping_is_logged_as_the_audit_record(session_factory, emitted_logs) -> None:
    report = apply_confirmed_identity_retirement(
        session_factory=session_factory, confirmation=_confirmation()
    )

    lines = [
        record.getMessage()
        for record in emitted_logs
        if "identity_retirement_applied" in record.getMessage()
    ]
    assert len(lines) >= 1
    assert f"confirmation={_REFERENCE}" in lines[0]
    logged = json.loads(lines[0].split("report=", 1)[1])
    assert logged == report
    # The deliberately retained rows are part of the record, not omitted.
    assert any(key.startswith("retained.") for key in logged)


def test_no_student_identifying_value_reaches_any_log_line(session_factory, emitted_logs) -> None:
    """The hardest property in this system: zero student data in logs."""

    apply_confirmed_identity_retirement(
        session_factory=session_factory, confirmation=_confirmation()
    )

    rendered = _rendered(emitted_logs)
    assert emitted_logs, "the audit line must actually have been emitted"
    for forbidden in (_RETIRED, _KEPT, _UNRELATED, "retired-student", "example.invalid", "@"):
        assert forbidden not in rendered
    # Nor through unformatted arguments, which a different handler would render.
    for record in emitted_logs:
        for argument in record.args if isinstance(record.args, tuple) else ():
            assert _RETIRED not in str(argument)


def test_the_audit_record_survives_the_applications_own_log_configuration(
    session_factory, emitted_logs
) -> None:
    """``configure_safe_namespace_logging`` detaches ``rag`` from the root.

    The audit line is the only record of what the retired identity cost us, so
    it must reach the namespace handler the application installs rather than
    depending on propagation to root.
    """

    configure_safe_namespace_logging("rag")
    assert logging.getLogger("rag").propagate is False

    apply_confirmed_identity_retirement(
        session_factory=session_factory, confirmation=_confirmation()
    )

    assert any(
        "identity_retirement_applied" in record.getMessage() for record in emitted_logs
    )


# --------------------------------------------------------------------------
# Through our API, and only through our API
# --------------------------------------------------------------------------


def _app(session_factory) -> FastAPI:
    app = FastAPI()
    app.state.raven_chat_session_factory = session_factory
    app.state.raven_chat_settings = SimpleNamespace(site="raven.localhost", service_token="b" * 48)
    app.state.raven_analytics_admin_settings = SimpleNamespace(token=_ADMIN_TOKEN)
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="development",
        environment="development",
        authority=None,
        keys=(),
        replay_redis_url=None,
    )
    install_identity_retirement_route(app)
    return app


def test_the_api_applies_a_confirmed_retirement_and_returns_the_report(session_factory) -> None:
    with TestClient(_app(session_factory)) as client:
        response = client.post(
            IDENTITY_RETIREMENT_PATH,
            json={
                "user_id": _RETIRED,
                "confirmation_reference": _REFERENCE,
                "state": RETIRED_STATE,
            },
            headers={"authorization": f"Bearer {_ADMIN_TOKEN}"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "applied"
    assert body["confirmation_reference"] == _REFERENCE
    assert body["report"]["rag_chat_jobs.owner_user_id"] == 1
    assert body["report"]["retained.rag_library_resources.created_by_user_id"] == 1
    assert _row(session_factory, "rag_chat_jobs", "owner_user_id", _RETIRED) is None
    assert _row(session_factory, "rag_chat_jobs", "owner_user_id", _KEPT) == (_KEPT,)


def test_an_unauthenticated_caller_retires_nothing(session_factory) -> None:
    with TestClient(_app(session_factory)) as client:
        response = client.post(
            IDENTITY_RETIREMENT_PATH,
            json={
                "user_id": _RETIRED,
                "confirmation_reference": _REFERENCE,
                "state": RETIRED_STATE,
            },
        )

    assert response.status_code == 401
    assert _row(session_factory, "rag_chat_jobs", "owner_user_id", _RETIRED) == (_RETIRED,)


@pytest.mark.parametrize(
    "payload",
    [
        {"user_id": _RETIRED, "confirmation_reference": _REFERENCE},
        {"user_id": _RETIRED, "confirmation_reference": _REFERENCE, "state": "disabled"},
        {"user_id": f"{_RETIRED} ", "confirmation_reference": _REFERENCE, "state": RETIRED_STATE},
        {"user_id": _RETIRED, "confirmation_reference": _RETIRED, "state": RETIRED_STATE},
    ],
)
def test_the_api_refuses_an_unconfirmed_retirement_without_echoing_the_identity(
    session_factory, payload: dict[str, object], emitted_logs
) -> None:
    with TestClient(_app(session_factory)) as client:
        response = client.post(
            IDENTITY_RETIREMENT_PATH,
            json=payload,
            headers={"authorization": f"Bearer {_ADMIN_TOKEN}"},
        )

    assert response.status_code == 400
    assert response.json() == {"detail": "invalid_retirement_confirmation"}
    assert _RETIRED not in response.text
    assert _RETIRED not in _rendered(emitted_logs)
    assert _row(session_factory, "rag_chat_jobs", "owner_user_id", _RETIRED) == (_RETIRED,)


def test_a_confirmation_is_a_value_object_not_a_mutable_request(session_factory) -> None:
    confirmation = _confirmation()

    with pytest.raises(FrozenInstanceError):
        confirmation.user_id = _KEPT  # type: ignore[misc]
    assert confirmation.confirmed_at < datetime.now(UTC) + timedelta(seconds=1)


def test_the_admin_bearer_is_read_only_outside_signed_mode_and_never_echoed(monkeypatch) -> None:
    """M8.2: the development bearer the analytics service used to install."""
    from scr.stores.access.identity_retirement import AdminBearerSettings, install_admin_bearer_settings

    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "signed")
    monkeypatch.setenv("RAVEN_ANALYTICS_ADMIN_TOKEN", _ADMIN_TOKEN)
    assert AdminBearerSettings.from_environment() is None
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "development")
    settings = AdminBearerSettings.from_environment()
    assert settings is not None and settings.token == _ADMIN_TOKEN
    assert _ADMIN_TOKEN not in repr(settings)
    app = FastAPI()
    install_admin_bearer_settings(app)
    assert app.state.raven_analytics_admin_settings == settings
    monkeypatch.setenv("RAVEN_ANALYTICS_ADMIN_TOKEN", "short")
    with pytest.raises(RuntimeError, match="invalid") as failure:
        AdminBearerSettings.from_environment()
    assert "short" not in str(failure.value)
    monkeypatch.delenv("RAVEN_ANALYTICS_ADMIN_TOKEN")
    assert AdminBearerSettings.from_environment() is None
