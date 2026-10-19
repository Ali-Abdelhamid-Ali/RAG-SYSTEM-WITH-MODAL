"""Every baseline route has a runtime disposition, including gated keepers."""
import pytest

from test.scr.integrations.v2_retirement import EXPOSURES


@pytest.mark.parametrize("row", EXPOSURES, ids=lambda row: row["method"] + " " + row["route"])
def test_v1_route_disposition(world, row):
    path = row["route"].replace("{chat_id}", "00000000-0000-0000-0000-000000000001").replace("{message_id}", "message-a")
    for name in ("resource_id", "version_id", "job_id", "fact_id", "event_id", "course_ref", "identity_id"):
        path = path.replace("{" + name + "}", "opaque-a")
    if row["method"] == "WS":
        assert not any(getattr(route, "path", None) == path for route in world.app.routes)
        return
    response = world.client.request(row["method"], path)
    if row["status"] == "kept":
        if row.get('added_in') == 'EVIDENCE-HOOKS':
            assert path.startswith('/v2/bridge/evidence') and response.status_code == 401
            assert response.json()['code'] == 'auth_invalid'
        else:
            assert path.startswith("/v1/health/") and response.status_code in {200, 503}
    else:
        assert response.status_code in {404, 410}
        assert response.json()["code"] == "retired_route"
