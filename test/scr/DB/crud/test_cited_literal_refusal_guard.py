"""Removed v1 writer/client surface cannot be reached in A0."""
from test.scr.integrations.v2_retirement import assert_retired_surface_closed


def test_retired_surface_is_refused():
    assert_retired_surface_closed()
