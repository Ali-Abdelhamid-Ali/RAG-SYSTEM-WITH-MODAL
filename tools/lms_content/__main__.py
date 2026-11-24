"""``python -m tools.lms_content`` -- publish our own course files next to the LMS lessons (C3).

Commands (the manifest is ``lms-content-manifest-v1``, see ``manifest.py``)::

  plan    [default, writes nothing]  validate every item: fields, licence, sha256,
          file, and that the LMS reader (``lms_text.attachment_fields``) would list it.
  apply   --stage canary|all --yes   upload the items; records ``result`` in the manifest
          atomically; idempotent (a done or already-present item is skipped).
  publish --yes                      [--target library] approve the indexed versions.
  verify                             read back what ``apply`` made (and, for lms, that the
          reader accepts the lesson's files and the count per lesson matches).
  remove  --yes                      delete only what the manifest recorded.
  restage --revision R --yes         [--target library-local] a new version of every published
          item, extracted and chunked again from the same local file (plan 2026-11-19, 4.3:
          our originals are not retained after indexing).  The old version answers until
          ``publish`` approves the new one once it is indexed.  Idempotent per revision.

Targets:

* ``--target lms``     ``upload_file`` into the LMS lesson with a SEPARATE content key
  (``--key-file``, a 0600 ``key:secret`` file that no compose file mounts; ``--base-url``).
* ``--target library`` our own public library, bound to the lesson through the moderator
  API (``--api-url``, ``--owner`` a moderator user id; signed with the ``LIBRARY_ADMIN``
  service key in this process's environment).  The path to use while no LMS write
  account exists.  Needs ``chapter`` on every item.

Guards: ``--stage canary`` only touches ``--canary-course`` (default ``assistant-canary``);
``--stage all`` refuses until every canary item is applied and verified in the manifest.
Take a backup of the site before a real ``apply``.  Exit: 0 ok, 2 refused, 3 failed.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO

import httpx

from scr.integrations.frappe_rest.credentials import FrappeCredentialError, load_api_credential
from scr.integrations.lms_contract import MAX_LMS_FILE_BYTES
from scr.integrations.frappe_rest import lms_text
from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose, sign_service_request
from tools.lms_content.frappe_upload import ContentUploadError, FrappeContentClient
from tools.lms_content.library_upload import LibraryAdminClient, idempotency_key, library_refs
from tools.lms_content.local_library import LocalLibraryClient
from tools.lms_content.manifest import Manifest, ManifestError, ManifestItem, check_item, load_manifest, media_type, save_manifest

EXIT_OK, EXIT_REFUSED, EXIT_FAILED = 0, 2, 3
DEFAULT_CANARY_COURSE = "assistant-canary"


class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # noqa: D401
        raise _Usage(message)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m tools.lms_content", description=__doc__.split("\n\n")[0])
    common = _Parser(add_help=False)
    common.add_argument("--manifest", required=True, type=Path)
    common.add_argument("--target", choices=("lms", "library", "library-local"), default="lms")
    common.add_argument("--key-file", type=Path, default=None, help="lms: 0600 key:secret file of the content writer")
    common.add_argument("--base-url", default=None, help="lms: the site URL")
    common.add_argument("--api-url", default=None, help="library: our API base URL")
    common.add_argument("--owner", default=None, help="library: the moderator user id the signed calls act as")
    common.add_argument("--site", default=None, help="library: the service-auth site name")
    common.add_argument("--canary-course", default=DEFAULT_CANARY_COURSE)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("plan", parents=[common], help="validate only; writes nothing (default)")
    apply = commands.add_parser("apply", parents=[common], help="upload; needs --stage and --yes")
    apply.add_argument("--stage", choices=("canary", "all"), required=True)
    apply.add_argument("--yes", action="store_true")
    publish = commands.add_parser("publish", parents=[common], help="library: approve indexed versions")
    publish.add_argument("--yes", action="store_true")
    commands.add_parser("verify", parents=[common], help="read back what apply made")
    remove = commands.add_parser("remove", parents=[common], help="delete what the manifest recorded")
    remove.add_argument("--yes", action="store_true")
    remove.add_argument("--only-id", action="append", default=[], metavar="ID",
                        help="remove only these manifest item ids (repeatable); default: every recorded item")
    restage = commands.add_parser("restage", parents=[common], help="library-local: re-extract published items")
    restage.add_argument("--revision", required=True, help="a new name per pass, e.g. chunk-lists-20261119")
    restage.add_argument("--yes", action="store_true")
    return parser


def _content_type(item: ManifestItem, target: str) -> str:
    value = media_type(item, target=target)
    if value is None:  # check_item refuses such an item before any upload
        raise ValueError(f"{item.id}: no content type for this target")
    return value


def _done(item: ManifestItem, target: str) -> bool:
    return bool(item.result) and item.result.get("target") == target


def _select(manifest: Manifest, stage: str | None, canary: str) -> list[ManifestItem]:
    if stage == "canary":
        return [item for item in manifest.items if item.course == canary]
    return list(manifest.items)


def main(
    argv: Sequence[str] | None = None, *, stdout: TextIO | None = None, stderr: TextIO | None = None,
    transport: httpx.BaseTransport | None = None, signer_factory: Callable[[str, str | None], Any] | None = None,
) -> int:
    out, err = stdout or sys.stdout, stderr or sys.stderr
    try:
        arguments = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except _Usage as error:
        print(f"usage error: {error}", file=err)
        return EXIT_REFUSED
    if arguments.command is None:
        print("usage error: choose plan, apply, publish, verify or remove", file=err)
        return EXIT_REFUSED
    try:
        manifest = load_manifest(arguments.manifest)
    except ManifestError as error:
        print(f"refused: {error}", file=err)
        return EXIT_REFUSED
    # ``library-local`` is the ``library`` target served in process (release
    # 2026-11-08): same manifest results, a different client.
    arguments.local = arguments.target == "library-local"
    if arguments.local:
        arguments.target = "library"
    target = arguments.target

    if arguments.command == "plan":
        return _plan(manifest, target, arguments, out)
    needs_yes = arguments.command in {"apply", "publish", "remove", "restage"}
    if arguments.command == "restage" and not arguments.local:
        print("refused: restage is for --target library-local", file=err)
        return EXIT_REFUSED
    if needs_yes and not arguments.yes:
        print(f"refused: {arguments.command} needs an explicit --yes (it writes).", file=err)
        return EXIT_REFUSED
    if arguments.command == "apply" and arguments.stage == "all":
        pending = [i.id for i in manifest.items if i.course == arguments.canary_course and not _done(i, target)]
        unverified = [i.id for i in manifest.items if i.course == arguments.canary_course and _done(i, target) and not i.result.get("verified")]
        if pending or unverified or not any(i.course == arguments.canary_course for i in manifest.items):
            print("refused: --stage all needs every canary item applied and verified first.", file=err)
            return EXIT_REFUSED
    try:
        client = _build_client(arguments, transport, signer_factory)
    except (FrappeCredentialError, ValueError) as error:
        print(f"refused: {error}", file=err)
        return EXIT_REFUSED
    try:
        if arguments.command == "apply":
            return _apply(manifest, client, target, arguments, out, err)
        if arguments.command == "publish":
            return _publish(manifest, client, target, out, err)
        if arguments.command == "verify":
            return _verify(manifest, client, target, out, err)
        if arguments.command == "restage":
            return _restage(manifest, client, arguments.revision, out, err)
        return _remove(manifest, client, target, out, err, only=set(arguments.only_id))
    except (ContentUploadError, httpx.HTTPError) as error:
        print(f"failed: {type(error).__name__}: {error if isinstance(error, ContentUploadError) else 'transport error'}", file=err)
        return EXIT_FAILED
    finally:
        client.close()


def _build_client(arguments: argparse.Namespace, transport: httpx.BaseTransport | None, signer_factory):
    if getattr(arguments, "local", False):
        manifest = load_manifest(arguments.manifest)
        refs = frozenset(library_refs(course=i.course, chapter=i.chapter or "", lesson=i.lesson)["course_ref"] for i in manifest.items)
        return LocalLibraryClient(course_refs=refs)
    if arguments.target == "lms":
        if arguments.key_file is None or not arguments.base_url:
            raise ValueError("--target lms needs --key-file and --base-url")
        credential = load_api_credential(arguments.key_file, label="--key-file")
        return FrappeContentClient(arguments.base_url, credential.authorization(), transport=transport)
    if not arguments.api_url or not arguments.owner or not arguments.site:
        raise ValueError("--target library needs --api-url, --owner and --site")
    factory = signer_factory or _default_signer_factory
    return LibraryAdminClient(arguments.api_url, factory(arguments.site, arguments.owner), transport=transport)


def _default_signer_factory(site: str, owner: str | None):
    """Sign with the LIBRARY_ADMIN key of this process's environment (keys never read here)."""

    settings = ServiceAuthSettings.from_environment()

    def sign(method: str, url: str, body: bytes):
        return sign_service_request(
            settings=settings, purpose=ServicePurpose.LIBRARY_ADMIN, site=site, method=method,
            transport_url=url, body=body, owner_user_id=owner, channel_id=None,
        )

    return sign


