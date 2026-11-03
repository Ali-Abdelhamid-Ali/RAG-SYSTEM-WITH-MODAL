"""What one account's OAuth token may READ on the real site, printing only counts and HTTP codes.

The owner runs this on his own machine (2026-11-03); no agent runs it.  It
answers, for the account the saved token belongs to, whether our backend could
use that token for each read it needs in production:

* ``LMS Enrollment`` (the student's own, and any) -- the enrolment check;
* ``LMS Course`` / ``Course Chapter`` / ``Course Lesson`` -- the LMS sync;
* ``Raven Channel`` / ``Raven Message`` -- the Raven inbox poller.

Only GET requests; nothing is written.  No name, e-mail, title or message
text is printed: only the HTTP status and how many rows came back (``limit``
rows at most).

USAGE::

    .venv/bin/python tools/dev/probe_frappe_access.py --site https://motc.albasarcamp.org \\
        --token-file .cache/local-backend/staging-mobile-token.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx

LOGGED_USER_PATH = "/api/method/frappe.auth.get_logged_user"
TIMEOUT_SECONDS = 20.0
LIMIT = 5
#: (label, doctype, filters builder) -- ``me`` is the token's own user.
READS: tuple[tuple[str, str, str | None], ...] = (
    ("LMS Enrollment (mine)", "LMS Enrollment", "member"),
    ("LMS Enrollment (any)", "LMS Enrollment", None),
    ("LMS Course", "LMS Course", None),
    ("Course Chapter", "Course Chapter", None),
    ("Course Lesson", "Course Lesson", None),
    ("Raven Channel", "Raven Channel", None),
    ("Raven Message", "Raven Message", None),
)


def read_token(path: Path) -> str:
    try:
        token = str(json.loads(path.read_text(encoding="utf-8")).get("access_token") or "").strip()
    except (OSError, ValueError, AttributeError):
        raise SystemExit("the token file cannot be read") from None
    if not token:
        raise SystemExit("the token file holds no access_token")
    return token


def site_origin(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc or parts.path not in {"", "/"} or parts.query or parts.fragment:
        raise SystemExit("--site must be an https origin")
    return url.rstrip("/")


def probe(client: httpx.Client, site: str, token: str) -> list[tuple[str, int, int | None]]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    me = client.get(site + LOGGED_USER_PATH, headers=headers)
    user = me.json().get("message") if me.status_code == 200 else None
    print(f"get_logged_user: HTTP {me.status_code}  user returned = {isinstance(user, str) and user != 'Guest'}")
    results: list[tuple[str, int, int | None]] = []
    for label, doctype, own_field in READS:
        params = {"fields": json.dumps(["name"]), "limit_page_length": str(LIMIT)}
        if own_field is not None:
            if not isinstance(user, str):
                results.append((label, 0, None))
                continue
            params["filters"] = json.dumps([[own_field, "=", user]])
        response = client.get(f"{site}/api/resource/{doctype}", headers=headers, params=params)
        rows = None
        if response.status_code == 200:
            data = response.json().get("data")
            rows = len(data) if isinstance(data, list) else None
        results.append((label, response.status_code, rows))
    for label, code, rows in results:
        print(f"  {label:<24} HTTP {code}  rows = {rows}")
    return results


def main(argv: list[str] | None = None, *, http_client: httpx.Client | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site", required=True, help="e.g. https://motc.albasarcamp.org")
    parser.add_argument("--token-file", type=Path, required=True, help="a JSON file get_mobile_test_token.py saved")
    args = parser.parse_args(argv)
    site = site_origin(args.site)
    token = read_token(args.token_file)
    client = http_client or httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)
    try:
        probe(client, site, token)
    except httpx.HTTPError as error:
        print(f"request failed: {type(error).__name__}", file=sys.stderr)
        return 2
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
