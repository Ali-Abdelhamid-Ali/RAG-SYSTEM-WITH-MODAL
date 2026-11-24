"""One end-to-end check of the assistant, the way the app and Raven use it, printed as a PASS/FAIL table.

Run the same script against the local stack and against production (2026-11-04):
it signs the test student in exactly like the mobile app (Frappe login, then
OAuth ``authorize``/``approve`` and ``get_token`` with PKCE for the public
``eye_college_mobile`` client), then walks every mobile feature, and -- with
``--raven`` -- sends the bot a DM as that student and waits for the reply.

Secrets: the student's ``email:password`` is read from ``--credentials`` (a
0600 file) and the token lives in memory only.  Nothing secret, no e-mail and
no answer text is printed: one row per check, with the HTTP status, the turn
status and the ``request_id`` to trace it.  ``--no-gpu`` runs only the checks
that never reach the model (every refusal, the lists); everything else is a
paid model call, made once each.

Pacing (plan 1.8, 2026-11-10): the student may ask ``--rate-limit`` questions
per ``--rate-window`` seconds across both channels (``RAVEN_STUDENT_RATE_*``,
commands not counted).  One pacer, shared by the mobile and the Raven checks,
waits before every counted question until it fits the window (plus
``--pace-margin``), so a full run is never refused by its own limit.  A
question the limit still refuses (an earlier run in the same window) is its
own row, ``RATE_LIMITED`` with the ``Retry-After``: the mobile 429, or the
inbox's refusal notice in Raven (told by its reply key, not by its words).

USAGE::

    .venv/bin/python tools/dev/assistant_e2e.py --site https://motc.albasarcamp.org \\
        --api https://motc.albasarcamp.org/assistant-api --credentials <file> --course assistant-canary \\
        [--no-gpu] [--images] [--raven --bot assistant-bot@motc.albasarcamp.org] \\
        [--rate-limit 10 --rate-window 300 --pace-margin 2]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import io
import json
import re
import secrets
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx

if __package__ in (None, ""):  # ``python tools/dev/assistant_e2e.py``
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scr.integrations.frappe_rest.delivery import REPLY_KEY_FIELD  # noqa: E402
from scr.shared.question_rate_limit import QuestionRateLimitSettings  # noqa: E402

CLIENT_ID = "eye_college_mobile"
REDIRECT_URI = "eyecollege://callback"
SCOPES = "all openid"
POLL_SECONDS = 3.0
ANSWER_WAIT_SECONDS = 540.0
FILE_WAIT_SECONDS = 300.0
PLACEHOLDER_MARK = "⏳"
TIMEOUT_SECONDS = 60.0
#: The student's question limit (``RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW`` /
#: ``_WINDOW_SECONDS`` defaults); ``--pace-margin`` seconds are added to each wait.
DEFAULT_RATE_LIMIT = 10
DEFAULT_RATE_WINDOW_SECONDS = 300.0
DEFAULT_PACE_MARGIN_SECONDS = 2.0
#: The reply key the Raven inbox gives its refusal notice (``RavenInbox._skip_notice``:
#: ``notice-<message>-<revision>``); an answer's key is the job's reply id.
NOTICE_REPLY_KEY_PREFIX = "notice-"
#: The result of a question the limit refused.
RATE_LIMITED = "RATE_LIMITED"
#: The result of a Raven question refused for another reason (its own notice).
REFUSED = "REFUSED"
_TAG = re.compile(r"<[^>]+>")


@dataclass
class Report:
    rows: list[tuple[str, bool, str]] = field(default_factory=list)
    #: Rows the question limit refused (each also counts as not passed).
    rate_limited_rows: int = 0

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.rows.append((name, bool(ok), detail))
        print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}".rstrip(), flush=True)
        return bool(ok)

    def rate_limited(self, name: str, retry_after: str, detail: str = "") -> None:
        """A check the question limit stopped: not a pass, and not the feature failing."""

        self.rows.append((name, False, f"{RATE_LIMITED} Retry-After={retry_after} {detail}".rstrip()))
        self.rate_limited_rows += 1
        print(f"{RATE_LIMITED}  {name}  Retry-After={retry_after}  {detail}".rstrip(), flush=True)

    @property
    def passed(self) -> bool:
        return all(ok for _, ok, _ in self.rows)


class _Pacer:
    """Keep the asks under the student limit: at most ``limit`` per ``window`` seconds.

    ``wait()`` blocks (through the injected ``sleep``) until a new ask fits,
    plus ``margin`` seconds, records the ask, and returns the seconds waited.
    Shared by ``assistant_e2e`` (both channels) and ``assistant_eval``.
    """

    def __init__(self, *, limit: int, window_seconds: float, margin_seconds: float,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        if limit < 1 or window_seconds <= 0 or margin_seconds < 0:
            raise ValueError("pacer limit, window and margin are invalid")
        self._limit, self._window, self._margin = limit, window_seconds, margin_seconds
        self._clock, self._sleep = clock, sleep
        self._sent: list[float] = []

    def wait(self) -> float:
        started = self._clock()
        now = started
        self._sent = [moment for moment in self._sent if now - moment < self._window]
        if len(self._sent) >= self._limit:
            until = self._sent[len(self._sent) - self._limit] + self._window + self._margin
            if until > now:
                self._sleep(until - now)
                now = self._clock()
            self._sent = [moment for moment in self._sent if now - moment < self._window]
        self._sent.append(now)
        return round(max(now - started, 0.0), 3)


def limit_notice(limit: int, window_seconds: float) -> str | None:
    """The inbox's fixed reply to a question over this limit, or ``None`` when the server could not say it."""

    if not float(window_seconds).is_integer():
        return None
    try:
        return QuestionRateLimitSettings(limit_per_window=limit, window_seconds=int(window_seconds)).notice()
    except RuntimeError:
        return None