def _plan(manifest: Manifest, target: str, arguments: argparse.Namespace, out: TextIO) -> int:
    bad = 0
    for item in manifest.items:
        problems = check_item(manifest, item, target=target)
        state = "done" if _done(item, target) else "todo"
        if problems:
            bad += 1
            print(f"- {item.id}: REFUSED ({'; '.join(problems)})", file=out)
        else:
            print(f"- {item.id}: ok [{state}] course={item.course} lesson={item.lesson}", file=out)
    canary = sum(1 for i in manifest.items if i.course == arguments.canary_course)
    print(f"items={len(manifest.items)} refused={bad} canary_items={canary} target={target}", file=out)
    return EXIT_REFUSED if bad else EXIT_OK


def _apply(manifest, client, target, arguments, out, err) -> int:
    items = _select(manifest, arguments.stage, arguments.canary_course)
    failures = [(i.id, p) for i in items if (p := check_item(manifest, i, target=target))]
    if failures:
        print(f"refused: {failures[0][0]}: {'; '.join(failures[0][1])} (run plan)", file=err)
        return EXIT_REFUSED
    applied = skipped = 0
    for item in items:
        if _done(item, target):
            skipped += 1
            continue
        path = manifest.file_path(item)
        if target == "lms":
            existing = client.find_existing(item.lesson, file_name=path.name, size=path.stat().st_size)
            row = existing or client.upload(path, lesson=item.lesson, content_type=_content_type(item, target))
            item.result = {"target": "lms", "file_doc": row.get("name"), "file_url": row.get("file_url"),
                           "reused": existing is not None}
        else:
            accepted = client.stage(
                path, refs=library_refs(course=item.course, chapter=item.chapter or "", lesson=item.lesson),
                title=item.title, key=idempotency_key(item.id, item.sha256), content_type=_content_type(item, target),
            )
            item.result = {"target": "library", "resource_id": accepted["resource_id"], "version_id": accepted["version_id"]}
        save_manifest(manifest)   # after every item: an interruption loses nothing
        applied += 1
    print(f"applied={applied} skipped={skipped}", file=out)
    return EXIT_OK


