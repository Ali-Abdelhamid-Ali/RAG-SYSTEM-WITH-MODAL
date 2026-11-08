"""``--target library``: put the file into OUR public library, bound to the lesson (C3).

Used when no LMS write account exists.  It calls the moderator routes
(``scr/routes/project.py``): ``POST /v1/admin/academic-resources`` with
``course_ref`` / ``chapter_ref`` / ``lesson_ref`` (the deterministic LMS
aliases the sync uses), then ``PATCH .../publication`` once the version is
indexed.  The calls are signed with a ``LIBRARY_ADMIN`` service key from the
environment of the process that runs the tool (never read or printed here),
acting as ``--owner`` (a moderator's user id).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx

from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias
from tools.lms_content.frappe_upload import ContentUploadError

__all__ = ["LibraryAdminClient", "library_refs", "idempotency_key"]

#: ``(method, url, body) -> signed headers`` (the signing stays in ``__main__``).
Signer = Callable[[str, str, bytes], Mapping[str, str]]


def library_refs(*, course: str, chapter: str, lesson: str) -> dict[str, str]:
    return {
        "course_ref": canonical_lms_course_ref(course),
        "chapter_ref": lms_node_alias("chapter", chapter),
        "lesson_ref": lms_node_alias("lesson", lesson),
    }


def idempotency_key(item_id: str, sha256: str) -> str:
    """One stable key per (item, bytes): a re-run replays the same staging."""

    return "lms-content-" + hashlib.sha256(f"{item_id}:{sha256}".encode()).hexdigest()[:40]


class LibraryAdminClient:
    def __init__(self, api_url: str, signer: Signer, *, transport: httpx.BaseTransport | None = None, timeout: float = 300.0) -> None:
        self._base = api_url.rstrip("/")
        self._signer = signer
        self._http = httpx.Client(transport=transport, timeout=timeout, follow_redirects=False)

    def close(self) -> None:
        self._http.close()

    def _send(self, method: str, path: str, *, body: bytes = b"", content_type: str | None = None, operation: str) -> httpx.Response:
        url = self._base + path
        headers = dict(self._signer(method, url, body))
        if content_type is not None:
            headers["content-type"] = content_type
        response = self._http.request(method, url, content=body or None, headers=headers)
        if response.status_code >= 400:
            raise ContentUploadError(f"{operation} failed with status {response.status_code}")
        return response

    def stage(self, path: Path, *, refs: Mapping[str, str], title: str | None, key: str, content_type: str) -> dict[str, Any]:
        data = {**refs, "idempotency_key": key}
        if title:
            data["title"] = title
        with path.open("rb") as stream:
            request = httpx.Request("POST", self._base + "/v1/admin/academic-resources", data=data,
                                    files={"file": (path.name, stream, content_type)})
            body = request.read()
        response = self._send("POST", "/v1/admin/academic-resources", body=body,
                              content_type=request.headers["content-type"], operation="stage file")
        accepted = response.json()
        if not isinstance(accepted, dict) or not accepted.get("resource_id") or not accepted.get("version_id"):
            raise ContentUploadError("stage file returned an invalid body")
        return accepted

    def versions(self, resource_id: str) -> list[dict[str, Any]]:
        items = self._send("GET", f"/v1/admin/academic-resources/{resource_id}/versions", operation="list versions").json().get("items")
        return [item for item in items or [] if isinstance(item, dict)]

    def publish(self, resource_id: str, version_id: str) -> None:
        body = json.dumps({"published": True, "version_id": version_id}, separators=(",", ":")).encode()
        self._send("PATCH", f"/v1/admin/academic-resources/{resource_id}/publication", body=body,
                   content_type="application/json", operation="publish")

    def delete(self, resource_id: str) -> None:
        self._send("DELETE", f"/v1/admin/academic-resources/{resource_id}", operation="delete resource")
