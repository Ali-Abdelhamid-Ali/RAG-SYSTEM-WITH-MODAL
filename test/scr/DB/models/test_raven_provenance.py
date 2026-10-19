"""Mirrors bounded native identifier SQL types."""
from sqlalchemy.dialects import mysql

from scr.DB.models.raven_provenance import RAVEN_IDENTIFIER, RAVEN_PROVENANCE_KEY


def test_native_identifier_columns_are_binary_collated_on_mariadb() -> None:
    assert "utf8mb4_bin" in str(RAVEN_IDENTIFIER.compile(dialect=mysql.dialect()))
    assert "ascii_bin" in str(RAVEN_PROVENANCE_KEY.compile(dialect=mysql.dialect()))
