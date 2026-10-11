from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from scr.integrations.api_documentation import install_scalar_documentation
from scr.integrations.service_auth import documentation_urls


@pytest.mark.parametrize("environment", ["development", "isolated"])
def test_scalar_uses_enabled_openapi_without_external_proxy(monkeypatch, environment):
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", environment)
    app = FastAPI(title="Student Assistant API", **documentation_urls())
    install_scalar_documentation(app)
    with TestClient(app) as client:
        response = client.get("/scalar")
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert '"url": "/openapi.json"' in response.text
        assert "Student Assistant API" in response.text
        assert "https://proxy.scalar.com" not in response.text
        schema = client.get("/openapi.json").json()
        assert "/scalar" not in schema["paths"]


@pytest.mark.parametrize("environment", [None, "production"])
def test_scalar_is_not_registered_when_documentation_is_disabled(monkeypatch, environment):
    monkeypatch.delenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", raising=False)
    if environment is not None:
        monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", environment)
    app = FastAPI(**documentation_urls())
    install_scalar_documentation(app)
    with TestClient(app) as client:
        assert client.get("/scalar").status_code == 404
        assert client.get("/openapi.json").status_code == 404


def test_scalar_keeps_mounted_app_prefix():
    parent = FastAPI()
    child = FastAPI()
    install_scalar_documentation(child)
    parent.mount("/rag", child)
    with TestClient(parent) as client:
        assert '"url": "/rag/openapi.json"' in client.get("/rag/scalar").text
        assert client.get("/rag/openapi.json").status_code == 200