def _plain(text_html: str) -> str:
    """The reply's text without its HTML, whitespace collapsed."""

    return " ".join(html.unescape(_TAG.sub(" ", text_html or "")).split())


def raven_refusal(reply_json: Any, text_html: str, notice: str | None) -> str | None:
    """``RATE_LIMITED``/``REFUSED`` when a bot reply is the inbox's refusal notice, else ``None``.

    The notice is told by its reply key (``json_content``), never by the
    question's words; the limit's notice is then the one whose text is the
    limit's own fixed text.
    """

    if isinstance(reply_json, str):
        try:
            reply_json = json.loads(reply_json)
        except ValueError:
            return None
    key = reply_json.get(REPLY_KEY_FIELD) if isinstance(reply_json, dict) else None
    if not isinstance(key, str) or not key.startswith(NOTICE_REPLY_KEY_PREFIX):
        return None
    return RATE_LIMITED if notice is not None and _plain(text_html) == " ".join(notice.split()) else REFUSED


def _limited(report: Report, first: httpx.Response, request_id: str, *names: str) -> bool:
    """A mobile 429 to a question is the student's limit: one ``RATE_LIMITED`` row per check it stops."""

    if first.status_code != 429:
        return False
    retry = first.headers.get("Retry-After") or "?"
    for index, name in enumerate(names):
        report.rate_limited(name, retry, request_id if index == 0 else f"depends on {request_id}")
    return True


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _data(response: httpx.Response) -> dict[str, Any]:
    message = _json(response).get("message")
    return (message or {}).get("data") or {} if isinstance(message, dict) else {}


def _origin(url: str, name: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc or parts.query or parts.fragment:
        raise SystemExit(f"{name} must be an http(s) URL")
    return url.rstrip("/")


def _credentials(path: Path) -> tuple[str, str]:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        raise SystemExit("the credentials file cannot be read") from None
    user, _, password = raw.partition(":")
    if not user or not password:
        raise SystemExit("the credentials file must hold email:password")
    return user.strip(), password.strip()


# -- sign in like the app ----------------------------------------------------------


def student_session(site: str, user: str, password: str) -> httpx.Client:
    session = httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)
    response = session.post(site + "/api/method/login", data={"usr": user, "pwd": password})
    if response.status_code != 200:
        raise SystemExit(f"student login failed: HTTP {response.status_code}")
    return session


def mobile_token(session: httpx.Client, site: str) -> str:
    """OAuth code + PKCE for ``eye_college_mobile``, exactly the app's flow, in a signed-in session."""

    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    params = {"client_id": CLIENT_ID, "response_type": "code", "redirect_uri": REDIRECT_URI, "scope": SCOPES,
              "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    location = ""
    for path in ("/api/method/frappe.integrations.oauth2.authorize", "/api/method/frappe.integrations.oauth2.approve"):
        response = session.get(site + path, params=params)
        location = response.headers.get("location", "")
        if location.startswith(REDIRECT_URI):
            break
    query = parse_qs(urlsplit(location).query)
    if query.get("state", [""])[0] != state or not query.get("code"):
        raise SystemExit("the OAuth authorize step returned no code")
    response = session.post(site + "/api/method/frappe.integrations.oauth2.get_token", data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID, "code_verifier": verifier,
    })
    token = _json(response).get("access_token")
    if response.status_code != 200 or not isinstance(token, str):
        raise SystemExit(f"get_token failed: HTTP {response.status_code}")
    return token


