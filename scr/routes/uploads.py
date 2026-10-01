"""Bounded multipart streaming shared by private and admin routes."""

from fastapi import UploadFile

from scr.controllers.basecontroller import BadRequest
from scr.helper import MAX_UPLOAD_BYTES


async def read_upload_limited(file: UploadFile) -> bytes:
    """Fail before buffering an unbounded multipart upload in the API process."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise BadRequest("Uploaded file exceeds MAX_UPLOAD_BYTES")
        chunks.append(chunk)
    if not chunks:
        raise BadRequest("Uploaded file is empty")
    return b"".join(chunks)
