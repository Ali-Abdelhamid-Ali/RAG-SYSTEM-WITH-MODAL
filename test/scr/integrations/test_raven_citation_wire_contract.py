"""The citation routes emit exactly the key sets the Raven bridge accepts.

The bridge (``raven_chat_bridge.events.library_citations`` and
``library_citations_for_reply``) discards the *whole* citation response when
any item has an unexpected key set, and every accepted set carries a page key.
``response_model_exclude_none=True`` on the two API routes dropped the null
``page_number_zero_based`` of an unpaginated source, so citations vanished for
every non-PDF document.

The oracle is the bridge's own validator, loaded with a stub ``frappe`` the
same way ``test/infrastructure/.../test_events.py`` loads it, and the API side
is the real route serialization driven at ASGI level (not a ``TestClient``,
which is an ``httpx.Client``).  Neither side is re-described here.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI

import scr.integrations.raven_chat_service as raven_chat_service
from scr.shared.service_auth import ServicePrincipal, ServicePurpose

_BRIDGE_SOURCE = Path(__file__).resolve().parents[3] / "infrastructure/frappe_raven_chat_bridge"

_SINGLE_PAGE = {"label": "S1", "title": "Eye anatomy", "page_number_zero_based": 2, "rank": 1, "scope": "public"}
_UNPAGINATED = {"label": "S2", "title": "Lecture notes (docx)", "page_number_zero_based": None, "rank": 2, "scope": "private"}
_CROSS_PAGE = {
    "label": "S3", "title": "Guideline", "page_number_zero_based": None,
    "page_numbers_zero_based": [4, 5], "rank": 3, "scope": "public",
}


def _bridge_events(monkeypatch: pytest.MonkeyPatch):
    for module_name in tuple(sys.modules):
        if module_name == "raven_chat_bridge" or module_name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {}
    frappe.session = types.SimpleNamespace(user="student-a")
    frappe.has_permission = lambda *_args, **_kwargs: True
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.PermissionError = PermissionError
    frappe.ValidationError = ValueError
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    module = importlib.import_module("raven_chat_bridge.events")
    module.frappe.get_doc = lambda *_args: types.SimpleNamespace(
        channel_id="thread-a", is_bot_message=True, bot="raven-bot-a", name="source-a", rag_chat_source_revision=0,
    )
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="raven-bot-a"))
    monkeypatch.setattr(module, "_verify_question", lambda *_args: True)
    monkeypatch.setattr(module, "_text", lambda _source: "Question")
    monkeypatch.setattr(module, "service_purpose", lambda _name: "jobs")
    return module


def _api_body(monkeypatch: pytest.MonkeyPatch, path: str, citations: list[dict]) -> dict:
    """POST one citation route through the real router and its serializer."""

    class _Metadata:
        async def library_citations(self, *, question):
            return [dict(item) for item in citations]

        async def library_citations_for_reply(self, **_kwargs):
            return {"state": "available", "citations": [dict(item) for item in citations]}

    async def verified_subject(_request, _payload):
        return types.SimpleNamespace(message_id="source-a")

    monkeypatch.setattr(raven_chat_service, "_mounted_metadata_service", lambda _request: _Metadata())
    monkeypatch.setattr(raven_chat_service, "_verify_native_job_subject", verified_subject)
    app = FastAPI()
    app.include_router(raven_chat_service.raven_router)
    app.dependency_overrides[raven_chat_service._require_mounted_bridge] = lambda: ServicePrincipal(
        "jobs-a", ServicePurpose.JOBS, "raven.localhost", "student-a", "thread-a"
    )
    body = {"owner_user_id": "student-a", "channel_id": "thread-a"}
    body.update({"reply_message_id": "reply-a"} if path.endswith("/reply") else {"question_message_id": "source-a"})
    sent: list[dict] = []
    raw = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "headers": [(b"host", b"rag-chat-api:8080"), (b"content-type", b"application/json")],
        "server": ("rag-chat-api", 8080), "client": ("10.0.0.2", 51234),
    }
    asyncio.run(app(scope, receive, send))
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    assert status == 200, status
    return json.loads(b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body"))


@pytest.mark.parametrize(
    "path, bridge_operation",
    [
        ("/v1/raven/jobs/citations", "library_citations"),
        ("/v1/raven/jobs/citations/reply", "library_citations_for_reply"),
    ],
)
@pytest.mark.parametrize("citation", [_SINGLE_PAGE, _UNPAGINATED, _CROSS_PAGE], ids=["single-page", "unpaginated", "cross-page"])
def test_every_citation_shape_survives_the_bridge_validator(monkeypatch, path, bridge_operation, citation):
    wire = _api_body(monkeypatch, path, [citation])
    # The page key is on the wire even when it is null; the cross-page list
    # appears only when it exists.
    assert wire["citations"] == [citation]
    events = _bridge_events(monkeypatch)
    monkeypatch.setattr(events, "_service_json", lambda *_args, **_kwargs: wire)
    accepted = getattr(events, bridge_operation)("thread-a", "source-a")
    assert accepted["citations"] == [citation]


def test_a_mixed_answer_keeps_every_citation(monkeypatch):
    """One unpaginated source used to discard the PDF citations beside it too."""

    wire = _api_body(monkeypatch, "/v1/raven/jobs/citations", [_SINGLE_PAGE, _UNPAGINATED, _CROSS_PAGE])
    events = _bridge_events(monkeypatch)
    monkeypatch.setattr(events, "_service_json", lambda *_args, **_kwargs: wire)
    assert events.library_citations("thread-a", "source-a")["citations"] == [_SINGLE_PAGE, _UNPAGINATED, _CROSS_PAGE]
