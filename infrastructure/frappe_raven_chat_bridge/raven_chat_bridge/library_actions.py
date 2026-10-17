"""Session-authorized Raven bridge operations for private study-library material.

The browser only supplies opaque identifiers.  This module derives the Raven
owner from the current Frappe session, reads an already-uploaded private Raven
File on the bridge, and signs exact bytes to the isolated library API.  It
never exposes an API key or forwards a browser URL as source material.
"""

from __future__ import annotations

from . import pilot_scope

import json
import secrets
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import frappe
import requests

from .events import _service_url
from .library_selection import library_session_owner
from .service_auth import BridgeServiceAuthError, json_bytes, service_purpose, signed_headers
from .transport_tls import bridge_tls_verify

_MAX_LIBRARY_FILE_BYTES = 50 * 1024 * 1024
_MAX_IDENTIFIER = 255
_ALLOWED_FILE_TYPES = {
    ".txt": "text/plain",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


@frappe.whitelist(methods=["POST"])
def library_tree(channel_id: str, course_ref: str | None = None) -> dict[str, Any]:
    """List only the current student’s server-authorized catalog tree."""

    user = _owner(channel_id)
    params = {"course_ref": course_ref} if course_ref is not None else {}
    return _api_json("GET", "/v1/data/library/tree", user=user, channel_id=channel_id, params=params)


@frappe.whitelist(methods=["POST"])
def library_private_files(
    channel_id: str, course_ref: str, cursor: str | None = None, limit: int = 50
) -> dict[str, Any]:
    """List this student’s private resources for one already-authorized course."""

    user = _owner(channel_id)
    _text(course_ref, "course reference", 255)
    if cursor is not None:
        _text(cursor, "library cursor", 512)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise frappe.ValidationError("library page limit is invalid")
    params: dict[str, Any] = {"course_ref": course_ref, "limit": limit}
    if cursor is not None:
        params["cursor"] = cursor
    return _api_json("GET", "/v1/data/my-files", user=user, channel_id=channel_id, params=params)


@frappe.whitelist(methods=["POST"])
def stage_private_library_file(channel_id: str, source_message_id: str, course_ref: str) -> dict[str, Any]:
    """Stage one verified private Raven attachment for asynchronous extraction.

    ``source_message_id`` must name the File message already accepted by Raven.
    The bridge reads it locally, verifies its attachment ownership, then sends a
    deterministic idempotency key and exact multipart bytes to the API.
    """

    user = _owner(channel_id)
    source, file_doc = _owned_file_message(channel_id=channel_id, user=user, source_message_id=source_message_id)
    content = _file_bytes(file_doc)
    filename = _filename(file_doc, source)
    # Frappe's File document does not provide a trustworthy canonical MIME
    # field across the supported Raven versions.  Derive the declared upload
    # type from the validated basename; the API independently checks magic
    # bytes before staging it for extraction.
    media_type = _media_type(filename)
    digest = sha256(content).hexdigest()
    _text(course_ref, "course reference", 255)
    fields = {
        # The browser may select a course, but the signed API independently
        # rebuilds the current LibraryActor and rejects an ungranted course.
        "course_ref": course_ref,
        "idempotency_key": f"raven-file-{source_message_id}-{digest[:40]}",
    }
    body, content_type = _multipart_body(fields=fields, filename=filename, media_type=media_type, content=content)
    return _api_json(
        "POST", "/v1/data/documents", user=user, channel_id=channel_id,
        body=body, content_type=content_type,
    )


@frappe.whitelist(methods=["POST"])
def library_job_status(channel_id: str, job_id: str) -> dict[str, Any]:
    """Read a library job only through the current student-owned DM thread."""

    user = _owner(channel_id)
    _text(job_id, "library job", _MAX_IDENTIFIER)
    return _api_json("GET", f"/v1/processes/{job_id}", user=user, channel_id=channel_id)


@frappe.whitelist(methods=["POST"])
def delete_private_library_file(channel_id: str, resource_id: str) -> dict[str, Any]:
    """Request deferred deletion of one actor-owned library private resource."""

    user = _owner(channel_id)
    _text(resource_id, "library resource", _MAX_IDENTIFIER)
    return _api_json("DELETE", f"/v1/data/my-files/{resource_id}", user=user, channel_id=channel_id)


def _owner(channel_id: str) -> str:
    pilot_scope.deny_optional_feature()
    _text(channel_id, "Raven channel", _MAX_IDENTIFIER)
    return library_session_owner(channel_id)


def _owned_file_message(*, channel_id: str, user: str, source_message_id: str):
    _text(source_message_id, "Raven attachment message", _MAX_IDENTIFIER)
    source = frappe.get_doc("Raven Message", source_message_id)
    if (
        getattr(source, "owner", None) != user
        or getattr(source, "channel_id", None) != channel_id
        or getattr(source, "is_bot_message", False)
        or str(getattr(source, "message_type", "")).casefold() != "file"
    ):
        raise frappe.PermissionError("Raven attachment is not this student's file")
    file_url = getattr(source, "file", None)
    _text(file_url, "Raven attachment file", 512)
    file_doc = frappe.get_doc("File", {"file_url": file_url})
    if (
        getattr(file_doc, "owner", None) != user
        or not bool(getattr(file_doc, "is_private", False))
        or getattr(file_doc, "attached_to_doctype", None) != "Raven Message"
        or getattr(file_doc, "attached_to_name", None) != source_message_id
    ):
        raise frappe.PermissionError("Raven attachment is not a private owned file")
    return source, file_doc


def _file_bytes(file_doc) -> bytes:
    getter = getattr(file_doc, "get_content", None)
    if not callable(getter):
        raise frappe.ValidationError("Raven attachment content is unavailable")
    value = getter()
    if isinstance(value, str):
        value = value.encode("utf-8")
    if not isinstance(value, bytes) or not value or len(value) > _MAX_LIBRARY_FILE_BYTES:
        raise frappe.ValidationError("Raven attachment content is invalid")
    return value


def _filename(file_doc, source) -> str:
    value = getattr(file_doc, "file_name", None) or getattr(source, "file_name", None)
    if not isinstance(value, str) or not value or len(value) > 255:
        raise frappe.ValidationError("Raven attachment filename is invalid")
    name = Path(value).name
    if name != value or any(ord(char) < 32 for char in name) or any(char in name for char in {'"', "\\", ";"}):
        raise frappe.ValidationError("Raven attachment filename is invalid")
    return name


def _media_type(filename: str) -> str:
    expected = _ALLOWED_FILE_TYPES.get(Path(filename).suffix.lower())
    if expected is None:
        raise frappe.ValidationError("Raven attachment file type is unsupported")
    return expected



def _api_json(
    method: str,
    suffix: str,
    *,
    user: str,
    channel_id: str,
    params: dict[str, Any] | None = None,
    body: bytes | None = None,
    content_type: str | None = None,
) -> dict[str, Any]:
    pilot_scope.deny_optional_feature()
    if method not in {"GET", "POST", "DELETE"} or not suffix.startswith("/v1/"):
        raise frappe.ValidationError("library request is invalid")
    url = f"{_service_url()}{suffix}"
    if params:
        url = f"{url}?{urlencode(params)}"
    raw_body = b"" if body is None else body
    try:
        headers = signed_headers(
            method=method, url=url, purpose=service_purpose("library"), site=_site(),
            owner_user_id=user, channel_id=channel_id, body=raw_body,
        )
    except BridgeServiceAuthError as error:
        raise frappe.ValidationError("library service is unavailable") from error
    if content_type is not None:
        headers["content-type"] = content_type
    elif raw_body:
        headers["content-type"] = "application/json"
    try:
        response = requests.request(
            method, url, headers=headers, data=raw_body, timeout=(10, 45), allow_redirects=False, verify=bridge_tls_verify(),
        )
    except requests.RequestException as error:
        raise frappe.ValidationError("library service is unavailable") from error
    if not 200 <= response.status_code < 300:
        raise frappe.ValidationError("library request was not accepted")
    try:
        decoded = response.json()
    except ValueError as error:
        raise frappe.ValidationError("library service returned an invalid response") from error
    result = decoded.get("message") if isinstance(decoded, dict) and isinstance(decoded.get("message"), dict) else decoded
    if not isinstance(result, dict):
        raise frappe.ValidationError("library service returned an invalid response")
    return result


def _multipart_body(*, fields: dict[str, str], filename: str, media_type: str, content: bytes) -> tuple[bytes, str]:
    """Build a bounded deterministic-shape multipart body before signing it."""

    boundary = f"----raven-library-{secrets.token_hex(16)}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        _text(name, "library field", 64)
        _text(value, "library field", 512)
        chunks.extend((
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
            value.encode("utf-8"), b"\r\n",
        ))
    chunks.extend((
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
        f"Content-Type: {media_type}\r\n\r\n".encode(), content, b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ))
    body = b"".join(chunks)
    if len(body) > _MAX_LIBRARY_FILE_BYTES + 65_536:
        raise frappe.ValidationError("Raven attachment content is too large")
    return body, f"multipart/form-data; boundary={boundary}"


def _site() -> str:
    value = getattr(getattr(frappe, "local", None), "site", None)
    _text(value, "Raven site", _MAX_IDENTIFIER)
    return value


def _text(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value or len(value) > limit or any(ord(char) < 32 for char in value):
        raise frappe.ValidationError(f"{name} is invalid")
    return value