# -- the mobile API -----------------------------------------------------------------


class Mobile:
    def __init__(self, api: str, token: str) -> None:
        self.api = api
        self.client = httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False,
                                   headers={"Authorization": f"Bearer {token}"})

    def get(self, path: str, **params: str) -> httpx.Response:
        return self.client.get(self.api + path, params=params or None)

    def ask(self, body: dict[str, Any], *, images: list[tuple[str, bytes]] | None = None) -> tuple[httpx.Response, str]:
        request_id = body.setdefault("request_id", str(uuid.uuid4()))
        body.setdefault("mode", "answer")
        if images is None:
            return self.client.post(self.api + "/v1/assistant/ask", json=body), request_id
        # One form field per value; a list (``lessons``, ``files``) repeats its field.
        form = {key: [str(item) for item in value] if isinstance(value, list) else str(value)
                for key, value in body.items()}
        files = [("image", (name, content, "application/octet-stream")) for name, content in images]
        return self.client.post(self.api + "/v1/assistant/ask", data=form, files=files), request_id

    def final(self, request_id: str, first: httpx.Response) -> dict[str, Any]:
        data, deadline = _data(first), time.monotonic() + ANSWER_WAIT_SECONDS
        while data.get("status") == "request_in_progress" and time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)
            response = self.get(f"/v1/assistant/turns/{request_id}")
            if response.status_code == 200:
                data = _data(response)
        return data