def _publish(manifest, client, target, out, err) -> int:
    if target != "library":
        print("refused: publish is for --target library", file=err)
        return EXIT_REFUSED
    published = waiting = 0
    for item in manifest.items:
        if not _done(item, "library") or item.result.get("published"):
            continue
        version = next((v for v in client.versions(item.result["resource_id"]) if v.get("id") == item.result["version_id"]), None)
        if version is None or not version.get("indexed"):
            waiting += 1
            continue
        client.publish(item.result["resource_id"], item.result["version_id"])
        item.result["published"] = True
        save_manifest(manifest)
        published += 1
    print(f"published={published} waiting_for_index={waiting}", file=out)
    return EXIT_OK


def _verify(manifest, client, target, out, err) -> int:
    problems = 0
    if target == "lms":
        per_lesson: dict[str, int] = {}
        for item in manifest.items:
            if _done(item, "lms"):
                per_lesson[item.lesson] = per_lesson.get(item.lesson, 0) + 1
        accepted_by_lesson: dict[str, set[str]] = {}
        for lesson in per_lesson:
            rows = client.lesson_files(lesson)
            accepted_by_lesson[lesson] = {
                r["name"] for r in rows if lms_text.attachment_fields(r, max_bytes=MAX_LMS_FILE_BYTES) is not None
            }
        for item in manifest.items:
            if not _done(item, "lms"):
                continue
            name = item.result.get("file_doc")
            row = client.get_file(name) if name else None
            ok = row is not None and row.get("file_url") == item.result.get("file_url") and name in accepted_by_lesson[item.lesson]
            item.result["verified"] = bool(ok)
            problems += 0 if ok else 1
            print(f"- {item.id}: {'ok' if ok else 'MISSING or not accepted by the reader'}", file=out)
        for lesson, expected in per_lesson.items():
            count = len(accepted_by_lesson[lesson])
            if count < expected:
                problems += 1
                print(f"- lesson {lesson}: reader accepts {count} < manifest {expected}", file=out)
        print("next: python -m tools.lms_sync plan   (compare the per-lesson file counts)", file=out)
    else:
        for item in manifest.items:
            if not _done(item, "library"):
                continue
            versions = client.versions(item.result["resource_id"])
            version = next((v for v in versions if v.get("id") == item.result["version_id"]), None)
            ok = version is not None and version.get("state") not in {"failed", "cancelled"}
            item.result["verified"] = bool(ok)
            problems += 0 if ok else 1
            state = None if version is None else version.get("state")
            print(f"- {item.id}: {'ok' if ok else 'BAD'} state={state} indexed={None if version is None else version.get('indexed')}", file=out)
    save_manifest(manifest)
    return EXIT_FAILED if problems else EXIT_OK


