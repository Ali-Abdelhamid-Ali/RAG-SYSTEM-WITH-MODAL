"""Check a real staging mobile token against Frappe and our local API, printing no secret.

The owner runs this on his own machine (2026-11-02, mobile auth hardening);
nothing here is run by an agent.  It asks the staging site the same two
questions the bearer check asks (``introspect_token`` then
``get_logged_user``), prints only field NAMES and types plus ``active``,
``client_id`` and the minutes until ``exp``, and then -- with ``--api`` --
sends one question to our local ``POST /v1/assistant/ask`` with that token.

The token is read from ``STAGING_MOBILE_TOKEN`` or, when that is unset, from a
hidden prompt.  It is never printed, logged or written anywhere; no e-mail or
user name is printed either (only whether one was returned).

USAGE::

    .venv/bin/python tools/dev/staging_mobile_auth_check.py \\
        --site https://<staging-site> [--api http://127.0.0.1:18080 --course <LMS course> --question "..."]
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

TOKEN_VARIABLE = "STAGING_MOBILE_TOKEN"
INTROSPECT_PATH = "/api/method/frappe.integrations.oauth2.introspect_token"
LOGGED_USER_PATH = "/api/method/frappe.auth.get_logged_user"
ASK_PATH = "/v1/assistant/ask"
TURN_PATH = "/v1/assistant/turns"
STATUS_PATH = "/v1/assistant/status"
FILES_PATH = "/v1/assistant/files"
_MEDIA_TYPES = {".pdf": "application/pdf", ".txt": "text/plain",
                ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
POLL_SECONDS = 3.0
TIMEOUT_SECONDS = 45.0  # the app's own per-attempt timeout for ask
_SHOWN_VALUES = ("active", "client_id")


def _token(token_file: str | None = None) -> str:
    token = (os.environ.get(TOKEN_VARIABLE) or "").strip()
    if not token and token_file:
        # The file get_mobile_test_token.py writes: the get_token JSON response.
        try:
            with open(token_file, encoding="utf-8") as handle:
                token = str(json.load(handle).get("access_token") or "").strip()
        except (OSError, ValueError, AttributeError):
            raise SystemExit("the token file cannot be read") from None
    if not token:
        token = getpass.getpass("Access token (hidden): ").strip()
    if not token or any(ord(c) < 33 for c in token):
        raise SystemExit("no usable token")
    return token


def _base(url: str, name: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc or parts.query or parts.fragment:
        raise SystemExit(f"{name} must be an http(s) origin")
    return url.rstrip("/")


def _shape(value: Any) -> str:
    return type(value).__name__


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def introspect(client: httpx.Client, site: str, token: str) -> dict[str, Any]:
    response = client.post(site + INTROSPECT_PATH, data={"token": token, "token_type_hint": "access_token"})
    body = _json(response)
    facts = body if "active" in body else body.get("message") if isinstance(body.get("message"), dict) else body
    print(f"introspect_token: HTTP {response.status_code}")
    print("  fields: " + ", ".join(f"{name}:{_shape(value)}" for name, value in sorted(facts.items())))
    for name in _SHOWN_VALUES:
        print(f"  {name} = {facts.get(name)!r}")
    exp = facts.get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        print(f"  exp in minutes = {round((exp - time.time()) / 60, 1)}")
    else:
        print("  exp in minutes = (no numeric exp)")
    print(f"  email returned = {isinstance(facts.get('email'), str) and bool(facts.get('email'))}")
    return facts


def logged_user(client: httpx.Client, site: str, token: str) -> None:
    response = client.get(site + LOGGED_USER_PATH, headers={"Authorization": f"Bearer {token}"})
    body = _json(response)
    user = body.get("message")
    print(f"get_logged_user: HTTP {response.status_code}")
    print("  fields: " + ", ".join(f"{name}:{_shape(value)}" for name, value in sorted(body.items())))
    print(f"  user returned = {isinstance(user, str) and bool(user) and user != 'Guest'}")
    if body.get("exc_type"):
        print(f"  exc_type = {body['exc_type']}")


def _turn_status(response: httpx.Response) -> str | None:
    data = (_json(response).get("message") or {}).get("data") or {}
    return data.get("status") if isinstance(data, dict) else None


def _print_refusal(label: str, response: httpx.Response) -> None:
    body = _json(response)
    print(f"{label}: HTTP {response.status_code}  exc_type = {body.get('exc_type')!r}")
    try:
        print(f"  message = {json.loads(json.loads(body['_server_messages'])[0])['message']!r}")
    except (KeyError, TypeError, ValueError, IndexError):
        pass


def ask(client: httpx.Client, api: str, token: str, *, course: str, question: str, wait_seconds: float = 0.0,
        images: tuple[Path, ...] = ()) -> None:
    """One ``ask`` (JSON, or multipart with ``image``), then -- like the app -- poll every 3 s while in progress."""

    request_id = str(uuid.uuid4())
    headers = {"Authorization": f"Bearer {token}"}
    fields = {"course": course, "question": question, "request_id": request_id}
    if not images:
        response = client.post(api + ASK_PATH, headers=headers, json=fields)
    else:
        response = client.post(api + ASK_PATH, headers=headers, data=fields, files=[
            ("image", (image.name, image.read_bytes(), "application/octet-stream")) for image in images
        ])
    if response.status_code != 200:
        _print_refusal("local /v1/assistant/ask", response)
        return
    status = _turn_status(response)
    print(f"local /v1/assistant/ask: HTTP 200  status = {status!r}")
    deadline = time.monotonic() + wait_seconds
    while status == "request_in_progress" and time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        response = client.get(f"{api}{TURN_PATH}/{request_id}", headers=headers)
        if response.status_code != 200:
            _print_refusal("  poll", response)
            return
        status = _turn_status(response)
    data = (_json(response).get("message") or {}).get("data") or {}
    print(f"  final status = {status!r}")
    if isinstance(data.get("answer"), str):
        print(f"  answer ({len(data['answer'])} chars):\n{data['answer']}")
    for item in data.get("citations") or []:
        print(f"  source: {item.get('title')!r}")


def upload(client: httpx.Client, api: str, token: str, *, course: str, paths: list[Path], wait_seconds: float) -> bool:
    """``POST /v1/assistant/files`` with ``paths``, then list the course's files until each is ready or failed."""

    headers = {"Authorization": f"Bearer {token}"}
    files = [("file", (path.name, path.read_bytes(), _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")))
             for path in paths]
    response = client.post(api + FILES_PATH, headers=headers, data={"course": course, "request_id": str(uuid.uuid4())},
                           files=files)
    if response.status_code != 202:
        _print_refusal("upload", response)
        return False
    uploaded = {item["file_id"]: item["filename"] for item in (_json(response)["message"]["data"]["files"])}
    print(f"upload: HTTP 202  files = {list(uploaded.values())}")
    deadline = time.monotonic() + wait_seconds
    status: dict[str, str] = {}
    while True:
        listed = client.get(api + FILES_PATH, headers=headers, params={"course": course, "limit": "50"})
        rows = ((_json(listed).get("message") or {}).get("data") or {}).get("files") or []
        status = {row["file_id"]: row["status"] for row in rows if row["file_id"] in uploaded}
        if all(value in {"ready", "failed"} for value in status.values()) and len(status) == len(uploaded):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(POLL_SECONDS)
    for file_id, name in uploaded.items():
        print(f"  {name}: {status.get(file_id, 'missing')}")
    return all(status.get(file_id) == "ready" for file_id in uploaded)


def read_checks(client: httpx.Client, api: str, token: str, *, course: str) -> bool:
    """``status`` and the history (all, this course, an unknown course): no question, no GPU."""

    headers = {"Authorization": f"Bearer {token}"}
    checks: list[tuple[str, bool]] = []
    anonymous = client.get(api + STATUS_PATH)
    checks.append(("status without a token is 401", anonymous.status_code == 401))
    status = client.get(api + STATUS_PATH, headers=headers)
    grounded = ((_json(status).get("message") or {}).get("data") or {}).get("assistant_grounded")
    print(f"status: HTTP {status.status_code}  assistant_grounded = {grounded!r}")
    checks.append(("status answers assistant_grounded=true", status.status_code == 200 and grounded is True))

    def turns(**params: str) -> list[dict[str, Any]] | None:
        response = client.get(api + TURN_PATH, headers=headers, params=params)
        data = (_json(response).get("message") or {}).get("data") or {}
        return data.get("turns") if response.status_code == 200 else None

    every = turns(limit="50")
    mine = turns(course=course, limit="50")
    other = turns(course="NO-SUCH-COURSE", limit="50")
    print(f"history: all = {None if every is None else len(every)}, {course} = {None if mine is None else len(mine)}, "
          f"unknown course = {None if other is None else len(other)}")
    checks.append(("the course history holds only that course",
                   mine is not None and bool(mine) and all(turn.get("course") == course for turn in mine)))
    checks.append(("an unknown course has no turns", other == []))
    checks.append(("the full history includes the course's turns", every is not None and len(every) >= len(mine or [])))
    for label, ok in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    return all(ok for _, ok in checks)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site", required=True, help="the staging site origin, e.g. https://staging.example")
    parser.add_argument("--api", help="our local API origin, e.g. http://127.0.0.1:18080")
    parser.add_argument("--course", help="LMS course name for the local ask")
    parser.add_argument("--question", default="What is the cornea?", help="question for the local ask")
    parser.add_argument("--token-file", help="the JSON file get_mobile_test_token.py saved")
    parser.add_argument("--upload", type=Path, action="append", default=[],
                        help="a file to upload to --course first (repeat for several); waits until ready")
    parser.add_argument("--image", type=Path, action="append", default=[],
                        help="send this image with the question (multipart ask); repeat for up to 4")
    parser.add_argument("--read-only", action="store_true", help="only status + history checks (no question, no GPU)")
    parser.add_argument("--wait", type=float, default=540.0, help="seconds to poll an in-progress answer (default 540)")
    args = parser.parse_args(argv)
    site = _base(args.site, "--site")
    api = _base(args.api, "--api") if args.api else None
    if api and not args.course:
        parser.error("--course is required with --api")
    token = _token(args.token_file)
    with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
        try:
            introspect(client, site, token)
            logged_user(client, site, token)
            if api and args.read_only:
                ok = read_checks(client, api, token, course=args.course)
                print("RESULT: PASS" if ok else "RESULT: FAIL")
                return 0 if ok else 1
            if api and args.upload:
                if not upload(client, api, token, course=args.course, paths=args.upload, wait_seconds=args.wait):
                    print("RESULT: FAIL (a file is not ready)")
                    return 1
            if api:
                ask(client, api, token, course=args.course, question=args.question, wait_seconds=args.wait,
                    images=tuple(args.image))
        except httpx.HTTPError as error:
            # The exception text can hold the URL, never the token (it is in a body or header only).
            print(f"request failed: {type(error).__name__}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
