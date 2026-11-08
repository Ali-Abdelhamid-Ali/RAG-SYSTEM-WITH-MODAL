"""``LibraryManagementSettings`` (B1, release 2026-11-08): typed, validated bounds."""

import pytest


def test_management_settings_are_validated_from_the_environment():
    from scr.stores.library.management import LibraryManagementSettings

    assert LibraryManagementSettings.from_environment({}) == LibraryManagementSettings(1000, 100)
    assert LibraryManagementSettings.from_environment({
        "RAVEN_LIBRARY_SEARCH_MAX_RESOURCES": "5000", "RAVEN_LIBRARY_CATALOG_MAX_COURSES": "500",
    }) == LibraryManagementSettings(5000, 500)
    for name, value in (("RAVEN_LIBRARY_SEARCH_MAX_RESOURCES", "0"), ("RAVEN_LIBRARY_SEARCH_MAX_RESOURCES", "5001"),
                        ("RAVEN_LIBRARY_CATALOG_MAX_COURSES", "501"), ("RAVEN_LIBRARY_CATALOG_MAX_COURSES", "x")):
        with pytest.raises(ValueError, match=name):
            LibraryManagementSettings.from_environment({name: value})
