"""Frappe REST calls of ``tools.lms_content --target lms`` (httpx; its own key, no service).

The key (``key:secret``) comes from ``--key-file`` through
``credentials.load_api_credential`` (a 0600 regular file) and goes only into
the ``Authorization`` header.  Every call names the exact document it touches.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

__all__ = ["ContentUploadError", "FrappeContentClient"]


class ContentUploadError(RuntimeError):
    """A Frappe call failed.  Carries the status and operation, never the key."""


class FrappeContentClient:
    def __init__(self, base_url: str, authorization: str, *, transport: httpx.BaseTransport | None = None, timeout: float = 120.0) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), headers={"Authorization": authorization, "Accept": "application/json"},
            transport=transport, timeout=timeout, follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def _json(self, response: httpx.Response, operation: str) -> Any:
        if response.status_code >= 400:
            raise ContentUploadError(f"{operation} failed with status {response.status_code}")
        try:
            return response.json()
        except ValueError:
            raise ContentUploadError(f"{operation} returned a non-JSON body") from None

    def lesson_files(self, lesson: str) -> list[dict[str, Any]]:
        """Every ``File`` attached to the lesson (the rows the LMS reader would judge)."""

        fields = ["name", "file_name", "file_url", "file_size", "is_folder", "is_private", "attached_to_doctype",
                  "attached_to_name", "attached_to_field", "content_hash"]
        response = self._http.get("/api/resource/File", params={
            "filters": json.dumps([["attached_to_doctype", "=", "Course Lesson"], ["attached_to_name", "=", lesson]]),
            "fields": json.dumps(fields), "limit_page_length": 500,
        })
        data = self._json(response, "list lesson files").get("data")
        if not isinstance(data, list):
            raise ContentUploadError("list lesson files returned an invalid body")
        return [row for row in data if isinstance(row, dict)]

    def find_existing(self, lesson: str, *, file_name: str, size: int) -> dict[str, Any] | None:
        for row in self.lesson_files(lesson):
            if row.get("file_name") == file_name and row.get("file_size") == size:
                return row
        return None

    def upload(self, path: Path, *, lesson: str, content_type: str) -> dict[str, Any]:
        """``upload_file`` as a public attachment of the lesson's ``content`` field."""

        with path.open("rb") as stream:
            response = self._http.post(
                "/api/method/upload_file",
                data={"doctype": "Course Lesson", "docname": lesson, "fieldname": "content", "is_private": "0"},
                files={"file": (path.name, stream, content_type)},
            )
        message = self._json(response, "upload_file").get("message")
        if not isinstance(message, dict) or not isinstance(message.get("name"), str) or not isinstance(message.get("file_url"), str):
            raise ContentUploadError("upload_file returned an invalid body")
        return message

    def get_file(self, name: str) -> dict[str, Any] | None:
        response = self._http.get(f"/api/resource/File/{name}")
        if response.status_code == 404:
            return None
        data = self._json(response, "get file").get("data")
        return data if isinstance(data, dict) else None

    def delete_file(self, name: str) -> bool:
        response = self._http.delete(f"/api/resource/File/{name}")
        if response.status_code == 404:
            return False
        self._json(response, "delete file")
        return True
