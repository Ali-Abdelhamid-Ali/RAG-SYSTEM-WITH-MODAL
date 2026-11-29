#!/usr/bin/env python3
"""Create private lt-N fixture tokens; identities/enrollments are lazy in fake_frappe."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from urllib.parse import urlsplit


def generate(output: Path, count: int = 20000, start: int = 1, base_url: str = "http://127.0.0.1:18080") -> int:
    parsed = urlsplit(base_url)
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("BASE_URL must be localhost")
    if not 1 <= count <= 1000000 or start < 1:
        raise ValueError("invalid token count/start")
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        for i in range(start, start + count):
            stream.write(f"lt-{i}\n")
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=20000)
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        count = generate(args.output, args.count, args.start, os.getenv("BASE_URL", "http://127.0.0.1:18080"))
    except (ValueError, OSError):
        parser.exit(2, "token generation refused (local target, positive count, new writable file required)\n")
    print(f"Wrote {count} synthetic tokens (0600); no token values printed")


if __name__ == "__main__":
    main()
