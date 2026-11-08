"""The files a question waits for (B9, release 2026-11-08): one stored shape.

A Raven question sent with student files (one ``message_batch_id``) is
accepted at once, but its answer waits until each file is indexed and is
then searched over the chosen course *and* those files.  The job row keeps the
files' library staging keys (``raven-<message id>``, the keys
``library_api.StudentFiles`` staged them under) in
``rag_chat_jobs.pending_file_keys_json`` -- keys only, never a name, a title
or content.

Stored as canonical JSON ``{"keys": [...], "version": 1}`` in send order;
``NULL`` means the question waits for nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
import json

__all__ = [
    "FILE_STAGING_FAILED_FAILURE_KIND",
    "FILE_STAGING_FAILURE_KIND",
    "MAX_PENDING_FILE_KEYS",
    "PENDING_FILE_KEYS_VERSION",
    "decode_pending_file_keys",
    "encode_pending_file_keys",
    "validate_pending_file_keys",
]

#: The answer waits in the queue for its files to finish indexing: a queue
#: wait like the model's (same deadline, kept across claims) that never asks
#: for the GPU's readiness.  The ``failure_kind`` vocabulary, declared once.
FILE_STAGING_FAILURE_KIND = "file_staging"
#: A file the answer waited for was refused by indexing (terminal).
FILE_STAGING_FAILED_FAILURE_KIND = "file_staging_failed"
#: The ceiling of ``RAVEN_INBOX_MAX_BATCH_FILES`` (1..10, default 3).
MAX_PENDING_FILE_KEYS = 10
PENDING_FILE_KEYS_VERSION = 1
#: The library's idempotency-key alphabet and length (``library_api._idempotency_key``).
_KEY_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~")
_KEY_LENGTH = (16, 128)


def validate_pending_file_keys(keys: Sequence[str]) -> tuple[str, ...]:
    """Distinct library staging keys, at most ``MAX_PENDING_FILE_KEYS``, in order."""

    if isinstance(keys, (str, bytes)) or not isinstance(keys, Sequence):
        raise ValueError("pending file keys must be a sequence of keys")
    values = tuple(keys)
    if len(values) > MAX_PENDING_FILE_KEYS:
        raise ValueError("too many pending file keys")
    low, high = _KEY_LENGTH
    for key in values:
        if not isinstance(key, str) or not low <= len(key) <= high or not set(key) <= _KEY_CHARACTERS:
            raise ValueError("a pending file key is invalid")
    if len(set(values)) != len(values):
        raise ValueError("a pending file key repeats")
    return values


def encode_pending_file_keys(keys: Sequence[str]) -> str | None:
    values = validate_pending_file_keys(keys)
    if not values:
        return None
    return json.dumps({"keys": list(values), "version": PENDING_FILE_KEYS_VERSION},
                      sort_keys=True, separators=(",", ":"))


def decode_pending_file_keys(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    try:
        document = json.loads(raw)
    except (TypeError, ValueError) as error:
        raise ValueError("pending file keys are invalid") from error
    if (not isinstance(document, dict) or sorted(document) != ["keys", "version"]
            or document["version"] != PENDING_FILE_KEYS_VERSION or not isinstance(document["keys"], list)
            or not document["keys"]):
        raise ValueError("pending file keys are invalid")
    values = validate_pending_file_keys(document["keys"])
    if encode_pending_file_keys(values) != raw:
        raise ValueError("pending file keys are not canonical")
    return values
