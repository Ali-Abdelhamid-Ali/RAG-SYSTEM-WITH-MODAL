"""The model gateway's admission contract, as seen by a calling client.

Two halves of one contract (``docs/env-contract.md`` §5.22a):

* **Priority.**  A caller declares its class with exactly one
  ``X-RAG-Priority`` header.  Absent means ``interactive``.  Only durable
  ingestion declares ``batch``; a student's search embedding, rerank and chat
  send nothing.  The class belongs to the *caller's context*, not to a provider
  class -- the same client classes serve both a student's search and the
  ingestion worker -- so the header is attached by whoever builds the
  transport (see ``batch_priority_headers``), never inside a provider.
* **Refusal before dispatch.**  The gateway marks a refusal it issued *before*
  any upstream request with ``X-RAG-Dispatch-State: not-dispatched``.  Only a
  ``429`` or ``503`` carrying that marker proves no GPU work started, so only
  that is safe to requeue after ``Retry-After``.  Every unmarked failure is
  ambiguous: the request may have reached the GPU.

The header is an unsigned transport hint, like the trace headers: the service
signer covers method, URL and body only, and §5.22a states priority is not a
security boundary.

Platform module: it imports nothing first-party, so every slice may use it.
"""

from __future__ import annotations

from collections.abc import Mapping

PRIORITY_HEADER = "X-RAG-Priority"
BATCH_PRIORITY = "batch"
DISPATCH_STATE_HEADER = "X-RAG-Dispatch-State"
NOT_DISPATCHED = "not-dispatched"
#: Only these statuses can carry a gateway-owned refusal before dispatch.
REFUSAL_STATUSES = frozenset({429, 503})
#: ``Retry-After`` above this is read as this; a worker must never park a
#: fenced lease on an unbounded server hint.
MAX_RETRY_AFTER_SECONDS = 300


class GatewayRefusedBeforeDispatch(RuntimeError):
    """The gateway proved it never dispatched this request; safe to requeue.

    ``retry_after_seconds`` is the parsed ``Retry-After`` delay, or ``None``
    when the header was absent or not a delay in seconds.
    """

    def __init__(self, message: str, *, status_code: int, retry_after_seconds: int | None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


def batch_priority_headers() -> dict[str, str]:
    """Default headers for a transport that only ever carries ingestion work."""

    return {PRIORITY_HEADER: BATCH_PRIORITY}


def parse_retry_after_seconds(value: str | None) -> int | None:
    """Parse an RFC 9110 delay-seconds ``Retry-After``; anything else is ``None``.

    The HTTP-date form is deliberately not honoured: the gateway never sends
    it, and trusting a remote clock to size a local wait adds a failure mode.
    """

    if value is None:
        return None
    text = value.strip()
    if not text.isascii() or not text.isdigit() or len(text) > 6:
        return None
    return min(int(text), MAX_RETRY_AFTER_SECONDS)


def refusal_before_dispatch(
    status_code: int, headers: Mapping[str, str]
) -> tuple[int, int | None] | None:
    """Return ``(status, retry_after)`` for a marked refusal, else ``None``.

    ``headers`` is any case-insensitive mapping, such as ``httpx.Headers``.
    The marker must be exactly ``not-dispatched``; a ``429``/``503`` without
    it, or any other status with it, is not a proof and returns ``None``.
    """

    if status_code not in REFUSAL_STATUSES:
        return None
    if (headers.get(DISPATCH_STATE_HEADER) or "").strip() != NOT_DISPATCHED:
        return None
    return status_code, parse_retry_after_seconds(headers.get("Retry-After"))


#: The attribute a gateway client sets on the error it raises for a non-200
#: gateway answer, carrying that HTTP status.  A caller reads it by name
#: (``getattr``), so a slice that may not import this module can still tell a
#: gateway ``502``/``503``/``504`` -- the model upstream unreachable or still
#: starting -- from a malformed response or a configuration error.
GATEWAY_STATUS_ATTRIBUTE = "gateway_status_code"
#: Set to ``True`` beside the status when the answer was a marked refusal
#: before dispatch (``refusal_before_dispatch``): the dispatcher reads it by
#: name to tell a gateway "at capacity" ``429`` (wait in the durable queue)
#: from any other ``4xx`` (a real failure).
GATEWAY_NOT_DISPATCHED_ATTRIBUTE = "gateway_not_dispatched"


def with_gateway_status(error: BaseException, status_code: int, *, not_dispatched: bool = False) -> BaseException:
    """Record the gateway's HTTP ``status_code`` (and the refusal marker) on ``error``."""

    setattr(error, GATEWAY_STATUS_ATTRIBUTE, status_code)
    setattr(error, GATEWAY_NOT_DISPATCHED_ATTRIBUTE, bool(not_dispatched))
    return error
