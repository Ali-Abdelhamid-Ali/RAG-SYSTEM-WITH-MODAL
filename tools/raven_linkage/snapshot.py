"""Raven A0 snapshot; supports both direct script and python -m invocation."""

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.raven_linkage.cli import main  # noqa: E402 -- direct script bootstrap

if __name__ == "__main__":
    raise SystemExit(main("snapshot"))
