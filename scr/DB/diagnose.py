"""Optional local database diagnostic; it never runs at import time."""

from __future__ import annotations

from sqlalchemy import text

from .config import DatabaseSettings
from .database import create_database_engine


def main() -> int:
    """Check the configured database with no URL literal or schema mutation."""

    try:
        engine = create_database_engine(DatabaseSettings.from_environment())
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:
        # Configuration and connection exceptions can embed URLs; keep this
        # command safe to paste into logs.
        print(f"Database diagnostic failed: {type(exc).__name__}")
        return 1
    finally:
        if "engine" in locals():
            engine.dispose()
    print("Database connection diagnostic passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
