"""V2 replacement: this legacy surface has no A0 route grant."""
from test.scr.integrations.v2_retirement import assert_retired_surface_closed


def test_retired_surface_is_refused():
    assert_retired_surface_closed()
