"""``python -m tools.library_backfill_identity_epoch [--yes]`` -- bind private files to their account (B10).

Every private file staged before release 2026-11-08 has no
``owner_identity_epoch``: it belongs to whoever holds its owner's user name.
This tool reads each such owner's ``User.creation`` from Frappe (the read-only
service account) and fills the epoch, once.

The risk is real: a wrong epoch hides a real student's files from them.  So:

* without ``--yes`` it writes nothing and prints, per owner, how many files it
  would bind and whether Frappe proved the account (never the user name or a
  file title: owners are numbered in the report);
* an owner Frappe does not know, or returns without a creation time, is left
  unbound (``NULL`` stays readable by the name) and reported;
* only ``NULL`` epochs are written (``... WHERE owner_identity_epoch IS
  NULL``), so a second run changes nothing.

Run it where the worker's environment is (``dc exec library-worker python -m
tools.library_backfill_identity_epoch``): it needs the database settings and
``FRAPPE_REST_*``.  Exit codes: 0 done; 2 refused or misconfigured; 3 the
database or Frappe failed.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import json
import sys
from typing import TextIO

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.DB.models.rag_library import RagLibraryResource
from scr.integrations.frappe_rest.composition import raven_integration_from_environment
from scr.integrations.frappe_rest.errors import FrappeNotFound
from scr.integrations.frappe_rest.identity import user_account_created
from scr.stores.library.contracts import identity_epoch_digest

EXIT_OK, EXIT_REFUSED, EXIT_FAILED = 0, 2, 3

#: ``owner_user_id -> epoch | None``; ``None`` when the account is not proven.
EpochSource = Callable[[str], "str | None"]


@dataclass(slots=True)
class BackfillReport:
    owners: list[dict[str, object]] = field(default_factory=list)
    bound_files: int = 0
    unproven_owners: int = 0
    applied: bool = False

    def as_dict(self) -> dict[str, object]:
        return {"applied": self.applied, "owners": self.owners, "bound_files": self.bound_files,
                "unproven_owners": self.unproven_owners}


def _unbound_owners(session: Session) -> list[tuple[str, int]]:
    rows = session.execute(
        select(RagLibraryResource.owner_user_id, func.count())
        .where(RagLibraryResource.scope == "private", RagLibraryResource.owner_identity_epoch.is_(None),
               RagLibraryResource.owner_user_id.is_not(None))
        .group_by(RagLibraryResource.owner_user_id)
        .order_by(RagLibraryResource.owner_user_id)
    )
    return [(str(owner), int(count)) for owner, count in rows]


def backfill_identity_epochs(
    session_factory: Callable[[], Session], epoch_of: EpochSource, *, apply: bool,
) -> BackfillReport:
    """Compute (and with ``apply`` write) the epoch of every unbound private file's owner."""

    report = BackfillReport(applied=apply)
    with session_factory() as session:
        owners = _unbound_owners(session)
    for number, (owner, count) in enumerate(owners, start=1):
        epoch = epoch_of(owner)
        report.owners.append({"owner": number, "files": count, "proven": epoch is not None})
        if epoch is None:
            report.unproven_owners += 1
            continue
        if apply:
            with session_factory() as session, session.begin():
                result = session.execute(
                    update(RagLibraryResource)
                    .where(RagLibraryResource.scope == "private", RagLibraryResource.owner_user_id == owner,
                           RagLibraryResource.owner_identity_epoch.is_(None))
                    .values(owner_identity_epoch=epoch)
                )
                report.bound_files += int(result.rowcount or 0)
        else:
            report.bound_files += count
    return report


def _frappe_epoch_source() -> EpochSource:  # pragma: no cover - needs a live Frappe
    client = raven_integration_from_environment().rest_client()

    def epoch_of(owner: str) -> str | None:
        try:
            document = client.get_user(owner)
        except FrappeNotFound:
            return None
        if document.get("name") != owner:
            return None
        created = user_account_created(document.get("creation"))
        return None if created is None else identity_epoch_digest(owner_user_id=owner, created=created)

    return epoch_of


def main(
    argv: Sequence[str] | None = None, *, stdout: TextIO = sys.stdout,
    session_factory: Callable[[], Session] | None = None, epoch_of: EpochSource | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.library_backfill_identity_epoch",
                                     description="Bind every unbound private file to its owner's account (B10).")
    parser.add_argument("--yes", action="store_true", help="write the epochs; without it only print the difference")
    arguments = parser.parse_args(argv)
    try:
        if session_factory is None:
            session_factory = create_session_factory(DatabaseSettings.from_environment())
        if epoch_of is None:
            epoch_of = _frappe_epoch_source()
    except (ValueError, RuntimeError) as error:
        print(json.dumps({"refused": type(error).__name__}), file=stdout)
        return EXIT_REFUSED
    try:
        report = backfill_identity_epochs(session_factory, epoch_of, apply=arguments.yes)
    except Exception as error:  # noqa: BLE001 - one safe line, no identity
        print(json.dumps({"failed": type(error).__name__}), file=stdout)
        return EXIT_FAILED
    print(json.dumps(report.as_dict()), file=stdout)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
