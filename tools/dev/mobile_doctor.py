"""One command that says what is wrong with the local mobile test setup, printing no secret.

The owner runs this on his own machine (2026-11-03).  It checks, in order:

1. the saved token file: present, mode 0600, its age and whether it can still
   be valid (``expires_in`` from the file vs its write time);
2. the token against the real site: ``get_logged_user`` (200 = alive);
3. the local infrastructure ports (MariaDB, Redis, Qdrant, gateway) and the API;
4. the API's own ``GET /v1/assistant/status`` with the token.

Each line is ``OK`` or ``FAIL`` plus the fix.  The token, the e-mail and any
response body are never printed.

USAGE::

    .venv/bin/python tools/dev/mobile_doctor.py
"""

from __future__ import annotations

import argparse
import json
import socket
import stat
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TOKEN_FILE = ROOT / ".cache" / "local-backend" / "staging-mobile-token.json"
DEFAULT_SITE = "https://motc.albasarcamp.org"
DEFAULT_API = "http://127.0.0.1:18080"
PORTS = {"MariaDB": 23306, "Redis": 26379, "Qdrant": 26333, "model gateway": 28000, "API": 18080}
TOKEN_FIX = "run: .venv/bin/python tools/dev/get_mobile_test_token.py --site https://motc.albasarcamp.org"


def _line(ok: bool, label: str, detail: str = "") -> bool:
    print(f"{'OK  ' if ok else 'FAIL'}  {label}{('  -> ' + detail) if detail and not ok else ''}")
    return ok


def check_token_file(path: Path) -> str | None:
    if not path.is_file():
        _line(False, "token file exists", TOKEN_FIX)
        return None
    info = path.stat()
    _line(not info.st_mode & 0o077, "token file is private (0600)", f"chmod 600 {path}")
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _line(False, "token file is readable JSON", TOKEN_FIX)
        return None
    age_minutes = (time.time() - info.st_mtime) / 60
    lifetime = body.get("expires_in") if isinstance(body.get("expires_in"), int) else 3600
    fresh = age_minutes < lifetime / 60
    _line(fresh, f"token saved {age_minutes:.0f} min ago (valid {lifetime // 60} min)", "" if fresh else TOKEN_FIX)
    token = str(body.get("access_token") or "").strip()
    return token or None


def check_token_on_site(client: httpx.Client, site: str, token: str) -> bool:
    try:
        response = client.get(site + "/api/method/frappe.auth.get_logged_user", headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as error:
        return _line(False, "site reachable", type(error).__name__)
    return _line(response.status_code == 200, f"site accepts the token (HTTP {response.status_code})",
                 "" if response.status_code == 200 else TOKEN_FIX)


def check_ports() -> dict[str, bool]:
    found: dict[str, bool] = {}
    for name, port in PORTS.items():
        with socket.socket() as probe:
            probe.settimeout(1)
            found[name] = probe.connect_ex(("127.0.0.1", port)) == 0
        fix = ("LOCAL_MOBILE_TOKEN_SITE=https://motc.albasarcamp.org .venv/bin/python tools/dev/local_backend.py api"
               if name == "API" else ".venv/bin/python tools/dev/local_backend.py up")
        _line(found[name], f"{name} listening on 127.0.0.1:{port}", "" if found[name] else fix)
    return found


def check_api_status(client: httpx.Client, api: str, token: str) -> bool:
    try:
        response = client.get(api + "/v1/assistant/status", headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as error:
        return _line(False, "API status", type(error).__name__)
    if response.status_code == 404:
        return _line(False, "API has /v1/assistant/status", "restart the API so it loads the new code")
    return _line(response.status_code == 200, f"API accepts the token (HTTP {response.status_code})",
                 "" if response.status_code == 200 else "restart the API with LOCAL_MOBILE_TOKEN_SITE set")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site", default=DEFAULT_SITE)
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    args = parser.parse_args(argv)
    results: list[bool] = []
    token = check_token_file(args.token_file)
    with httpx.Client(timeout=20.0, follow_redirects=False) as client:
        site_ok = bool(token) and check_token_on_site(client, args.site.rstrip("/"), token)
        results.append(site_ok)
        ports = check_ports()
        results.extend(ports.values())
        if token and ports.get("API"):
            results.append(check_api_status(client, args.api.rstrip("/"), token))
    print("RESULT: " + ("ALL OK" if all(results) else "fix the FAIL lines above, top first"))
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
