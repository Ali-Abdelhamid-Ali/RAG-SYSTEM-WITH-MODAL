"""Boundary tests for bounded multipart reads before controller submission."""
from __future__ import annotations

import asyncio
from io import BytesIO

import pytest
from fastapi import UploadFile

from scr.controllers.basecontroller import BadRequest
from scr.routes import uploads


def _upload(content: bytes) -> UploadFile:
    return UploadFile(filename="synthetic.txt", file=BytesIO(content), headers={"content-type": "text/plain"})


def test_read_upload_limited_returns_exact_nonempty_bytes_within_the_bound(monkeypatch) -> None:
    monkeypatch.setattr(uploads, "MAX_UPLOAD_BYTES", 3)

    assert asyncio.run(uploads.read_upload_limited(_upload(b"abc"))) == b"abc"


def test_read_upload_limited_rejects_empty_upload_before_controller_submission() -> None:
    with pytest.raises(BadRequest, match="empty"):
        asyncio.run(uploads.read_upload_limited(_upload(b"")))


def test_read_upload_limited_rejects_the_first_byte_past_the_bound(monkeypatch) -> None:
    monkeypatch.setattr(uploads, "MAX_UPLOAD_BYTES", 3)

    with pytest.raises(BadRequest, match="exceeds"):
        asyncio.run(uploads.read_upload_limited(_upload(b"abcd")))
