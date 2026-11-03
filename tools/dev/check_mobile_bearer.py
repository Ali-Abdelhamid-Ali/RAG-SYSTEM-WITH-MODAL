"""Run OUR mobile bearer check against the real university site, printing no secret.

The owner runs this on his own machine (2026-11-03, auth plan step 1.1); no
agent runs it.  It builds the verifier exactly as the API does
(``mobile_bearer_verifier`` with the default ``AssistantMobileSettings``) over a
``FrappeRestClient`` pointed at ``--site`` and checks:

1. the saved student token -> accepted, a ``StudentPrincipal`` (printed: only
   ``channel``, ``client_id``, minutes to ``expires_at`` and whether ``sub``
   equals the introspected e-mail -- never the e-mail itself);
2. the same token again -> served from the positive cache (no Frappe call);
3. a random token -> refused (``MobileAuthDenied``, the API's 401);
4. ``eye_college.api.mobile.get_bootstrap`` with the token -> its top-level
   keys, ``feature_flags.assistant_grounded`` and whether any
   ``assistant_service_bot`` is present (the mobile app's Raven path).

Only the two guest/bearer Frappe calls are made; the API-key accounts are not
needed, so placeholder credentials are passed and never sent.

USAGE::

    .venv/bin/python tools/dev/check_mobile_bearer.py --site https://motc.albasarcamp.org
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

# Run as a plain file too (``python tools/dev/check_mobile_bearer.py``): put the repo root on the path.
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, MobileAuthDenied, MobileAuthUnavailable
from scr.integrations.assistant_mobile.composition import mobile_bearer_verifier
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.frappe_rest.client import FrappeRestClient

DEFAULT_TOKEN_FILE = Path(__file__).resolve().parents[2] / ".cache" / "local-backend" / "staging-mobile-token.json"
BOOTSTRAP_PATH = "/api/method/eye_college.api.mobile.get_bootstrap"
_CLIENT_IP = "203.0.113.10"  # a documentation address: the limiter needs one


class _CountingAuthority:
    """The real client, counting Frappe calls (to show the cache works)."""

    def __init__(self, client: FrappeRestClient) -> None:
        self.client = client
        self.calls = 0
        self.introspected_email: str | None = None

    def introspect_token(self, token: str):
        self.calls += 1
        facts = self.client.introspect_token(token)
        self.introspected_email = facts.email
        return facts

    def get_logged_user(self, bearer_token: str) -> str:
        self.calls += 1
        return self.client.get_logged_user(bearer_token)


def read_token(path: Path) -> str:
    try:
        token = str(json.loads(path.read_text(encoding="utf-8")).get("access_token") or "").strip()
    except (OSError, ValueError, AttributeError):
        raise SystemExit("the token file cannot be read: run get_mobile_test_token.py first") from None
    if not token:
        raise SystemExit("the token file holds no access_token")
    return token


def site_origin(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc or parts.path not in {"", "/"} or parts.query or parts.fragment:
        raise SystemExit("--site must be an https origin")
    return url.rstrip("/")


def build_client(site: str, http_client: httpx.Client | None = None) -> FrappeRestClient:
    return FrappeRestClient.for_token_checks(site, http_client=http_client)


def check_token(verifier: BearerIdentityVerifier, authority: _CountingAuthority, token: str) -> bool:
    try:
        principal = verifier.verify(token, client_ip=_CLIENT_IP)
    except MobileAuthDenied:
        print("1) student token: REFUSED (401)")
        return False
    except MobileAuthUnavailable:
        print("1) student token: Frappe UNAVAILABLE (503)")
        return False
    minutes = None
    if principal.expires_at is not None:
        minutes = round((principal.expires_at.timestamp() - time.time()) / 60, 1)
    email = authority.introspected_email
    print("1) student token: ACCEPTED")
    print(f"   channel = {principal.channel!r}, client_id = {principal.client_id!r}, role = {principal.role!r}")
    print(f"   minutes to expires_at = {minutes}")
    print(f"   sub matches introspected email = {email is not None and email.casefold() == principal.sub.casefold()}")
    print(f"   Frappe calls = {authority.calls}")
    return True


def check_cache(verifier: BearerIdentityVerifier, authority: _CountingAuthority, token: str) -> bool:
    before = authority.calls
    verifier.verify(token, client_ip=_CLIENT_IP)
    cached = authority.calls == before
    print(f"2) same token again: served from cache = {cached}")
    return cached


def check_random_token(verifier: BearerIdentityVerifier) -> bool:
    try:
        verifier.verify(secrets.token_urlsafe(24), client_ip=_CLIENT_IP)
    except MobileAuthDenied:
        print("3) random token: REFUSED (401) as expected")
        return True
    except MobileAuthUnavailable:
        print("3) random token: Frappe UNAVAILABLE (503)")
        return False
    print("3) random token: ACCEPTED -- this is wrong")
    return False


def _has_key(value: Any, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_has_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(_has_key(item, key) for item in value)
    return False


def check_bootstrap(client: FrappeRestClient, token: str) -> None:
    # The client's own bounded request: same timeouts, no redirects, no token in errors.
    try:
        body = client._request("GET", BOOTSTRAP_PATH, authorization=f"Bearer {token}")  # noqa: SLF001 - dev probe
    except Exception as error:  # noqa: BLE001 - report the class only
        print(f"4) get_bootstrap: failed ({type(error).__name__})")
        return
    data = body.get("message") if isinstance(body, dict) else None
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if not isinstance(data, dict):
        print("4) get_bootstrap: unexpected shape")
        return
    flags = data.get("feature_flags") if isinstance(data.get("feature_flags"), dict) else {}
    print("4) get_bootstrap: HTTP 200")
    print(f"   keys = {', '.join(sorted(data))}")
    print(f"   feature_flags.assistant_grounded = {flags.get('assistant_grounded')!r}")
    print(f"   assistant_service_bot present = {_has_key(body, 'assistant_service_bot')}")


def main(argv: list[str] | None = None, *, http_client: httpx.Client | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site", required=True, help="e.g. https://motc.albasarcamp.org")
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE, help="the JSON get_mobile_test_token.py saved")
    args = parser.parse_args(argv)
    site = site_origin(args.site)
    token = read_token(args.token_file)
    client = build_client(site, http_client)
    authority = _CountingAuthority(client)
    verifier = mobile_bearer_verifier(authority, AssistantMobileSettings.from_environment({}))
    try:
        accepted = check_token(verifier, authority, token)
        cached = check_cache(verifier, authority, token) if accepted else False
        refused = check_random_token(verifier)
        check_bootstrap(client, token)
    finally:
        client.close()
    ok = accepted and cached and refused
    print("RESULT: PASS" if ok else "RESULT: FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
