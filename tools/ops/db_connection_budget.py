"""Whether the configured database pools can exceed MariaDB's connection limit.

Plan 2026-11-11 wave 3.1.  Every process holds at most ``pool + overflow``
connections per engine; the API opens more than one engine per worker (the
application's and the Raven chat app's, ``--api-engines``).  The worst case of
every replica and worker together must stay below ``--max-connections`` with a
safety margin, or a burst gets "Too many connections" from ``mariadb-rag``.

Run it on the server with the production values (it reads only the ``RAG_*``
names compose reads, never a secret)::

    set -a; . /opt/rag-assistant/config/.env.production; set +a
    python -m tools.ops.db_connection_budget

Exit 0: within budget; 1: over budget (the report says by how much).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from typing import Mapping

__all__ = ["ConnectionBudget", "budget_from_environment", "main"]

#: Compose defaults (infrastructure/production/compose.yml) and the run-mode
#: pool defaults (scr/DB/config.py) for the processes compose does not size.
_DEFAULTS = {
    "RAG_API_WORKERS": 1, "RAG_API_DB_POOL_SIZE": 10, "RAG_API_DB_MAX_OVERFLOW": 30,
    "RAG_DISPATCHER_REPLICAS": 1, "RAG_DISPATCHER_DB_POOL_SIZE": 20, "RAG_DISPATCHER_DB_MAX_OVERFLOW": 20,
    "RAG_MARIADB_MAX_CONNECTIONS": 200,
}
#: raven-inbox runs in API mode (5 + 10); the library worker holds one.
_INBOX_CONNECTIONS = 15
_LIBRARY_WORKER_CONNECTIONS = 1
#: Room for migrate, backups, an operator's client and MariaDB's own threads.
DEFAULT_MARGIN = 0.9


@dataclass(frozen=True)
class ConnectionBudget:
    api: int
    dispatcher: int
    inbox: int
    library_worker: int
    max_connections: int
    margin: float

    @property
    def worst_case(self) -> int:
        return self.api + self.dispatcher + self.inbox + self.library_worker

    @property
    def allowed(self) -> int:
        return int(self.max_connections * self.margin)

    @property
    def within(self) -> bool:
        return self.worst_case <= self.allowed


def _int(env: Mapping[str, str], name: str) -> int:
    raw = (env.get(name) or "").strip()
    value = int(raw) if raw else int(_DEFAULTS[name])
    if value < 0:
        raise ValueError(f"{name} must not be negative")
    return value


def budget_from_environment(env: Mapping[str, str], *, api_engines: int = 2,
                            margin: float = DEFAULT_MARGIN) -> ConnectionBudget:
    if api_engines < 1 or not 0 < margin <= 1:
        raise ValueError("api_engines must be >= 1 and margin within (0, 1]")
    api = _int(env, "RAG_API_WORKERS") * api_engines * (
        _int(env, "RAG_API_DB_POOL_SIZE") + _int(env, "RAG_API_DB_MAX_OVERFLOW"))
    dispatcher = _int(env, "RAG_DISPATCHER_REPLICAS") * (
        _int(env, "RAG_DISPATCHER_DB_POOL_SIZE") + _int(env, "RAG_DISPATCHER_DB_MAX_OVERFLOW"))
    return ConnectionBudget(api=api, dispatcher=dispatcher, inbox=_INBOX_CONNECTIONS,
                            library_worker=_LIBRARY_WORKER_CONNECTIONS,
                            max_connections=_int(env, "RAG_MARIADB_MAX_CONNECTIONS"), margin=margin)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api-engines", type=int, default=2)
    parser.add_argument("--margin", type=float, default=DEFAULT_MARGIN)
    args = parser.parse_args(argv)
    budget = budget_from_environment(os.environ, api_engines=args.api_engines, margin=args.margin)
    print(json.dumps({**budget.__dict__, "worst_case": budget.worst_case, "allowed": budget.allowed,
                      "within": budget.within}, sort_keys=True))
    return 0 if budget.within else 1


if __name__ == "__main__":
    sys.exit(main())
