"""``python -m tools.library_restage_private [--yes] [--batch N]`` -- re-extract students' files (B8).

The release of 2026-11-08 changes how a file is chunked and embedded (Arabic
sentence ends, the embedding context header, the page kind).  An LMS file
reaches the new chunks through the LMS sync's index revision; a student's own
private file has no LMS behind it, so this tool stages each one again from
its retained original:

* one new version per private file whose active version has no re-extraction
  under this release's key (``RESTAGE_REVISION``), with **no** extracted text
  and no manifest, so the worker extracts and chunks it from scratch;
* its original is copied to the new version's own path and the copy's digest
  is checked against the version row before anything is staged;
* an index job is queued (GPU: every file is embedded again).  When it
  completes, the private resource switches to it and the old version's
  vectors and original are cleaned up as for any replacement.

Without ``--yes`` it only counts what it would stage (no write, no GPU).
This dry run does not contact Frappe. ``--yes`` requires the existing REST
admission identity settings and ``RAVEN_CHAT_SITE`` to verify each current,
enabled owner's account. An unbound historical epoch (``NULL``) is refused;
this tool does not backfill it.

``--batch`` (``RAVEN_LIBRARY_RESTAGE_BATCH``, default 20, 1..200) bounds the
candidates examined, including failures. A failed candidate remains pending,
so retries may encounter the same batch until its refusal is resolved; check
the reported ``failed`` and ``pending_before`` values. A file already staged
under this key is never staged twice.

It acts as each file's owner (a maintenance actor built here, from the
database row, never from input), so the library's owner checks still apply.
Run it where the worker's environment is (``dc exec library-worker python -m
tools.library_restage_private``): it needs the database settings and
``RAVEN_LIBRARY_ORIGINAL_ROOT``. Exit codes: 0 report produced; 2 refused or
misconfigured; 3 the database or the store failed.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
import json
import os
from pathlib import Path
import sys
from typing import TextIO

from sqlalchemy import and_, exists, select
from sqlalchemy.orm import Session, aliased

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.integrations.frappe_rest.composition import raven_integration_from_environment
from scr.integrations.frappe_rest.job_identity_epoch import job_identity_epoch
from scr.stores.library.private_restage import restage_one
from scr.stores.library.storage import LibraryOriginalStore

RESTAGE_BATCH_ENV = "RAVEN_LIBRARY_RESTAGE_BATCH"
DEFAULT_RESTAGE_BATCH = 20
RESTAGE_BATCH_RANGE = (1, 200)
#: The idempotency key of this release's re-extraction; a later release that
#: needs another pass names a new one.
RESTAGE_REVISION = "restage-20261108"

EXIT_OK, EXIT_REFUSED, EXIT_FAILED = 0, 2, 3


def restage_batch_from_environment(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    raw = (env.get(RESTAGE_BATCH_ENV) or "").strip()
    low, high = RESTAGE_BATCH_RANGE
    try:
        value = int(raw) if raw else DEFAULT_RESTAGE_BATCH
    except ValueError:
        raise ValueError(f"{RESTAGE_BATCH_ENV} must be an integer {low}..{high}") from None
    if not low <= value <= high:
        raise ValueError(f"{RESTAGE_BATCH_ENV} must be an integer {low}..{high}")
    return value


@dataclass(slots=True)
class RestageReport:
    pending: int = 0
    staged: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {"pending_before": self.pending, "staged": len(self.staged), "failed": self.failed,
                "revision": RESTAGE_REVISION}


def _pending_statement(limit: int):
    restaged = aliased(RagLibraryVersion)
    return (
        select(RagLibraryResource.id, RagLibraryResource.owner_user_id, RagLibraryResource.course_ref,
               RagLibraryResource.owner_identity_epoch,
               RagLibraryResource.active_version_id)
        .where(
            RagLibraryResource.scope == "private",
            RagLibraryResource.publication_state == "private",
            RagLibraryResource.lms_source_key.is_(None),
            RagLibraryResource.active_version_id.is_not(None),
            ~exists().where(and_(restaged.resource_id == RagLibraryResource.id,
                                 restaged.idempotency_key == RESTAGE_REVISION)),
        )
        .order_by(RagLibraryResource.created_at, RagLibraryResource.id)
        .limit(limit)
    )


def count_pending(session_factory: Callable[[], Session]) -> int:
    with session_factory() as session:
        return len(list(session.execute(_pending_statement(1_000_000))))


def restage_private_files(
    session_factory: Callable[[], Session], originals: LibraryOriginalStore, *, batch: int,
    site: str, identity_resolver: Callable[[str], str],
) -> RestageReport:
    """Stage up to ``batch`` private files again (see the module docstring)."""

    low, high = RESTAGE_BATCH_RANGE
    if isinstance(batch, bool) or not isinstance(batch, int) or not low <= batch <= high:
        raise ValueError(f"{RESTAGE_BATCH_ENV} must be an integer {low}..{high}")
    if not isinstance(site, str) or not site.strip() or not callable(identity_resolver):
        raise ValueError("private restage identity is unavailable")
    report = RestageReport(pending=count_pending(session_factory))
    with session_factory() as session:
        rows = list(session.execute(_pending_statement(batch)))
        sources = {row.active_version_id: session.get(RagLibraryVersion, row.active_version_id) for row in rows}
        facts = {version_id: (version.original_relative_path, version.original_digest)
                 for version_id, version in sources.items() if version is not None}
    for row in rows:
        path, digest = facts.get(row.active_version_id, (None, None))
        try:
            if restage_one(session_factory, originals, row, path=path, digest=digest,
                           site=site, identity_resolver=identity_resolver, revision=RESTAGE_REVISION):
                report.staged.append(str(row.id))
        except Exception as error:  # noqa: BLE001 - no identity or content in the report
            report.failed[str(row.id)] = getattr(error, "code", type(error).__name__)
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tools.library_restage_private",
                                     description="Stage every student's private file again from its original (B8).")
    parser.add_argument("--yes", action="store_true", help="stage and queue the index jobs (GPU); without it only count")
    parser.add_argument("--batch", type=int, default=None, help=f"files per run (default ${RESTAGE_BATCH_ENV} or 20)")
    return parser


def main(
    argv: Sequence[str] | None = None, *, stdout: TextIO = sys.stdout,
    session_factory: Callable[[], Session] | None = None, originals: LibraryOriginalStore | None = None,
    site: str | None = None, identity_resolver: Callable[[str], str] | None = None,
) -> int:
    arguments = _parser().parse_args(argv)
    integration = None
    try:
        batch = arguments.batch if arguments.batch is not None else restage_batch_from_environment()
        if session_factory is None:
            session_factory = create_session_factory(DatabaseSettings.from_environment())
        if originals is None:
            root = os.getenv("RAVEN_LIBRARY_ORIGINAL_ROOT", "").strip()
            if not root or not Path(root).is_absolute() or not Path(root).is_dir():
                raise ValueError("RAVEN_LIBRARY_ORIGINAL_ROOT must name an existing absolute directory")
            originals = LibraryOriginalStore(Path(root))
    except ValueError as error:
        print(json.dumps({"refused": str(error)}), file=stdout)
        return EXIT_REFUSED
    try:
        if not arguments.yes:
            print(json.dumps({"dry_run": True, "pending": count_pending(session_factory), "batch": batch,
                              "revision": RESTAGE_REVISION}), file=stdout)
            return EXIT_OK
        if site is None:
            site = os.getenv("RAVEN_CHAT_SITE", "").strip()
        if identity_resolver is None:
            integration = raven_integration_from_environment()
            identity_resolver = partial(job_identity_epoch, integration.admission_identity_client())
        report = restage_private_files(session_factory, originals, batch=batch, site=site,
                                       identity_resolver=identity_resolver)
    except Exception as error:  # noqa: BLE001 - one safe line, no row content
        print(json.dumps({"failed": type(error).__name__}), file=stdout)
        return EXIT_FAILED
    finally:
        if integration is not None:
            integration.close()
    print(json.dumps(report.as_dict(), ensure_ascii=False), file=stdout)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
