"""Shared concrete refusal checks replacing assertions for retired surfaces."""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from scr.main import create_app

ROOT = Path(__file__).resolve().parents[3]
EXPOSURES = [row for row in json.loads((ROOT / "contracts/assistant_v2/retired_routes.json").read_text())["exposures"] if row["owner"] == "WP3"]


def assert_retired_surface_closed():
    app = create_app()
    mounted = set(app.openapi()["paths"])
    assert mounted == {"/v2/bridge/control", "/v2/bridge/files/{upload_id}/parts/{part_no}",
                       "/v1/health/live", "/v1/health/ready", "/v1/health/chat/live", "/v1/health/chat/ready",
                       "/v2/bridge/evidence", "/v2/bridge/evidence/capabilities", "/v2/bridge/evidence/negative",
                       "/v2/bridge/evidence/jobs/{job_id}", "/v2/bridge/evidence/library/{resource_id}",
                       "/v2/acceptance/{kind}"}
    client = TestClient(app, base_url="https://rag.test", raise_server_exceptions=False)
    try:
        assert client.get('/v2/acceptance/index?run_id=' + 'a' * 32).status_code == 401
        assert client.post('/v2/acceptance/index').status_code == 405
        for method, path in [("POST", "/v1/raven/jobs"), ("GET", "/v1/chats"), ("POST", "/v1/admin/lms-sync/notify"),
                             ("POST", "/v1/data/documents"), ("GET", "/assistant")]:
            response = client.request(method, path)
            assert response.status_code in {404, 410}
            assert response.json()["code"] == "retired_route"
    finally:
        client.close()
