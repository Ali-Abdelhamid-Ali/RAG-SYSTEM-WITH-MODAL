"""MariaDB errors that mean "run the whole transaction again" (2026-11-10).

* 1213 ``ER_LOCK_DEADLOCK``: InnoDB chose this transaction as the deadlock
  victim and rolled it back (savepoints included);
* 1020 ``ER_CHECKREAD``: ``innodb_snapshot_isolation=ON`` (the default from
  MariaDB 11.6.2, production runs 11.8) refused a write to a row changed
  since this transaction's snapshot;
* 1205 ``ER_LOCK_WAIT_TIMEOUT``: a row lock was not granted in time.

MariaDB's documentation prescribes retrying the transaction for each.  The
dispatcher's repository calls and the native acceptance both use this one
definition.
"""
from __future__ import annotations

__all__ = ["TRANSIENT_DB_ERRNOS", "transient_db_errno"]

TRANSIENT_DB_ERRNOS = frozenset({1020, 1205, 1213})


def transient_db_errno(error: BaseException) -> int | None:
    """The first transient MariaDB error number in ``error``'s cause chain, else ``None``.

    A deadlock inside a SAVEPOINT surfaces as 1305 ("SAVEPOINT does not
    exist") with the 1213 in its context, so the whole chain is read.
    """

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        args = getattr(getattr(current, "orig", None), "args", None) or getattr(current, "args", None)
        if args and isinstance(args[0], int) and args[0] in TRANSIENT_DB_ERRNOS:
            return args[0]
        current = current.__cause__ or current.__context__
    return None
