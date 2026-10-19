"""Mirrors the read-only ERP user-key contract without querying user records."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import scr.DB.external_user as external_user


def test_standard_external_user_contract_accepts_only_frappe_name_shape() -> None:
    external_user.ensure_standard_user_name_contract(
        external_user.ExternalUserNameContract(length=140, collation="utf8mb4_unicode_ci")
    )
    with pytest.raises(RuntimeError, match="explicit ERP mapping"):
        external_user.ensure_standard_user_name_contract(
            external_user.ExternalUserNameContract(length=139, collation="utf8mb4_unicode_ci")
        )
    with pytest.raises(RuntimeError, match="explicit ERP mapping"):
        external_user.ensure_standard_user_name_contract(
            external_user.ExternalUserNameContract(length=140, collation="utf8mb4_bin")
        )


def test_validate_external_user_name_reads_schema_metadata_only(monkeypatch: pytest.MonkeyPatch) -> None:
    observed_sql: list[str] = []

    class Inspector:
        def has_table(self, name: str) -> bool:
            assert name == "tabUser"
            return True

    class Connection:
        def execute(self, statement):
            observed_sql.append(str(statement))
            return SimpleNamespace(one_or_none=lambda: (140, "utf8mb4_unicode_ci"))

    monkeypatch.setattr(external_user, "inspect", lambda connection: Inspector())
    external_user.validate_external_user_name(Connection())

    assert len(observed_sql) == 1
    assert "information_schema.COLUMNS" in observed_sql[0]
    assert "tabUser" in observed_sql[0]
    assert "SELECT name" not in observed_sql[0]


def test_validate_external_user_name_accepts_a_database_with_no_erp_schema_at_all() -> None:
    """The reversed deployment condition, at its narrowest point.

    This check used to raise ``tabUser is required``, and
    ``20260926_chat_history`` calls it before creating the first table -- which
    is literally what made a standalone database impossible.  Our schema has no
    foreign key into the ERP any more, so an absent ``tabUser`` is not an error
    to refuse; it is the normal case.  It must stay a *silent* return rather
    than a warning, because ``alembic upgrade head`` runs it on every fresh
    database.
    """

    import scr.DB.external_user as module

    observed: list[str] = []

    class Connection:
        def execute(self, statement):  # pragma: no cover - must never be reached
            observed.append(str(statement))
            raise AssertionError("no query may run when there is no ERP schema")

    original = module.inspect
    module.inspect = lambda connection: SimpleNamespace(has_table=lambda _name: False)
    try:
        assert module.validate_external_user_name(Connection()) is None
    finally:
        module.inspect = original
    assert observed == []


def test_validate_external_user_name_fails_closed_when_name_column_metadata_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        external_user,
        "inspect",
        lambda connection: SimpleNamespace(has_table=lambda _name: True),
    )

    class Connection:
        def execute(self, _statement):
            return SimpleNamespace(one_or_none=lambda: None)

    with pytest.raises(RuntimeError, match="tabUser.name"):
        external_user.validate_external_user_name(Connection())
