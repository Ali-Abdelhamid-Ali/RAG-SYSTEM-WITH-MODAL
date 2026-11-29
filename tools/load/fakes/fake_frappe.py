"""Stateful, isolated Raven 3 load fixture; never point real users at this service.

Supersedes the 2026-11-17 empty-Raven fixture. No real credentials are required.
The synchronous dispatch core also serves httpx.MockTransport contract tests.
"""
from __future__ import annotations

import asyncio
import base64
import html
import json
import math
import os
import random
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response


@dataclass(frozen=True)
class Settings:
    delay_ms: float = 40
    rate_429: float = 0
    rate_503: float = 0
    max_running: int = 200
    assistant: str = "assistant@load-test.invalid"
    courses: tuple[str, ...] = ("anatomy",)
    client_id: str = "eye_college_mobile"
    #: Real Frappe returns naive timestamps in the site's time zone (FRAPPE_REST_SITE_TIMEZONE), not UTC.
    timezone: str = "Africa/Khartoum"

    def __post_init__(self):
        ZoneInfo(self.timezone)
        if not math.isfinite(self.delay_ms) or self.delay_ms < 0 or self.max_running < 1 or not 0 <= self.rate_429 <= 1 or not 0 <= self.rate_503 <= 1 or self.rate_429 + self.rate_503 > 1:
            raise ValueError("invalid fake Frappe latency/capacity/failure settings")
        if not self.assistant.endswith(".invalid") or not self.courses:
            raise ValueError("fake identities must use .invalid and have courses")

    @classmethod
    def environment(cls):
        return cls(delay_ms=float(os.getenv("FAKE_FRAPPE_MS", "40")), rate_429=float(os.getenv("FAKE_FRAPPE_429_RATE", "0")),
                   rate_503=float(os.getenv("FAKE_FRAPPE_503_RATE", "0")), max_running=int(os.getenv("FAKE_FRAPPE_MAX_RUNNING", "200")),
                   assistant=os.getenv("FAKE_FRAPPE_ASSISTANT", "assistant@load-test.invalid"),
                   courses=tuple(filter(None, os.getenv("FAKE_FRAPPE_COURSES", "anatomy").split(","))),
                   client_id=os.getenv("FAKE_FRAPPE_CLIENT_ID", "eye_college_mobile"),
                   timezone=os.getenv("FAKE_FRAPPE_TIMEZONE", "Africa/Khartoum"))


def student_user(student: str) -> str:
    if student == "moderator":
        return "moderator@load-test.invalid"
    value = student.removeprefix("lt-").removeprefix("s").removesuffix("@load-test.invalid")
    if not value.isdigit():
        raise ValueError("student must be N, sN or lt-N")
    return f"s{value}@load-test.invalid"


def match(row, clause):
    key, op, value = clause[-3:]
    actual = row.get(key)
    if op == "=":
        return actual == value
    if op == "!=":
        return actual != value
    if op == "in":
        return actual in value
    if op == "not in":
        return actual not in value
    if op == "is":
        return bool(actual) == (value == "set")
    left, right = str(actual or ""), str(value)
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    raise ValueError("unsupported filter")


