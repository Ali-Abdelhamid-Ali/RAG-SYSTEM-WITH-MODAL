"""Exact, native Raven identifiers used by the assistant-owned records.

The values are intentionally text, not UUID projections.  Raven owns their
meaning; the assistant only records an audited reference after a server-side
adapter has verified the source conversation and owner.
"""

from __future__ import annotations

from sqlalchemy import String
from sqlalchemy.dialects import mysql


# Native Frappe names are case-sensitive identifiers.  Keep their stored
# representation binary even though the ERP user key itself is case-insensitive.
RAVEN_IDENTIFIER = String(255).with_variant(
    mysql.VARCHAR(255, collation="utf8mb4_bin"), "mysql", "mariadb"
)
RAVEN_PROVENANCE_KEY = String(64).with_variant(
    mysql.VARCHAR(64, collation="ascii_bin"), "mysql", "mariadb"
)

