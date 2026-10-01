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


def test_validate_external_user_name_fails_closed_when_erp_table_or_key_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        external_user,
        "inspect",
        lambda connection: SimpleNamespace(has_table=lambda _name: False),
    )
    with pytest.raises(RuntimeError, match="tabUser is required"):
        external_user.validate_external_user_name(object())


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
