#!/usr/bin/env python3
"""Press preflight CLI. Use python -m tools.press_rollout.preflight."""
if __package__:
    from .core import main
else:
    # Direct file execution works without adding the monorepo application to sys.path.
    from core import main

if __name__ == "__main__":
    import sys

    if "--live" in sys.argv:
        if __package__:
            from .phase1_live import main as live_main
        else:
            from phase1_live import main as live_main
        raise SystemExit(live_main())
    raise SystemExit(main("preflight"))