def _restage(manifest, client, revision: str, out, err) -> int:
    revision = revision.strip()
    if not revision or len(revision) > 64:
        print("refused: --revision must be 1..64 characters", file=err)
        return EXIT_REFUSED
    staged = skipped = 0
    for item in manifest.items:
        result = item.result or {}
        if not _done(item, "library") or not result.get("published") or result.get("restage_revision") == revision:
            skipped += 1
            continue
        path = manifest.file_path(item)
        accepted = client.stage(
            path, refs=library_refs(course=item.course, chapter=item.chapter or "", lesson=item.lesson),
            title=item.title, key=idempotency_key(f"{item.id}:{revision}", item.sha256),
            content_type=_content_type(item, "library"), resource_id=result["resource_id"],
        )
        item.result = {**result, "previous_version_id": result["version_id"], "version_id": accepted["version_id"],
                       "published": False, "verified": False, "restage_revision": revision}
        save_manifest(manifest)
        staged += 1
    print(f"restaged={staged} skipped={skipped} next=publish --yes once indexed", file=out)
    return EXIT_OK


def _remove(manifest, client, target, out, err, *, only: set[str] | None = None) -> int:
    unknown = sorted((only or set()) - {item.id for item in manifest.items})
    if unknown:
        print(f"refused: unknown item ids {unknown}", file=err)
        return EXIT_REFUSED
    removed = 0
    for item in manifest.items:
        if not _done(item, target) or (only and item.id not in only):
            continue
        if target == "lms":
            client.delete_file(item.result["file_doc"])
        else:
            client.delete(item.result["resource_id"])
        item.result = None
        save_manifest(manifest)
        removed += 1
    print(f"removed={removed}", file=out)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
