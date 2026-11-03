"""An in-process fake of the Frappe/Raven REST endpoints the adapters use.

It is reached only through ``httpx.MockTransport``: no socket is opened
(``pytest.ini`` runs with ``--disable-socket``).  It checks the
``Authorization`` header of every request against the principal the real
site would require, so a test also proves which account each call uses.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.credentials import FrappeApiCredential
from scr.integrations.frappe_rest.settings import FrappeRestSettings

BASE_URL = "https://frappe.example.invalid"
ASSISTANT = "assistant@example.invalid"
STUDENT = "student@example.invalid"
OTHER = "other@example.invalid"
CHANNEL = "student@example.invalid _ assistant@example.invalid"
ASSISTANT_KEY = FrappeApiCredential(api_key="assistantkey", api_secret="assistantsecret-0123456789")
SERVICE_KEY = FrappeApiCredential(api_key="servicekey", api_secret="servicesecret-0123456789")
BEARER = "oauth-bearer-token-value"
def _real_png() -> bytes:
    """A small, decodable PNG (the reader now prepares every image it downloads)."""

    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (64, 64), (200, 30, 30)).save(out, format="PNG")
    return out.getvalue()


PNG = _real_png()

_ASSISTANT_DOCTYPES = {"Raven Channel", "Raven Channel Member", "Raven Message"}
_SERVICE_DOCTYPES = {"User", "LMS Enrollment", "LMS Course", "Course Chapter", "Course Lesson", "Student", "File"}


def settings(**overrides: Any) -> FrappeRestSettings:
    values: dict[str, Any] = {
        "base_url": BASE_URL,
        "assistant_key_file": Path("/run/frappe-rest/assistant.key"),
        "service_key_file": Path("/run/frappe-rest/service.key"),
        "assistant_user": ASSISTANT,
        "site_timezone": "UTC",
        "backoff_seconds": 0.0,
        "backoff_max_seconds": 0.0,
    }
    values.update(overrides)
    return FrappeRestSettings(**values)


@dataclass
class FakeFrappe:
    """Documents by doctype and name; a list of every request it served."""

    documents: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    #: review-fix-a: LMS attachments, downloaded with the service account.
    service_files: dict[str, bytes] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    failures: list[int] = field(default_factory=list)
    sent: int = 0
    modified_tick: int = 0

    def put(self, doctype: str, document: dict[str, Any]) -> dict[str, Any]:
        self.documents.setdefault(doctype, {})[document["name"]] = document
        return document

    def delete(self, doctype: str, name: str) -> None:
        """WS2: Raven deleted a message; the REST API answers 404 for it now."""

        del self.documents[doctype][name]

    def client(self, **overrides: Any) -> FrappeRestClient:
        return FrappeRestClient(
            settings(**overrides),
            assistant_credential=ASSISTANT_KEY,
            service_credential=SERVICE_KEY,
            http_client=httpx.Client(transport=httpx.MockTransport(self), follow_redirects=False),
            sleep=lambda _seconds: None,
        )

    # -- the transport ------------------------------------------------------

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.failures:
            return httpx.Response(self.failures.pop(0), json={"exc_type": "ServerError"})
        path = unquote(request.url.path)
        auth = request.headers.get("authorization", "")
        if path == "/api/method/frappe.auth.get_logged_user":
            if auth != f"Bearer {BEARER}":
                return httpx.Response(401, json={"exc_type": "AuthenticationError"})
            return httpx.Response(200, json={"message": STUDENT})
        if path.startswith(("/private/files/", "/files/")) and path in self.service_files:
            self._require(auth, SERVICE_KEY)
            return httpx.Response(200, content=self.service_files[path])
        if path.startswith(("/private/files/", "/files/")):
            self._require(auth, ASSISTANT_KEY)
            content = self.files.get(path)
            return httpx.Response(200, content=content) if content is not None else httpx.Response(404)
        if path == "/api/method/raven.api.raven_message.send_message" and request.method == "POST":
            self._require(auth, ASSISTANT_KEY)
            return self._send(json.loads(request.content))
        if not path.startswith("/api/resource/"):
            return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
        parts = path[len("/api/resource/"):].split("/", 1)
        doctype = parts[0]
        expected = ASSISTANT_KEY if doctype in _ASSISTANT_DOCTYPES else SERVICE_KEY
        if not self._authorized(auth, expected):
            return httpx.Response(403, json={"exc_type": "PermissionError"})
        rows = self.documents.get(doctype, {})
        if len(parts) == 2:
            name = parts[1]
            if name not in rows:
                return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
            if request.method == "PUT":
                rows[name] = {**rows[name], **json.loads(request.content), "is_edited": 1}
                if doctype == "Raven Message" and "text" in rows[name]:
                    rows[name]["content"] = raven_plain_text(rows[name]["text"])
                    rows[name]["modified"] = self.edit_timestamp()
            return httpx.Response(200, json={"data": rows[name]})
        return httpx.Response(200, json={"data": self._list(rows.values(), request)})

    def _authorized(self, auth: str, expected: FrappeApiCredential) -> bool:
        return auth == expected.authorization()

    def _require(self, auth: str, expected: FrappeApiCredential) -> None:
        assert self._authorized(auth, expected), "wrong principal for this endpoint"

    def send_timestamp(self) -> str:
        """``creation``/``modified`` of a message the assistant sends (a hook)."""

        return f"2026-10-29 10:00:{self.sent:02d}.000000"

    def edit_timestamp(self) -> str:
        """``modified`` after an edit (a hook)."""

        self.modified_tick += 1
        return f"2026-10-29 11:00:{self.modified_tick:02d}.000000"

    def _send(self, body: dict[str, Any]) -> httpx.Response:
        self.sent += 1
        name = f"reply-{self.sent}"
        stamp = self.send_timestamp()
        document = self.put(
            "Raven Message",
            {
                "name": name,
                "owner": ASSISTANT,
                "creation": stamp,
                "modified": stamp,
                "channel_id": body["channel_id"],
                "text": body["text"],
                "content": raven_plain_text(body["text"]),
                "message_type": "Text",
                "is_edited": 0,
                "is_reply": body["is_reply"],
                "linked_message": body["linked_message"],
                "json": json.dumps(body["json_content"]) if body["json_content"] is not None else None,
            },
        )
        return httpx.Response(200, json={"message": document})

    def _list(self, rows: Any, request: httpx.Request) -> list[dict[str, Any]]:
        params = request.url.params
        filters = json.loads(params.get("filters", "[]"))
        fields = json.loads(params.get("fields", '["name"]'))
        limit = int(params["limit_page_length"])
        matched = [row for row in rows if all(_match(row, *item) for item in filters)]
        order = params.get("order_by")
        if order:
            for clause in reversed([part.strip() for part in order.split(",")]):
                key, direction = clause.split()
                matched.sort(key=lambda row, key=key: str(row.get(key)), reverse=direction == "desc")
        return [{name: row.get(name) for name in fields} for row in matched[:limit]]


def raven_plain_text(text_html: str) -> str:
    """What Raven stores in ``content`` for a ``text``: the HTML as plain text."""

    text = text_html.replace("<br>", "\n").replace("</p><p>", "\n\n")
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _match(row: dict[str, Any], key: str, operator: str, value: Any) -> bool:
    actual = row.get(key)
    if operator == "=":
        return actual == value
    if operator == "in":
        return actual in value
    if operator == "<=":
        return str(actual) <= str(value)
    if operator == ">=":
        return str(actual) >= str(value)
    if operator == ">":
        return str(actual) > str(value)
    if operator == "!=":
        return actual != value
    raise AssertionError(f"unsupported filter operator {operator}")


def raven_conversation(fake: FakeFrappe, *, members: tuple[str, ...] = (STUDENT, ASSISTANT)) -> None:
    """One student-assistant DM with three text messages and one image."""

    fake.put(
        "Raven Channel",
        {
            "name": CHANNEL,
            "is_direct_message": 1,
            "creation": "2026-10-29 09:00:00.000000",
            "last_message_timestamp": "2026-10-29 09:03:00.000000",
        },
    )
    for index, member in enumerate(members):
        fake.put("Raven Channel Member", {"name": f"member-{index}", "channel_id": CHANNEL, "user_id": member})
    message(fake, "q1", STUDENT, "2026-10-29 09:01:00.000000", "ما هو القلب؟")
    message(fake, "a1", ASSISTANT, "2026-10-29 09:02:00.000000", "القلب عضو عضلي.")
    message(fake, "q2", STUDENT, "2026-10-29 09:03:00.000000", "وما وظيفته؟")
    fake.put(
        "Raven Message",
        {
            "name": "img1",
            "owner": STUDENT,
            "creation": "2026-10-29 09:03:30.000000",
            "modified": "2026-10-29 09:03:30.000000",
            "channel_id": CHANNEL,
            "text": None,
            "content": None,
            "message_type": "Image",
            "file": "/private/files/heart.png",
            "is_edited": 0,
        },
    )
    fake.files["/private/files/heart.png"] = PNG


def message(fake: FakeFrappe, name: str, owner: str, creation: str, content: str, **extra: Any) -> dict[str, Any]:
    return fake.put(
        "Raven Message",
        {
            "name": name,
            "owner": owner,
            "creation": creation,
            "modified": creation,
            "channel_id": CHANNEL,
            "text": f"<p>{content}</p>",
            "content": content,
            "message_type": "Text",
            "is_edited": 0,
            "is_reply": 0,
            "linked_message": None,
            **extra,
        },
    )
