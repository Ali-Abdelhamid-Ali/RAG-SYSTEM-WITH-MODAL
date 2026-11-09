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
    #: 2026-11-09: threads the assistant opened (``create_thread``), in order.
    threads_created: list[str] = field(default_factory=list)

    def put(self, doctype: str, document: dict[str, Any]) -> dict[str, Any]:
        self.documents.setdefault(doctype, {})[document["name"]] = document
        if doctype == "Raven Message":
            # Raven moves the channel's ``last_message_timestamp`` on every new message.
            channel = self.documents.get("Raven Channel", {}).get(document.get("channel_id"))
            if channel is not None and str(document.get("creation")) > str(channel.get("last_message_timestamp") or ""):
                channel["last_message_timestamp"] = document.get("creation")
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
        if path == "/api/method/raven.api.raven_channel.get_all_channels":
            self._require(auth, ASSISTANT_KEY)
            return httpx.Response(200, json={"message": {"channels": [], "dm_channels": self._assistant_dms()}})
        if path == "/api/method/raven.api.threads.get_all_threads" and request.method == "GET":
            self._require(auth, ASSISTANT_KEY)
            return self._all_threads(request.url.params)
        if path == "/api/method/raven.api.threads.create_thread" and request.method == "POST":
            self._require(auth, ASSISTANT_KEY)
            return self._create_thread(json.loads(request.content or b"{}").get("message_id", ""))
        if path == "/api/method/raven.api.threads.get_thread_details" and request.method == "GET":
            self._require(auth, ASSISTANT_KEY)
            return self._thread_details(request.url.params.get("thread_id", ""))
        if path == "/api/method/raven.api.chat_stream.get_messages":
            self._require(auth, ASSISTANT_KEY)
            return self._channel_messages(json.loads(request.content or b"{}"))
        if path == "/api/method/raven.api.chat_stream.get_older_messages":
            self._require(auth, ASSISTANT_KEY)
            return self._older_messages(json.loads(request.content or b"{}"))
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
        return httpx.Response(200, json={"data": self._list(self._raven_scoped(doctype, rows.values()), request)})

    # -- Raven's own permission rules (raven/permissions.py) ------------------

    def _raven_scoped(self, doctype: str, rows: Any) -> list[dict[str, Any]]:
        """What Raven's permission query conditions leave of a ``get_list`` for the assistant.

        ``Raven Message`` and ``Raven Channel`` lists keep only the caller's own
        rows, ``Raven Channel Member`` only the caller's own membership.
        """

        if doctype in {"Raven Message", "Raven Channel"}:
            return [row for row in rows if row.get("owner") == ASSISTANT]
        if doctype == "Raven Channel Member":
            return [row for row in rows if row.get("user_id") == ASSISTANT]
        return list(rows)

    def _is_member(self, channel_id: str) -> bool:
        return any(
            row.get("channel_id") == channel_id and row.get("user_id") == ASSISTANT
            for row in self.documents.get("Raven Channel Member", {}).values()
        )

    def _assistant_dms(self) -> list[dict[str, Any]]:
        """``get_all_channels``'s ``dm_channels``: the assistant's DMs, latest activity first."""

        channels = [
            dict(channel) for channel in self.documents.get("Raven Channel", {}).values()
            if channel.get("is_direct_message") and self._is_member(channel["name"])
        ]
        channels.sort(key=lambda channel: str(channel.get("last_message_timestamp") or ""), reverse=True)
        return channels

    def _all_threads(self, params: Any) -> httpx.Response:
        """``threads.get_all_threads``: threads the assistant is a member of, latest activity first.

        Like Raven: filtered by ``is_ai_thread``, paged by ``start_after``/``limit``;
        each row carries its root message's ``channel_id`` (the parent channel).
        """

        is_ai = int(params.get("is_ai_thread", "0"))
        messages = self.documents.get("Raven Message", {})
        rows = [
            {
                "name": channel["name"], "is_dm_thread": channel.get("is_dm_thread", 0),
                "is_ai_thread": channel.get("is_ai_thread", 0),
                "last_message_timestamp": channel.get("last_message_timestamp"),
                "thread_message_id": channel["name"],
                "channel_id": (messages.get(channel["name"]) or {}).get("channel_id"),
            }
            for channel in self.documents.get("Raven Channel", {}).values()
            if channel.get("is_thread") and int(channel.get("is_ai_thread", 0)) == is_ai
            and self._is_member(channel["name"])
        ]
        rows.sort(key=lambda row: str(row.get("last_message_timestamp") or ""), reverse=True)
        start, limit = int(params.get("start_after", "0")), int(params.get("limit", "10"))
        return httpx.Response(200, json={"message": rows[start:start + limit]})

    def _create_thread(self, message_id: str) -> httpx.Response:
        """``threads.create_thread`` as the assistant (Raven 3 ``fac2b92``).

        The thread channel is named after the message (a second call is a
        duplicate), its creator is the caller, the message's author joins in a
        DM, and the message gets ``is_thread=1`` (its ``modified`` moves).
        """

        root = self.documents.get("Raven Message", {}).get(message_id)
        if root is None:
            return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
        if message_id in self.documents.get("Raven Channel", {}):
            return httpx.Response(409, json={"exc_type": "DuplicateEntryError"})
        parent = self.documents["Raven Channel"][root["channel_id"]]
        self.put("Raven Channel", {
            "name": message_id, "channel_name": message_id, "type": "Private", "is_thread": 1,
            "is_dm_thread": parent.get("is_direct_message", 0), "is_ai_thread": 0, "is_direct_message": 0,
            "is_self_message": 0, "owner": ASSISTANT, "creation": self.edit_timestamp(), "last_message_timestamp": None,
        })
        for user in dict.fromkeys((ASSISTANT, root["owner"])):
            self.put("Raven Channel Member", {
                "name": f"{message_id}-member-{user}", "channel_id": message_id, "user_id": user,
            })
        root["is_thread"] = 1
        root["modified"] = self.edit_timestamp()
        self.threads_created.append(message_id)
        return httpx.Response(200, json={"message": {"channel_id": root["channel_id"], "thread_id": message_id}})

    def _thread_details(self, thread_id: str) -> httpx.Response:
        if thread_id not in self.documents.get("Raven Message", {}):
            return httpx.Response(403, json={"exc_type": "PermissionError"})
        members = {
            row["user_id"]: {"name": row["name"], "user_id": row["user_id"]}
            for row in self.documents.get("Raven Channel Member", {}).values() if row.get("channel_id") == thread_id
        }
        return httpx.Response(200, json={"message": {"members": members, "message_count": 0}})

    def _channel_messages(self, body: dict[str, Any]) -> httpx.Response:
        """``chat_stream.get_messages``: newest first; with ``base_message`` half on each side of it."""

        channel_id = body.get("channel_id")
        if not self._is_member(channel_id):
            return httpx.Response(403, json={"exc_type": "PermissionError"})
        limit = int(body.get("limit", 20))
        rows = sorted(
            (row for row in self.documents.get("Raven Message", {}).values() if row.get("channel_id") == channel_id),
            key=lambda row: (str(row.get("creation")), str(row.get("name"))),
        )
        base = body.get("base_message")
        if base is not None and any(row["name"] == base for row in rows):
            index = next(position for position, row in enumerate(rows) if row["name"] == base)
            half = max(limit // 2, 1)
            window = rows[max(0, index - half):index + half]
        else:
            window = rows[-limit:]
        return httpx.Response(200, json={"message": {"messages": list(reversed(window)), "has_old_messages": False}})

    def _older_messages(self, body: dict[str, Any]) -> httpx.Response:
        """``chat_stream.get_older_messages``: up to ``limit`` before ``from_message``, newest first."""

        channel_id = body.get("channel_id")
        if not self._is_member(channel_id):
            return httpx.Response(403, json={"exc_type": "PermissionError"})
        rows = sorted(
            (row for row in self.documents.get("Raven Message", {}).values() if row.get("channel_id") == channel_id),
            key=lambda row: (str(row.get("creation")), str(row.get("name"))),
        )
        names = [row["name"] for row in rows]
        index = names.index(body["from_message"]) if body.get("from_message") in names else 0
        older = rows[max(0, index - int(body.get("limit", 20))):index]
        return httpx.Response(200, json={"message": {"messages": list(reversed(older)), "has_old_messages": False}})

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
        linked = body.get("linked_message")
        if linked and (self.documents.get("Raven Message", {}).get(linked) or {}).get("channel_id") != body["channel_id"]:
            # Raven's ``validate_linked_message``: a reply links only within its channel.
            return httpx.Response(417, json={"exc_type": "ValidationError"})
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
    if operator == "is" and value in {"set", "not set"}:
        return bool(actual) == (value == "set")
    raise AssertionError(f"unsupported filter operator {operator}")


def raven_conversation(fake: FakeFrappe, *, members: tuple[str, ...] = (STUDENT, ASSISTANT)) -> None:
    """One student-assistant DM with three text messages and one image."""

    fake.put(
        "Raven Channel",
        {
            "name": CHANNEL,
            "is_direct_message": 1,
            "is_self_message": 0,
            # Raven 2.6+: the DM's two members, whatever Raven Channel Member holds.
            "dm_user_1": members[0],
            "dm_user_2": members[-1],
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


def raven_thread(
    fake: FakeFrappe, root: str, *, members: tuple[str, ...] = (STUDENT, ASSISTANT), is_ai_thread: int = 0,
    is_dm_thread: int = 1, owner: str = STUDENT,
) -> str:
    """A thread the student opened on message ``root`` of the DM (Raven 3 ``create_thread``).

    The thread channel is named after the root message, is a private
    ``is_thread`` channel with ``is_dm_thread`` set, and holds the student and
    the DM peer as members; the root message gets ``is_thread=1``.
    """

    fake.put("Raven Channel", {
        "name": root, "channel_name": root, "type": "Private", "is_thread": 1, "is_dm_thread": is_dm_thread,
        "is_ai_thread": is_ai_thread, "is_direct_message": 0, "is_self_message": 0, "owner": owner,
        "creation": "2026-10-29 09:05:00.000000", "last_message_timestamp": None,
    })
    for index, member in enumerate(members):
        fake.put("Raven Channel Member", {"name": f"{root}-member-{index}", "channel_id": root, "user_id": member})
    fake.documents["Raven Message"][root]["is_thread"] = 1
    return root
