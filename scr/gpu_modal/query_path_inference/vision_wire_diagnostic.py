"""One-ID, one-shot metadata at the final local SGLang HTTP boundary.

Never emits prompt/image contents, request headers, arbitrary keys or errors.
The caller has already validated the body and serialized the bytes it sends.
"""
from __future__ import annotations

import base64
import hashlib
from io import BytesIO
import json
import logging
import math

from PIL import Image

_LOG = logging.getLogger(__name__)
_SAMPLING_KEYS = (
    "temperature", "top_p", "top_k", "min_p", "repetition_penalty",
    "presence_penalty", "frequency_penalty", "seed",
)
_KNOWN_KEYS = (
    "model", "messages", "rid", "max_tokens", "n", "stream", "stream_options",
    "response_format", *_SAMPLING_KEYS,
)


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _json_sha(value: object) -> str:
    return _sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _sampling(body: dict) -> dict:
    result = {}
    for key in _SAMPLING_KEYS:
        if key not in body:
            result[key] = "not_explicit"
            continue
        value = body[key]
        # Exclude booleans/non-numbers and bound numeric representation too.
        if type(value) in (int, float) and -1e308 <= value <= 1e308 and math.isfinite(value):
            result[key] = value
        else:
            result[key] = "not_numeric_finite"
    return result


def _metadata(body: dict, payload: bytes) -> dict:
    texts = {"system": [], "user": []}
    images = []
    for message in body["messages"]:
        content = message["content"]
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else content
        for part in parts:
            if part["type"] == "text" and message["role"] in texts:
                texts[message["role"]].append(part["text"])
            elif part["type"] == "image_url":
                if images:
                    raise ValueError()  # Validated runtime allows only one.
                uri = part["image_url"]["url"]
                prefix, encoded = uri.split(",", 1)
                raw = base64.b64decode(encoded, validate=True)
                with Image.open(BytesIO(raw)) as image:
                    width, height = image.size
                images.append({"decoded_sha256": _sha(raw), "byte_size": len(raw),
                    "media_type": prefix[5:].split(";", 1)[0], "width": width, "height": height,
                    "data_uri_sha256": _sha(uri.encode("ascii"))})
    return {
        "event": "vision_wire_diagnostic", "schema_version": 1, "status": "captured",
        "request_id": body["rid"], "boundary": "after_system_merge_before_sglang_send",
        "payload_sha256": _sha(payload),
        "known_key_presence": {key: key in body for key in _KNOWN_KEYS},
        "unknown_key_count": sum(key not in _KNOWN_KEYS for key in body),
        "system_text_sha256": _json_sha(texts["system"]),
        "user_text_sha256": _json_sha(texts["user"]),
        "max_tokens": body["max_tokens"], "n": body["n"], "stream": body["stream"],
        "response_format_sha256": _json_sha(body["response_format"]) if "response_format" in body else None,
        "sampling": _sampling(body), "image_count": len(images), "images": images,
    }


class VisionWireDiagnostic:
    """One per single-worker app/container. No await precedes gate consumption."""

    def __init__(self, request_id: str | None) -> None:
        self.request_id = request_id
        self.consumed = False

    def observe(self, body: dict, payload: bytes) -> None:
        if self.request_id is None or self.consumed or body.get("rid") != self.request_id:
            return
        self.consumed = True
        try:
            record = _metadata(body, payload)
        except Exception:
            record = {"event": "vision_wire_diagnostic", "schema_version": 1,
                      "status": "capture_failed", "request_id": self.request_id}
        try:
            _LOG.warning("vision_wire_diagnostic %s", json.dumps(record, sort_keys=True, allow_nan=False))
        except Exception:
            # Diagnostics cannot change model request/response behavior, even if a sink fails.
            pass
