"""``--target library-local``: stage into OUR public library in process, as a named system actor.

Used inside the production ``api`` container when no Frappe account holds the
library ``Moderator`` role (release 2026-11-08). It calls the same service the
moderator routes call (``LibraryApiService.stage_file`` with ``course_ref`` /
``chapter_ref`` / ``lesson_ref``, then ``approve_public_version``), so every
placement and lesson check of an admin upload still applies; only the HTTP
signature and the Frappe role lookup are skipped. The actor is
``CONTENT_IMPORT_ACTOR``, a system moderator like the LMS sync's own
``lms-sync``: it grants nothing to any student and is recorded as the creator
and approver of every resource it stages, so ``remove`` finds them again.
The manual-upload gate guards the HTTP routes only; this operator path does
not open it.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.integrations.library_access import IsolatedLibraryRuntime
from scr.integrations.library_api import LibraryApiService
from scr.stores.library.contracts import LibraryActor
from scr.stores.library.storage import LibraryOriginalStore
from tools.lms_content.frappe_upload import ContentUploadError

__all__ = ["CONTENT_IMPORT_ACTOR", "LocalLibraryClient"]

#: The system actor of this tool (never a person's account).
CONTENT_IMPORT_ACTOR = "content-import"


class LocalLibraryClient:
    """The ``LibraryAdminClient`` interface, served in process by ``LibraryApiService``."""

    def __init__(self, *, course_refs: frozenset[str], environ: Mapping[str, str] | None = None) -> None:
        env = os.environ if environ is None else environ
        root = (env.get("RAVEN_LIBRARY_ORIGINAL_ROOT") or "").strip()
        if not root or not Path(root).is_absolute() or not Path(root).is_dir():
            raise ValueError("--target library-local needs RAVEN_LIBRARY_ORIGINAL_ROOT (run it in the api container)")
        session_factory = create_session_factory(DatabaseSettings.from_environment())
        runtime = IsolatedLibraryRuntime(
            session_factory=session_factory, identity_resolver=None, original_store=LibraryOriginalStore(Path(root)),
        )
        self._service = LibraryApiService(runtime)
        self._actor = LibraryActor(
            owner_user_id=CONTENT_IMPORT_ACTOR, roles=frozenset({"moderator"}), allowed_course_refs=course_refs,
        )

    def close(self) -> None:
        return None

    def stage(
        self, path: Path, *, refs: Mapping[str, str], title: str | None, key: str, content_type: str,
        resource_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage a file; with ``resource_id`` a new version of that resource (``restage``)."""
        try:
            accepted = self._service.stage_file(
                actor=self._actor, scope="public", course_ref=refs["course_ref"], chapter_ref=refs["chapter_ref"],
                lesson_ref=refs["lesson_ref"], title=title, filename=path.name, content_type=content_type,
                content=path.read_bytes(), idempotency_key=key,
                **({"resource_id": UUID(resource_id)} if resource_id is not None else {}),
            )
        except Exception as error:  # the library's own refusal, without its detail
            raise ContentUploadError(f"stage file refused: {type(error).__name__}") from error
        return {"resource_id": str(accepted.resource_id), "version_id": str(accepted.version_id), "job_id": str(accepted.job_id)}

    def versions(self, resource_id: str) -> list[dict[str, Any]]:
        rows = self._service.management.list_versions(actor=self._actor, resource_id=UUID(resource_id))
        return [{"id": str(v.id), "state": v.state, "indexed": v.index_verified_at is not None} for v in rows]

    def publish(self, resource_id: str, version_id: str) -> None:
        try:
            self._service.approve_public_version(actor=self._actor, resource_id=UUID(resource_id), version_id=UUID(version_id))
        except Exception as error:
            raise ContentUploadError(f"publish refused: {type(error).__name__}") from error

    def delete(self, resource_id: str) -> None:
        try:
            self._service.request_resource_deletion(actor=self._actor, resource_id=UUID(resource_id))
        except Exception as error:
            raise ContentUploadError(f"delete refused: {type(error).__name__}") from error
