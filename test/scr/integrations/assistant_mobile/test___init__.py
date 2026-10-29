"""The ``assistant_mobile`` package root is documentation only: it re-exports nothing (WS3)."""

from __future__ import annotations

import scr.integrations.assistant_mobile as package


def test_the_package_root_exports_nothing_and_names_its_modules() -> None:
    assert not hasattr(package, "__all__")
    for module in ("contract.py", "settings.py", "auth.py", "store.py", "service.py", "channel.py", "routes.py"):
        assert module in package.__doc__