def _png(color: int) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("L", (256, 256), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _dicom() -> bytes:
    import numpy as np
    from pydicom.dataset import FileDataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage, generate_uid

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    dataset = FileDataset("e2e.dcm", {}, file_meta=meta, preamble=b"\0" * 128)
    dataset.SOPClassUID, dataset.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
    dataset.Modality, dataset.Rows, dataset.Columns = "OT", 128, 128
    dataset.SamplesPerPixel, dataset.PhotometricInterpretation = 1, "MONOCHROME2"
    dataset.BitsAllocated, dataset.BitsStored, dataset.HighBit, dataset.PixelRepresentation = 16, 12, 11, 0
    dataset.PixelData = (np.indices((128, 128)).sum(axis=0).astype("uint16") * 16).tobytes()
    buffer = io.BytesIO()
    dataset.save_as(buffer, enforce_file_format=True)
    return buffer.getvalue()


def run_mobile(report: Report, mobile: Mobile, *, course: str, gpu: bool, images: bool, question: str,
               pacer: _Pacer) -> None:
    anonymous = httpx.get(mobile.api + "/v1/assistant/status", timeout=TIMEOUT_SECONDS)
    report.check("status without a token -> 401", anonymous.status_code == 401
                 and _json(anonymous).get("exc_type") == "AuthenticationError", f"HTTP {anonymous.status_code}")
    bad = httpx.get(mobile.api + "/v1/assistant/status", headers={"Authorization": "Bearer not-a-token"},
                    timeout=TIMEOUT_SECONDS)
    report.check("status with a bad token -> 401", bad.status_code == 401, f"HTTP {bad.status_code}")
    status = mobile.get("/v1/assistant/status")
    report.check("status -> assistant_grounded true", status.status_code == 200
                 and _data(status).get("assistant_grounded") is True, f"HTTP {status.status_code}")
    unknown = mobile.get("/v1/assistant/no-such-path")
    report.check("unknown path -> 404 Frappe shape", unknown.status_code == 404
                 and _json(unknown).get("exc_type") == "DoesNotExistError", f"HTTP {unknown.status_code}")

    courses = mobile.get("/v1/assistant/courses")
    lines = _data(courses).get("courses") or []
    line = next((item for item in lines if item.get("course") == course), None)
    report.check("courses lists the course with title and chapter_count", courses.status_code == 200 and line is not None
                 and set(line) == {"course", "title", "chapter_count"} and line["chapter_count"] >= 1,
                 f"HTTP {courses.status_code}, {len(lines)} courses")
    lessons = mobile.get(f"/v1/assistant/courses/{quote(course, safe='')}/lessons")
    chapters = _data(lessons).get("chapters") or []
    names = [lesson for chapter in chapters for lesson in chapter.get("lessons", [])]
    with_material = [lesson["lesson"] for lesson in names if lesson.get("has_material")]
    report.check("lessons lists chapters and lessons in LMS order", lessons.status_code == 200 and bool(chapters)
                 and all(isinstance(c.get("chapter_number"), int) for c in chapters) and bool(with_material),
                 f"HTTP {lessons.status_code}, {len(chapters)} chapters, {len(names)} lessons")
    missing = mobile.get("/v1/assistant/courses/NO-SUCH-COURSE-E2E/lessons")
    report.check("lessons of an unknown course -> 404", missing.status_code == 404, f"HTTP {missing.status_code}")

    response, rid = mobile.ask({"course": "NO-SUCH-COURSE-E2E", "question": "e2e"})
    report.check("ask an unenrolled course -> 403", response.status_code == 403, f"HTTP {response.status_code} {rid}")
    response, rid = mobile.ask({"course": course, "question": "e2e", "material": "selection"})
    report.check("selection without lessons or files -> 417", response.status_code == 417, f"HTTP {response.status_code}")
    response, rid = mobile.ask({"course": course, "question": "e2e"},
                               images=[(f"{i}.png", _png(40 + i)) for i in range(5)])
    report.check("five images -> 417", response.status_code == 417, f"HTTP {response.status_code}")
    wrong = mobile.client.post(mobile.api + "/v1/assistant/files", data={"course": course, "request_id": str(uuid.uuid4())},
                               files=[("file", ("x.exe", b"MZ" + b"\0" * 64, "application/octet-stream"))])
    report.check("upload a refused type -> 417", wrong.status_code == 417, f"HTTP {wrong.status_code}")
    if not gpu:
        return

    # Student-modes plan 2026-11-09: no ``material`` is the model alone, so the
    # whole course is named explicitly.
    body = {"course": course, "question": question, "material": "course"}
    pacer.wait()
    first, rid = mobile.ask(dict(body))
    whole = ("ask the whole course -> answered with numbered citations",
             "a lesson citation carries the LMS lesson name and its numbers",
             "replaying the same request_id returns the same turn",
             "the same request_id with another selection -> 417")
    if not _limited(report, first, rid, *whole):
        data = mobile.final(rid, first)
        citations = data.get("citations") or []
        report.check(whole[0], data.get("status") == "answered"
                     and bool(citations) and citations[0].get("number") == 1
                     and citations[0].get("type") == "published_course_lesson", f"{data.get('status')} {rid}")
        lesson_cited = next((c for c in citations if c.get("lesson")), None)
        report.check(whole[1], lesson_cited is not None
                     and lesson_cited["lesson"] in [n["lesson"] for n in names]
                     and isinstance(lesson_cited.get("chapter_number"), int)
                     and isinstance(lesson_cited.get("lesson_number"), int),
                     str(lesson_cited and lesson_cited.get("lesson")))
        # A replay of an accepted request_id is not a new question: not paced.
        replay = mobile.client.post(mobile.api + "/v1/assistant/ask", json={**body, "request_id": rid, "mode": "answer"})
        report.check(whole[2], replay.status_code == 200
                     and _data(replay).get("turn_id") == data.get("turn_id"), f"HTTP {replay.status_code}")
        changed = mobile.client.post(mobile.api + "/v1/assistant/ask",
                                     json={**body, "request_id": rid, "mode": "answer", "material": "none"})
        report.check(whole[3], changed.status_code == 417, f"HTTP {changed.status_code}")

    name = "selection of one lesson cites only that lesson"
    pacer.wait()
    first, rid = mobile.ask({"course": course, "question": question, "material": "selection",
                             "lessons": [with_material[0]]})
    if not _limited(report, first, rid, name):
        data = mobile.final(rid, first)
        cited = {c.get("lesson") for c in data.get("citations") or []}
        report.check(name, data.get("status") in {"answered", "no_sources"}
                     and cited <= {with_material[0], None}, f"{data.get('status')} {rid}")
    name = "material none -> the model alone, no citations"
    pacer.wait()
    first, rid = mobile.ask({"course": course, "question": "What is the cornea?", "material": "none"})
    if not _limited(report, first, rid, name):
        data = mobile.final(rid, first)
        report.check(name, data.get("status") in {"answered", "no_sources"} and data.get("citations") == [],
                     f"HTTP {first.status_code} {_json(first).get('exc_type') or ''} {data.get('status')} {rid}")

    code = f"E2E-{secrets.token_hex(4).upper()}"
    note = f"Assistant end-to-end test note. The test code of this file is {code}.\n".encode()
    upload = mobile.client.post(mobile.api + "/v1/assistant/files", data={"course": course, "request_id": str(uuid.uuid4())},
                                files=[("file", ("e2e-note.txt", note, "text/plain"))])
    files = _data(upload).get("files") or []
    file_id = files[0]["file_id"] if upload.status_code == 202 and files else None
    report.check("upload a student file -> 202 processing", file_id is not None, f"HTTP {upload.status_code}")
    state, deadline = None, time.monotonic() + FILE_WAIT_SECONDS
    while file_id and time.monotonic() < deadline:
        listed = mobile.get("/v1/assistant/files", course=course, limit="50")
        state = next((row["status"] for row in _data(listed).get("files") or [] if row["file_id"] == file_id), None)
        if state in {"ready", "failed"}:
            break
        time.sleep(POLL_SECONDS * 3)
    report.check("the file becomes ready", state == "ready", str(state))
    if file_id and state == "ready":
        name = "a question on the file cites it as student_file with its file_id"
        pacer.wait()
        first, rid = mobile.ask({"course": course, "question": "What is the test code written in my file?",
                                 "material": "selection", "files": [file_id]})
        if not _limited(report, first, rid, name):
            data = mobile.final(rid, first)
            own = [c for c in data.get("citations") or [] if c.get("type") == "student_file"]
            report.check(name, data.get("status") == "answered" and bool(own) and own[0].get("file_id") == file_id
                         and code in (data.get("answer") or ""), f"{data.get('status')} {rid}")
    if file_id:
        deleted = mobile.client.delete(f"{mobile.api}/v1/assistant/files/{file_id}")
        report.check("delete the file -> 202 deleting", deleted.status_code == 202
                     and _data(deleted).get("status") == "deleting", f"HTTP {deleted.status_code}")
    foreign = mobile.client.delete(f"{mobile.api}/v1/assistant/files/{uuid.uuid4()}")
    report.check("delete a file that is not mine -> 404", foreign.status_code == 404, f"HTTP {foreign.status_code}")

    history = mobile.get("/v1/assistant/turns", course=course, limit="2")
    page = _data(history)
    report.check("history pages by course with next_before", history.status_code == 200
                 and len(page.get("turns") or []) == 2 and page.get("next_before"), f"HTTP {history.status_code}")

    # 2026-11-05: separate conversations, and the turn-analysis routes.
    conversation = str(uuid.uuid4())
    thanks = ("a thanks in a new conversation -> a short reply, no citations, no source footer",
              "the conversations list shows the new conversation")
    pacer.wait()
    first, rid = mobile.ask({"course": course, "question": "شكرا جدا", "conversation_id": conversation})
    if not _limited(report, first, rid, *thanks):
        data = mobile.final(rid, first)
        report.check(thanks[0], data.get("status") in {"answered", "no_sources"} and data.get("citations") == []
                     and "علم" not in (data.get("answer") or "")[-120:] and len(data.get("answer") or "") < 400,
                     f"{data.get('status')} {rid}")
        listed = mobile.get("/v1/assistant/conversations", course=course, limit="20")
        rows = _data(listed).get("conversations") or []
        report.check(thanks[1], listed.status_code == 200
                     and any(row.get("conversation_id") == conversation for row in rows), f"HTTP {listed.status_code}")
    name = "a question about an image that was not sent -> the model's own reply"
    pacer.wait()
    first, rid = mobile.ask({"course": course, "question": "ايه التشخيص من الصورة اللي بعتها؟",
                             "conversation_id": conversation})
    if not _limited(report, first, rid, name):
        data = mobile.final(rid, first)
        # Student-modes plan 2026-11-09 (owner): no fixed reply; the model itself
        # says no image came with the message.
        report.check(name, data.get("status") == "answered" and bool(data.get("answer")), f"{data.get('status')} {rid}")

    if images:
        for label, payload in (("one PNG image", [("xray.png", _png(120))]),
                               ("four images", [(f"{i}.png", _png(60 + 30 * i)) for i in range(4)]),
                               ("one PNG image and no material", [("plain.png", _png(150))])):
            name = f"ask with {label} -> answered"
            pacer.wait()
            first, rid = mobile.ask({"course": course, "question": "Describe this image."}, images=payload)
            if not _limited(report, first, rid, name):
                data = mobile.final(rid, first)
                report.check(name, first.status_code == 200 and data.get("status") == "answered",
                             f"HTTP {first.status_code} {data.get('status')} {rid}")
        # 2026-11-16 (owner): question images are PNG or JPEG only, the formats the model reads.
        name = "ask with a DICOM image -> refused 417 (PNG or JPEG only)"
        pacer.wait()
        first, rid = mobile.ask({"course": course, "question": "Describe this image."},
                                images=[("slice.dcm", _dicom())])
        report.check(name, first.status_code == 417, f"HTTP {first.status_code} {rid}")


# -- Raven, as the student -----------------------------------------------------------


def run_raven(report: Report, session: httpx.Client, site: str, *, bot: str, course_title: str, question: str,
              pacer: _Pacer, notice: str | None, window_seconds: float) -> None:
    def call(method: str, name: str, **payload: Any) -> Any:
        url = f"{site}/api/method/{name}"
        response = session.post(url, json=payload) if method == "POST" else session.get(url, params=payload)
        return response.status_code, _json(response).get("message")

    status, channel = call("POST", "raven.api.raven_channel.create_direct_message_channel", user_id=bot)
    if not report.check("the student opens a DM with the bot", status == 200 and isinstance(channel, str), f"HTTP {status}"):
        return

    def bot_row(message_id: str, *, final: bool, in_channel: str | None = None) -> dict[str, Any] | None:
        deadline = time.monotonic() + (ANSWER_WAIT_SECONDS if final else 120.0)
        while time.monotonic() < deadline:
            _, page = call("GET", "raven.api.chat_stream.get_messages", channel_id=in_channel or channel, limit=20,
                           update_last_visit="false")
            rows = page.get("messages") if isinstance(page, dict) else page
            for row in rows or []:
                if row.get("owner") == bot and row.get("linked_message") == message_id:
                    if not final or PLACEHOLDER_MARK not in (row.get("text") or ""):
                        return row
            time.sleep(POLL_SECONDS)
        return None

    def bot_reply_to(message_id: str, *, final: bool, in_channel: str | None = None) -> str | None:
        row = bot_row(message_id, final=final, in_channel=in_channel)
        return (row.get("text") or "") if row is not None else None

    def refusal(row: dict[str, Any]) -> str | None:
        """The refusal kind of a final bot reply, from its reply key (read from the message when the page lacks it)."""

        reply_json = row.get("json")
        if "json" not in row and row.get("name"):
            _, value = call("GET", "frappe.client.get_value", doctype="Raven Message", filters=row["name"],
                            fieldname="json")
            reply_json = value.get("json") if isinstance(value, dict) else None
        return raven_refusal(reply_json, row.get("text") or "", notice)

    def answered(name: str, row: dict[str, Any] | None, ok: Callable[[str], bool]) -> None:
        """One question's row: ``RATE_LIMITED``/``REFUSED`` for the inbox's notice, else ``ok`` on its text."""

        kind = refusal(row) if row is not None else None
        if kind == RATE_LIMITED:
            report.rate_limited(name, f"<={int(window_seconds)}s", "Raven limit notice")
        elif kind == REFUSED:
            report.check(name, False, f"{REFUSED}: the inbox's refusal notice")
        else:
            report.check(name, row is not None and ok(row.get("text") or ""), "")

    def send(text: str, in_channel: str | None = None) -> str | None:
        status, message = call("POST", "raven.api.raven_message.send_message", channel_id=in_channel or channel, text=text)
        return message.get("name") if status == 200 and isinstance(message, dict) else None

    # Commands are not questions (not counted by the limit): only questions wait for the pacer.
    sent = send("/مواد")
    menu = bot_reply_to(sent, final=True) if sent else None
    report.check("/مواد lists the courses", bool(menu) and course_title in (menu or ""), "menu received" if menu else "")
    number = None
    for line in (menu or "").replace("<br>", "\n").replace("</p>", "\n").splitlines():
        text = line.split(">")[-1].strip()
        if course_title in text and "." in text:
            number = text.split(".", 1)[0].strip()
    sent = send(f"/مادة {number}") if number else None
    chosen = bot_reply_to(sent, final=True) if sent else None
    report.check("/مادة picks the course", bool(chosen), f"number {number}")
    pacer.wait()
    sent = send(question)
    placeholder = bot_reply_to(sent, final=False) if sent else None
    report.check("a question gets the ⏳ placeholder", bool(placeholder), "")
    answered("the placeholder becomes the final answer with sources",
             bot_row(sent, final=True) if sent else None, lambda text: "المصادر" in text)

    # 2026-11-05: the material commands, answered before memory and the model.
    for command, expect in (("/دروس", ("/درس", "مفيش دروس")), ("/ملفاتي", ("ملف",))):
        sent = send(command)
        reply = bot_reply_to(sent, final=True) if sent else None
        report.check(f"{command} answers with a list or how to use it",
                     bool(reply) and any(text in (reply or "") for text in expect),
                     (reply or "")[:60].replace("\n", " "))
    # A thread of the DM is its own conversation, answered inside the thread.
    # The thread's root is a question too (the bot answers it): it is paced.
    pacer.wait()
    root = send("سؤال جديد في thread")
    status, made = call("POST", "raven.api.threads.create_thread", message_id=root) if root else (0, None)
    thread = made.get("thread_id") if isinstance(made, dict) else made if isinstance(made, str) else None
    if report.check("the student opens a thread in the DM", status == 200 and isinstance(thread, str), f"HTTP {status}"):
        pacer.wait()
        sent = send(question, in_channel=thread)
        answered("a question inside the thread is answered inside it",
                 bot_row(sent, final=True, in_channel=thread) if sent else None, bool)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site", required=True, help="the Frappe site origin")
    parser.add_argument("--api", required=True, help="the assistant API base (production: <site>/assistant-api)")
    parser.add_argument("--credentials", type=Path, required=True, help="0600 file with the test student's email:password")
    parser.add_argument("--course", required=True, help="an LMS course the test student is enrolled in")
    parser.add_argument("--question", default="What is the code written in the Assistant Canary lesson?",
                        help="a question the course's material answers (the default fits assistant-canary)")
    parser.add_argument("--no-gpu", action="store_true", help="only checks that never reach the model")
    parser.add_argument("--images", action="store_true", help="also ask with one PNG and four images, and check a DICOM is refused")
    parser.add_argument("--raven", action="store_true", help="also DM the bot in Raven as the student")
    parser.add_argument("--bot", help="the bot's user e-mail (with --raven)")
    parser.add_argument("--rate-limit", type=int, default=DEFAULT_RATE_LIMIT,
                        help="questions the student may ask per window, both channels together")
    parser.add_argument("--rate-window", type=float, default=DEFAULT_RATE_WINDOW_SECONDS, help="window seconds")
    parser.add_argument("--pace-margin", type=float, default=DEFAULT_PACE_MARGIN_SECONDS, help="extra seconds per wait")
    args = parser.parse_args(argv)
    site, api = _origin(args.site, "--site"), _origin(args.api, "--api")
    if args.raven and not args.bot:
        parser.error("--bot is required with --raven")
    try:
        # One pacer for both channels: the server counts their questions together.
        pacer = _Pacer(limit=args.rate_limit, window_seconds=args.rate_window, margin_seconds=args.pace_margin)
    except ValueError as error:
        parser.error(str(error))
    user, password = _credentials(args.credentials)
    report = Report()
    try:
        session = student_session(site, user, password)
        mobile = Mobile(api, mobile_token(session, site))
        run_mobile(report, mobile, course=args.course, gpu=not args.no_gpu, images=args.images, question=args.question,
                   pacer=pacer)
        if args.raven:
            courses = _data(mobile.get("/v1/assistant/courses")).get("courses") or []
            title = next((c["title"] for c in courses if c.get("course") == args.course), args.course)
            run_raven(report, session, site, bot=args.bot, course_title=title, question=args.question, pacer=pacer,
                      notice=limit_notice(args.rate_limit, args.rate_window), window_seconds=args.rate_window)
    except httpx.HTTPError as error:
        report.check("transport", False, type(error).__name__)
    passed = sum(ok for _, ok, _ in report.rows)
    limited = f"  ({RATE_LIMITED}: {report.rate_limited_rows})" if report.rate_limited_rows else ""
    print(f"RESULT: {'PASS' if report.passed else 'FAIL'}  {passed}/{len(report.rows)}{limited}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
