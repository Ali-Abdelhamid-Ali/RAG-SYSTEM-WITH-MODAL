"""Explicit, add-only vendor checkpoint schema setup for the existing MariaDB.

Default mode is read-only verification. Deployment owns backup and may opt into
--apply after disposable-database validation. Never called from a request path.
"""
from __future__ import annotations
import argparse
import json
from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.stores.Orchestration.native_checkpoint import NativeMySQLCheckpoints


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Install/update only the pinned checkpointer's own tables")
    args = parser.parse_args()
    factory = create_session_factory(DatabaseSettings.from_environment())
    resources = NativeMySQLCheckpoints(factory)
    try:
        if args.apply:
            resources.setup()
        resources.check_ready()
        print(json.dumps({"langgraph_checkpoint_schema": "ready", "applied": args.apply}))
    finally:
        factory.kw["bind"].dispose()


if __name__ == "__main__":
    main()