class RavenState:
    def __init__(self, settings=None):
        self.settings = settings or Settings.environment()
        self.reset()

    def reset(self):
        self.docs = {name: {} for name in ("Raven Channel", "Raven Channel Member", "Raven Message", "File")}
        self.files = {}
        self.channel_rows = defaultdict(list)
        self.control_events = defaultdict(list)
        self.latest_events = {}
        self.parents = {}
        self.event_sequence = 0
        self.calls = Counter()
        self.sequence = 0
        self.running = 0
        self.saturated = 0
        self.started = time.monotonic()
        self.put("User", {"name": self.settings.assistant, "enabled": 1, "roles": [{"role": "Raven User"}]})
        for course in self.settings.courses:
            chapter, lesson = f"{course}-chapter-1", f"{course}-lesson-1"
            self.put("LMS Course", {"name": course, "title": course, "published": 1, "upcoming": 0, "modified": self.stamp(), "chapters": [{"chapter": chapter, "idx": 1}]})
            self.put("Course Chapter", {"name": chapter, "title": "Introduction", "course": course, "modified": self.stamp(), "is_scorm_package": 0, "lessons": [{"lesson": lesson, "idx": 1}]})
            self.put("Course Lesson", {"name": lesson, "title": "Anatomy of the eye", "course": course, "chapter": chapter, "modified": self.stamp(), "is_scorm_package": 0,
                                       "body": "The cornea refracts light. القرنية تكسر الضوء.", "content": "The cornea refracts light."})
            content = b"The cornea refracts light. The lens focuses light onto the retina. " * 12
            url = f"/private/files/{course}-notes.txt"
            self.files[url] = content
            self.put("File", {"name": f"{course}-notes", "file_url": url, "file_name": f"{course}-notes.txt", "file_size": len(content),
                "is_folder": 0, "is_private": 1, "modified": self.stamp(), "attached_to_doctype": "Course Lesson", "attached_to_name": lesson,
                "attached_to_field": "body"})

    def put(self, doctype, doc):
        self.docs.setdefault(doctype, {})[doc["name"]] = doc
        return doc

    def stamp(self):
        return datetime.now(UTC).astimezone(ZoneInfo(self.settings.timezone)).strftime("%Y-%m-%d %H:%M:%S.%f")

    def ensure(self, student):
        user = student_user(student)
        if user not in self.docs.get("User", {}):
            roles = ["LMS Student", "Student", "Raven User"]
            if user.startswith("moderator@"):
                roles.append("Moderator")
            self.put("User", {"name": user, "email": user, "enabled": 1, "roles": [{"role": r} for r in roles]})
            self.put("Student", {"name": f"student-{user}", "user": user, "enabled": 1})
            for course in self.settings.courses:
                self.put("LMS Enrollment", {"name": f"{user}:{course}", "member": user, "course": course, "progress": 0})
            channel = f"{user} _ {self.settings.assistant}"
            self.put("Raven Channel", {"name": channel, "type": "Private", "is_direct_message": 1, "is_self_message": 0,
                                      "dm_user_1": user, "dm_user_2": self.settings.assistant, "creation": self.stamp(), "last_message_timestamp": None})
            for member in (user, self.settings.assistant):
                self.put("Raven Channel Member", {"name": f"{channel}:{member}", "channel_id": channel, "user_id": member})
        return user, f"{user} _ {self.settings.assistant}"

    def record(self, doc):
        self.event_sequence += 1
        dm = self.parents.get(doc["channel_id"], doc["channel_id"])
        event = {**doc, "load_sequence": self.event_sequence, "edited": bool(doc.get("is_edited"))}
        self.control_events[dm].append(event)
        self.latest_events[doc["name"]] = event

    def message(self, channel, owner, body):
        if channel not in self.docs.get("Raven Channel", {}):
            raise KeyError(channel)
        self.sequence += 1
        stamp = self.stamp()
        text = body.get("text", "")
        doc = self.put("Raven Message", {"name": f"msg-{self.sequence:09d}", "owner": owner, "creation": stamp, "modified": stamp,
            "channel_id": channel, "text": text, "content": html.unescape(re.sub(r"<[^>]+>", "", text)),
            "message_type": body.get("message_type", "Text"), "file": body.get("file"), "message_batch_id": body.get("message_batch_id"),
            "is_edited": 0, "is_thread": 0, "is_reply": body.get("is_reply", 0), "linked_message": body.get("linked_message"),
            "json": json.dumps(body["json_content"]) if body.get("json_content") is not None else None})
        self.docs["Raven Channel"][channel]["last_message_timestamp"] = stamp
        self.channel_rows[channel].append(doc)
        self.record(doc)
        return doc

    def edit(self, doc, body):
        stamp = self.stamp()
        if stamp <= doc["modified"]:
            stamp = (datetime.fromisoformat(doc["modified"]) + timedelta(microseconds=1)).strftime("%Y-%m-%d %H:%M:%S.%f")
        doc.update(text=body["text"], content=html.unescape(re.sub(r"<[^>]+>", "", body["text"])), is_edited=1, modified=stamp)
        self.docs["Raven Channel"][doc["channel_id"]]["last_message_timestamp"] = doc["modified"]
        self.record(doc)
        return doc

    def thread(self, root_id):
        root = self.docs["Raven Message"][root_id]
        if root_id in self.docs["Raven Channel"]:
            return httpx.Response(409, json={"exc_type": "DuplicateEntryError"})
        self.put("Raven Channel", {"name": root_id, "channel_name": root_id, "type": "Private", "owner": self.settings.assistant,
            "is_thread": 1, "is_dm_thread": 1, "is_ai_thread": 0, "is_direct_message": 0, "is_self_message": 0,
            "creation": self.stamp(), "last_message_timestamp": root["modified"]})
        self.parents[root_id] = root["channel_id"]
        parent = self.docs["Raven Channel"][root["channel_id"]]
        for user in (parent["dm_user_1"], self.settings.assistant):
            self.put("Raven Channel Member", {"name": f"{root_id}:{user}", "channel_id": root_id, "user_id": user})
        root.update(is_thread=1, modified=self.stamp())
        self.record(root)
        return httpx.Response(200, json={"message": {"channel_id": root["channel_id"], "thread_id": root_id}})

    def fixture(self, name):
        """The k6 data fixture, or a generated one when the fakes run outside the repository (the rig mounts /fakes only)."""

        root = Path(os.getenv("FAKE_FRAPPE_FIXTURES", Path(__file__).parents[1] / "k6/lib/data"))
        path = root / name
        if path.is_file():
            return path.read_bytes()
        if name.lower().endswith((".png", ".jpg", ".jpeg")):
            from io import BytesIO

            from PIL import Image, ImageDraw

            image = Image.new("RGB", (256, 256), (245, 245, 245))
            ImageDraw.Draw(image).ellipse((48, 48, 208, 208), outline=(40, 40, 40), width=6)
            out = BytesIO()
            image.save(out, format="PNG")
            return out.getvalue()
        return b"Load-test sample document: the cornea refracts light onto the retina.\n"

    def attachment(self, body):
        name = Path(body.get("filename", "image.png" if body.get("message_type") == "Image" else "sample.txt")).name
        content = base64.b64decode(body["base64"], validate=True) if body.get("base64") else self.fixture(name)
        url = f"/private/files/{self.sequence + 1}-{name}"
        self.files[url] = content
        self.put("File", {"name": url, "file_url": url, "file_name": name, "is_private": 1, "file_size": len(content)})
        return url

    def dispatch(self, req: httpx.Request):
        path, method = req.url.path, req.method
        normalized = re.sub(r"/_load/raven/messages/[^/]+", "/_load/raven/messages/{id}", path)
        normalized = re.sub(r"/_load/raven/dm/[^/]+/messages(?:/[^/]+)?", "/_load/raven/dm/{student}/messages", normalized)
        self.calls[f"{method} {normalized.split('/api/resource/')[-1].split('/')[0] if '/api/resource/' in path else normalized}"] += 1
        try:
            body = json.loads(req.content or b"{}") if "json" in req.headers.get("content-type", "application/json") else {}
            params = dict(req.url.params)
            if path == "/stats":
                return httpx.Response(200, json={"calls": dict(self.calls), "messages": len(self.docs.get("Raven Message", {})),
                    "running": self.running, "max_running": self.settings.max_running, "saturated": self.saturated,
                    "uptime_s": time.monotonic() - self.started})
            if path == "/_load/reset" and method == "POST":
                if self.running:
                    return httpx.Response(409, json={"error": "requests_running"})
                self.reset()
                return httpx.Response(200, json={"reset": True})
            if path.startswith("/_load/raven/messages/") and method == "GET":
                message_id = path.removeprefix("/_load/raven/messages/")
                return httpx.Response(200, json={"message": self.latest_events[message_id]})
            if path.startswith("/_load/raven/dm/"):
                parts = path.split("/")
                user, dm = self.ensure(parts[4])
                if method == "GET":
                    raw_after = params.get("after") or "0"
                    if raw_after.isdigit():
                        after = int(raw_after)
                    else:
                        # Legacy message-id cursors start after creation, never after
                        # its latest edit, so the edit of that same id is visible.
                        after = min(r["load_sequence"] for r in self.control_events[dm] if r["name"] == raw_after)
                    rows = [r for r in self.control_events[dm] if r["load_sequence"] > after]
                    return httpx.Response(200, json={"messages": rows, "cursor": str(self.event_sequence)})
                if method == "PUT":
                    doc = self.docs["Raven Message"][parts[6] if len(parts) > 6 else body["message_id"]]
                    if doc["owner"] != user:
                        return httpx.Response(404)
                    return httpx.Response(200, json={"message": self.edit(doc, body)})
                if method == "POST":
                    rows = []
                    batch = body.get("batch", [body])
                    batch_id = body.get("message_batch_id", f"batch-{self.sequence + 1}")
                    for item in batch:
                        item = dict(item)
                        item.setdefault("message_batch_id", batch_id)
                        if item.get("message_type") in ("Image", "File"):
                            item["file"] = self.attachment(item)
                        channel = item.get("thread_id", dm)
                        if channel != dm and not any(m["channel_id"] == channel and m["user_id"] == user for m in self.docs.get("Raven Channel Member", {}).values()):
                            return httpx.Response(404)
                        row = self.message(channel, user, item)
                        if item.get("thread"):
                            self.thread(row["name"])
                        rows.append(dict(row))
                    return httpx.Response(201, json={"messages": rows})
            if path.startswith(("/private/files/", "/files/")):
                return httpx.Response(200, content=self.files[path])
            if path.endswith("introspect_token") or path.endswith("get_logged_user"):
                token = parse_qs(req.content.decode()).get("token", [""])[0] if path.endswith("introspect_token") else req.headers.get("authorization", "").removeprefix("Bearer ")
                if token != "lt-moderator" and not re.fullmatch(r"lt-\d+", token):
                    return httpx.Response(200, json={"active": False}) if path.endswith("introspect_token") else httpx.Response(401)
                user, _ = self.ensure(token.removeprefix("lt-"))
                return httpx.Response(200, json={"active": True, "client_id": self.settings.client_id, "exp": int(time.time()) + 86400,
                    "email": user, "scope": "all openid"} if path.endswith("introspect_token") else {"message": user})
            if path.startswith("/api/resource/"):
                parts = path.removeprefix("/api/resource/").split("/", 1)
                doctype = parts[0]
                if len(parts) == 2:
                    doc = self.docs[doctype][parts[1]]
                    if method == "PUT" and doctype == "Raven Message":
                        if doc["owner"] != self.settings.assistant:
                            return httpx.Response(403)
                        self.edit(doc, body)
                    return httpx.Response(200, json={"data": doc})
                filters = json.loads(params.get("filters", "[]"))
                fields = json.loads(params.get("fields", '["name"]'))
                rows = [r for r in self.docs.get(doctype, {}).values() if all(match(r, f) for f in filters)]
                for clause in reversed(params.get("order_by", "name asc").split(",")):
                    key, direction = clause.strip().split()
                    rows.sort(key=lambda r: str(r.get(key) or ""), reverse=direction == "desc")
                start, limit = int(params.get("limit_start", "0")), int(params.get("limit_page_length", "20"))
                return httpx.Response(200, json={"data": [{k: r.get(k) for k in fields} if fields != ["*"] else r for r in rows[start:start + limit]]})
            name = path.split(".")[-1]
            if name == "get_all_channels":
                rows = [r for r in self.docs["Raven Channel"].values() if r.get("is_direct_message")]
                rows.sort(key=lambda r: str(r.get("last_message_timestamp") or ""), reverse=True)
                return httpx.Response(200, json={"message": {"channels": [], "dm_channels": rows}})
            if name == "send_message":
                linked = body.get("linked_message")
                if linked and self.docs["Raven Message"][linked]["channel_id"] != body["channel_id"]:
                    return httpx.Response(417, json={"exc_type": "ValidationError"})
                return httpx.Response(200, json={"message": self.message(body["channel_id"], self.settings.assistant, body)})
            if name == "create_thread":
                return self.thread(body["message_id"])
            if name == "get_all_threads":
                rows = [{**r, "thread_message_id": r["name"], "channel_id": self.docs["Raven Message"][r["name"]]["channel_id"]}
                        for r in self.docs["Raven Channel"].values() if r.get("is_thread") and r.get("is_ai_thread", 0) == int(params.get("is_ai_thread", "0"))]
                rows.sort(key=lambda r: str(r.get("last_message_timestamp") or ""), reverse=True)
                start, limit = int(params.get("start_after", "0")), int(params.get("limit", "10"))
                return httpx.Response(200, json={"message": rows[start:start + limit]})
            if name == "get_thread_details":
                members = {r["user_id"]: r for r in self.docs["Raven Channel Member"].values() if r["channel_id"] == params["thread_id"]}
                return httpx.Response(200, json={"message": {"members": members}})
            if name in ("get_messages", "get_older_messages"):
                rows = sorted(self.channel_rows[body["channel_id"]], key=lambda r: (r["creation"], r["name"]))
                limit = int(body.get("limit", 50))
                names = [r["name"] for r in rows]
                if name == "get_older_messages":
                    index = names.index(body["from_message"]) if body.get("from_message") in names else 0
                    window = rows[max(0, index-limit):index]
                elif body.get("base_message") in names:
                    index = names.index(body["base_message"])
                    half = max(limit // 2, 1)
                    window = rows[max(0, index-half):index+half]
                else:
                    window = rows[-limit:]
                return httpx.Response(200, json={"message": {"messages": list(reversed(window)), "has_old_messages": bool(window and rows.index(window[0]) > 0)}})
            return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
        except (KeyError, StopIteration, FileNotFoundError):
            return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
        except (ValueError, TypeError):
            return httpx.Response(417, json={"exc_type": "ValidationError"})


def create_app(settings=None):
    app = FastAPI()
    state = RavenState(settings)
    app.state.raven = state

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def serve(path: str, request: Request):
        controlled = path.startswith("_load/") or path == "stats"
        if not controlled:
            if state.running >= state.settings.max_running:
                state.saturated += 1
                return Response(status_code=503, headers={"Retry-After": "1"})
            draw = random.random()
            code = 429 if draw < state.settings.rate_429 else 503 if draw < state.settings.rate_429 + state.settings.rate_503 else None
            if code:
                state.calls[f"injected_{code}"] += 1
                return Response(status_code=code, headers={"Retry-After": "1"})
        state.running += int(not controlled)
        try:
            if not controlled:
                await asyncio.sleep(state.settings.delay_ms / 1000)
            req = httpx.Request(request.method, str(request.url), headers=dict(request.headers), content=await request.body())
            result = state.dispatch(req)
            return Response(result.content, status_code=result.status_code, headers=dict(result.headers))
        finally:
            state.running -= int(not controlled)

    return app


app = create_app()
