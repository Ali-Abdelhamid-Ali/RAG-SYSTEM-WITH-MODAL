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
``--batch`` (``RAVEN_LIBRARY_RESTAGE_BATCH``, default 20, 1..200) bounds one
run; run it again until it reports nothing left.  It is idempotent: a file
already staged under this key is never staged twice.

It acts as each file's owner (a maintenance actor built here, from the
database row, never from input), so the library's owner checks still apply.
Run it where the worker's environment is (``dc exec library-worker python -m
tools.library_restage_private``): it needs the database settings and
``RAVEN_LIBRARY_ORIGINAL_ROOT``.  Exit codes: 0 done; 2 refused or
misconfigured; 3 the database or the store failed.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from typing import TextIO
from uuid import UUID, uuid4

from sqlalchemy import and_, exists, select
from sqlalchemy.orm import Session, aliased

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.stores.library.contracts import LibraryActor, LibraryError
from scr.stores.library.core import LibraryRepository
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
) -> RestageReport:
    """Stage up to ``batch`` private files again (see the module docstring)."""

    low, high = RESTAGE_BATCH_RANGE
    if isinstance(batch, bool) or not isinstance(batch, int) or not low <= batch <= high:
        raise ValueError(f"{RESTAGE_BATCH_ENV} must be an integer {low}..{high}")
    report = RestageReport(pending=count_pending(session_factory))
    with session_factory() as session:
        rows = list(session.execute(_pending_statement(batch)))
        sources = {row.active_version_id: session.get(RagLibraryVersion, row.active_version_id) for row in rows}
        facts = {version_id: (version.original_relative_path, version.original_digest)
                 for version_id, version in sources.items() if version is not None}
    for row in rows:
        resource_id, source_version_id = row.id, row.active_version_id
        path, digest = facts.get(source_version_id, (None, None))
        # The maintenance actor is the file's owner, from this row only.
        actor = LibraryActor(row.owner_user_id, frozenset(), frozenset({row.course_ref}))
        version_id = uuid4()
        written: str | None = None
        try:
            if path is None or digest is None:
                raise LibraryError("the active version has no retained original")
            written, _copied = originals.copy_private_original(
                source_relative_path=path, expected_digest=digest, resource_id=resource_id, version_id=version_id,
            )
            request_digest = sha256(f"{RESTAGE_REVISION}|{source_version_id}".encode("utf-8")).hexdigest()
            with session_factory() as session, session.begin():
                repository = LibraryRepository(session)
                version = repository.stage_reextract_version(
                    actor=actor, resource_id=resource_id, source_version_id=source_version_id,
                    version_id=version_id, original_relative_path=written,
                    idempotency_key=RESTAGE_REVISION, request_digest=request_digest,
                )
                repository.accept_index_job(actor=actor, resource_id=resource_id, version_id=version.id)
                staged_here = version.id == version_id
            if not staged_here:
                originals.remove_uncommitted_original(relative_path=written, resource_id=resource_id, version_id=version_id)
            report.staged.append(str(resource_id))
        except (LibraryError, OSError, ValueError) as error:
            if written is not None:
                try:
                    originals.remove_uncommitted_original(
                        relative_path=written, resource_id=resource_id, version_id=version_id)
                except Exception:  # noqa: BLE001 - the original failure is what is reported
                    pass
            report.failed[str(resource_id)] = getattr(error, "code", type(error).__name__)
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
) -> int:
    arguments = _parser().parse_args(argv)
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
        report = restage_private_files(session_factory, originals, batch=batch)
    except Exception as error:  # noqa: BLE001 - one safe line, no row content
        print(json.dumps({"failed": type(error).__name__}), file=stdout)
        return EXIT_FAILED
    print(json.dumps(report.as_dict(), ensure_ascii=False), file=stdout)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
