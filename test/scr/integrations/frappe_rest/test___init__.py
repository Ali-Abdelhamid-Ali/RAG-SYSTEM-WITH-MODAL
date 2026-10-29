"""The package root is the public API of the raven-side REST integration."""

from __future__ import annotations

import scr.integrations.frappe_rest as package


def test_every_public_name_resolves_and_the_composition_module_is_not_exported() -> None:
    for name in package.__all__:
        assert getattr(package, name) is not None
    assert "RavenIntegration" not in package.__all__
    assert "composition" not in package.__all__
