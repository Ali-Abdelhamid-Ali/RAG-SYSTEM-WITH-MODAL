"""Get a real mobile access token on staging the way the app does (OAuth code + PKCE).

The owner runs this on his own machine (2026-11-02); no agent runs it.  It
prints the university's own authorize URL for the public ``eye_college_mobile``
client; the owner opens it in a browser where he is already signed in.  The
site redirects to ``eyecollege://callback?code=...`` (the browser cannot open
it -- that is expected); the owner pastes that address back here, and the code
is exchanged at ``get_token`` with the PKCE verifier, exactly as the app does.

The token response is written to ``--out`` (default
``.cache/local-backend/staging-mobile-token.json``, mode 0600, git-ignored) and
is never printed: only the response field names and ``expires_in`` are shown.

USAGE::

    .venv/bin/python tools/dev/get_mobile_test_token.py --site https://motc-staging.albasarcamp.org
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

CLIENT_ID = "eye_college_mobile"
REDIRECT_URI = "eyecollege://callback"
SCOPES = "all openid"
AUTHORIZE_PATH = "/api/method/frappe.integrations.oauth2.authorize"
TOKEN_PATH = "/api/method/frappe.integrations.oauth2.get_token"
DEFAULT_OUT = Path(__file__).resolve().parents[2] / ".cache" / "local-backend" / "staging-mobile-token.json"
TIMEOUT_SECONDS = 20.0
#: Runs not finished yet: ``{state: {"verifier", "created"}}`` (0600), so a
#: callback from any recent run of this script still works.
PENDING_FILE = DEFAULT_OUT.parent / "pkce-pending.json"
PENDING_MAX_AGE_SECONDS = 600


def pkce_pair() -> tuple[str, str]:
    """An RFC 7636 ``(code_verifier, S256 code_challenge)`` pair."""

    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authorize_url(site: str, *, challenge: str, state: str) -> str:
    query = urlencode({
        "client_id": CLIENT_ID,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    })
    return f"{site}{AUTHORIZE_PATH}?{query}"


def code_from_callback(callback: str, *, state: str) -> str:
    """The ``code`` of a pasted ``eyecollege://callback?...`` address; the ``state`` must match."""

    parts = urlsplit(callback.strip())
    if f"{parts.scheme}://{parts.netloc}{parts.path}" != REDIRECT_URI:
        raise ValueError("this is not the eyecollege://callback address")
    query = parse_qs(parts.query)
    if "error" in query:
        raise ValueError(f"the site refused: {query['error'][0]}")
    if query.get("state") != [state]:
        raise ValueError("state does not match: start again")
    codes = query.get("code") or []
    if len(codes) != 1 or not codes[0]:
        raise ValueError("no code in the address")
    return codes[0]


def callback_state(callback: str) -> str:
    """The ``state`` of a pasted callback (``""`` when it has none)."""

    values = parse_qs(urlsplit(callback.strip()).query).get("state") or [""]
    return values[0]


def _write_private_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(value, handle)


def load_pending(path: Path, *, now: float) -> dict[str, dict[str, object]]:
    """The runs of the last ``PENDING_MAX_AGE_SECONDS``; anything unreadable is dropped."""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        state: entry for state, entry in raw.items()
        if isinstance(entry, dict) and isinstance(entry.get("verifier"), str)
        and isinstance(entry.get("created"), (int, float)) and now - entry["created"] < PENDING_MAX_AGE_SECONDS
    }


def _site(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc or parts.path not in {"", "/"} or parts.query:
        raise SystemExit("--site must be an https origin")
    return url.rstrip("/")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site", required=True, help="e.g. https://motc-staging.albasarcamp.org")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where the token response is saved (0600)")
    parser.add_argument("--refresh", action="store_true",
                        help="renew the saved token with its refresh_token, as the app does (no browser)")
    args = parser.parse_args(argv)
    site = _site(args.site)
    if args.refresh:
        return _refresh(site, args.out)
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    pending = load_pending(PENDING_FILE, now=time.time())
    pending[state] = {"verifier": verifier, "created": time.time()}
    _write_private_json(PENDING_FILE, pending)
    print("1) Open this address in the browser where you are signed in:\n")
    print(authorize_url(site, challenge=challenge, state=state))
    print(f"\n   (this run's state ends with ...{state[-6:]}; a callback from any run of the last 10 minutes works)")
    print("\n2) The browser cannot open eyecollege://callback?... -- copy that address (Network -> 302 -> location).")
    callback = input("3) Paste it here, then press Enter: ")
    pending = load_pending(PENDING_FILE, now=time.time())
    pasted_state = callback_state(callback)
    if pasted_state not in pending:
        print("stopped: this callback is not from a run of the last 10 minutes: start again", file=sys.stderr)
        return 2
    try:
        code = code_from_callback(callback, state=pasted_state)
    except ValueError as error:
        print(f"stopped: {error}", file=sys.stderr)
        return 2
    verifier = str(pending.pop(pasted_state)["verifier"])
    _write_private_json(PENDING_FILE, pending)
    response = httpx.post(
        site + TOKEN_PATH,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
        },
        timeout=TIMEOUT_SECONDS,
    )
    return _save(response, args.out)


def _refresh(site: str, out: Path) -> int:
    """``grant_type=refresh_token`` with the saved token's refresh token; the new response replaces the file."""

    try:
        refresh_token = str(json.loads(out.read_text(encoding="utf-8")).get("refresh_token") or "")
    except (OSError, ValueError, AttributeError):
        refresh_token = ""
    if not refresh_token:
        print("stopped: the token file has no refresh_token: run without --refresh", file=sys.stderr)
        return 2
    response = httpx.post(site + TOKEN_PATH, data={
        "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": CLIENT_ID,
    }, timeout=TIMEOUT_SECONDS)
    return _save(response, out)


def _save(response: httpx.Response, out: Path) -> int:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code != 200 or not isinstance(body, dict) or not body.get("access_token"):
        print(f"get_token failed: HTTP {response.status_code}; fields: {sorted(body) if isinstance(body, dict) else []}"
              " (a code works once and only for a few minutes: start again)", file=sys.stderr)
        return 2
    _write_private_json(out, body)
    print(f"get_token: HTTP 200; fields: {', '.join(sorted(body))}; expires_in = {body.get('expires_in')!r}")
    print(f"saved (not printed) to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
