"""Runs inside the model-gateway container; sent as ``python -c <source>``.

One unauthenticated ``GET /readyz?probe=upstream`` against the gateway's own
loopback port -- the same explicit wake path the API's wake-on-open uses
(``scr/integrations/model_gateway_readiness.py``).  No body, no credential, no
student text, no ledger unit; it can wake the scale-to-zero Modal app, which
bills seconds, and that is its purpose.

Output is reduced to ``{"status_code": int, "verified": bool, "pools": {name:
{"upstream", "circuit"}}}`` with every value restricted to a short identifier or
a boolean, so nothing else the gateway might put in its body leaves the
container.  ``verified`` is the gateway's own flag: ``false`` means it answered
from breaker state without contacting Modal (probing not permitted), so a 200
then proves nothing about the model.  Standard library only.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.request

READYZ_URL = "http://127.0.0.1:8000/readyz?probe=upstream"
TIMEOUT_SECONDS = 20
MAX_BODY_BYTES = 64 * 1024
MAX_POOLS = 16
_IDENTIFIER = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z")


def _short(value: object) -> str:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else "unknown"


def reduce_readiness(status_code: int, body: bytes) -> dict:
    """Keep the status code, the ``verified`` flag and each pool's ``upstream``/``circuit`` state only."""

    try:
        payload = json.loads(body[:MAX_BODY_BYTES].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        payload = None
    pools: dict[str, dict[str, str]] = {}
    raw_pools = payload.get("pools") if isinstance(payload, dict) else None
    if isinstance(raw_pools, dict):
        for name, pool in list(raw_pools.items())[:MAX_POOLS]:
            if not isinstance(name, str) or _IDENTIFIER.fullmatch(name) is None or not isinstance(pool, dict):
                continue
            pools[name] = {"upstream": _short(pool.get("upstream")), "circuit": _short(pool.get("circuit"))}
    verified = isinstance(payload, dict) and payload.get("verified") is True
    return {"status_code": int(status_code), "verified": verified, "pools": pools}


def main(argv=None, *, urlopen=None, stdout=None) -> int:
    del argv
    opener = urllib.request.urlopen if urlopen is None else urlopen
    stdout = sys.stdout if stdout is None else stdout
    try:
        with opener(READYZ_URL, timeout=TIMEOUT_SECONDS) as response:
            result = reduce_readiness(response.status, response.read(MAX_BODY_BYTES))
    except urllib.error.HTTPError as error:
        result = reduce_readiness(error.code, error.read(MAX_BODY_BYTES) if error.fp is not None else b"")
    except (urllib.error.URLError, OSError, TimeoutError):
        result = {"status_code": 0, "verified": False, "pools": {}}
    print(json.dumps(result, sort_keys=True, separators=(",", ":")), file=stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
