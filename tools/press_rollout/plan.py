#!/usr/bin/env python3
"""Press plan CLI. Use python -m tools.press_rollout.plan."""
if __package__:
    from .core import main
else:
    # Direct file execution works without adding the monorepo application to sys.path.
    from core import main

if __name__ == "__main__":
    raise SystemExit(main("plan"))
