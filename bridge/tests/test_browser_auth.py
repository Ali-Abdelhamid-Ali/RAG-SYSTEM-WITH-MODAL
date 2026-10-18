"""Native asset seam tests; no live Frappe or OAuth provider claim."""
import importlib
import os
from pathlib import Path
import subprocess
import sys
import types

import pytest

class Response:
    """Minimal response fixture; the root venv deliberately has no Frappe stack."""
    def __init__(self, text, mimetype):
        self.text = text
        self.mimetype = mimetype
        self.status_code = 200
        self.is_streamed = False
        self.headers = {}
        self.vary = set()

    def get_data(self, as_text=False):
        return self.text if as_text else self.text.encode()

    def set_data(self, value):
        self.text = value

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT


@pytest.fixture
def browser(monkeypatch):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(str(APP))
    frappe = types.ModuleType("frappe")
    frappe.conf = {"raven_chat_bridge_browser_auth_enabled": True}
    frappe.PermissionError = PermissionError
    frappe.ValidationError = ValueError
    frappe.whitelist = lambda **kw: lambda fn: fn
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    module = importlib.import_module("raven_chat_bridge.browser_auth")
    monkeypatch.setattr(module, "_authenticated_student_user", lambda: "student")
    monkeypatch.setattr(module, "_native_browser_binding", lambda user, path: ("parent", None))
    return module, frappe


def test_includes_packaged_external_asset_only_on_native_raven_html(browser):
    module, _ = browser
    response = Response('<html><head><script>const marker="</head>";</script></head><body>Raven</body></html>', mimetype="text/html")
    response.headers["ETag"] = "stale"
    response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'"
    module.include_raven_browser_adapter(response, types.SimpleNamespace(path="/raven/dm-channel/native", method="GET"))
    body = response.get_data(as_text=True)
    assert body.index(module.ASSET) > body.index('</script>')
    assert body.count(module.MARKER) == 1
    assert response.headers["Cache-Control"] == "private, no-store"
    assert "Cookie" in response.vary and "ETag" not in response.headers
    assert response.headers["Content-Security-Policy"] == "default-src 'self'; script-src 'self'"
    module.include_raven_browser_adapter(response, types.SimpleNamespace(path="/raven", method="GET"))
    assert response.get_data(as_text=True) == body


@pytest.mark.parametrize("path,header", [("/lms", None), ("/ravenish", None), ("/raven", ("Content-Encoding", "gzip")), ("/raven", ("Cache-Control", "public, max-age=300")), ("/raven", ("Content-Security-Policy", "script-src 'nonce-secret'")), ("/raven", ("Content-Security-Policy", "script-src 'self' 'strict-dynamic'"))])
def test_unsupported_surfaces_and_security_headers_unchanged(browser, path, header):
    module, _ = browser
    response = Response('<html><head></head><body>Native</body></html>', mimetype="text/html")
    if header: response.headers[header[0]] = header[1]
    before = response.get_data(), list(response.headers)
    module.include_raven_browser_adapter(response, types.SimpleNamespace(path=path, method="GET"))
    assert (response.get_data(), list(response.headers)) == before


@pytest.mark.parametrize("enabled", [False, "true", 1, None])
def test_opt_in_requires_json_true(browser, enabled):
    module, frappe = browser
    frappe.conf["raven_chat_bridge_browser_auth_enabled"] = enabled
    response = Response('<head></head>', mimetype="text/html")
    module.include_raven_browser_adapter(response, types.SimpleNamespace(path="/raven", method="GET"))
    assert module.ASSET not in response.get_data(as_text=True)


def test_ineligible_and_invalid_prefix_never_change_native_html(browser, monkeypatch):
    module, frappe = browser
    response = Response('<head></head>', mimetype="text/html")
    monkeypatch.setattr(module, "_authenticated_student_user", lambda: (_ for _ in ()).throw(PermissionError()))
    module.include_raven_browser_adapter(response, types.SimpleNamespace(path="/raven", method="GET"))
    assert module.ASSET not in response.get_data(as_text=True)
    monkeypatch.setattr(module, "_authenticated_student_user", lambda: "student")
    frappe.conf["raven_chat_bridge_browser_api_prefix"] = "//evil.invalid"
    module.include_raven_browser_adapter(response, types.SimpleNamespace(path="/raven", method="GET"))
    assert module.ASSET not in response.get_data(as_text=True)


def test_actual_javascript_browser_adapter_with_node():
    result = subprocess.run(["node", "--test", str(Path(__file__).with_suffix(".cjs"))], env={**os.environ, "BRIDGE_BROWSER_ASSET": str(APP / "raven_chat_bridge/public/js/browser_auth.js")}, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("enabled", [False, True])
def test_existing_lms_entry_returns_fixed_auth_start_only_when_enabled(browser, monkeypatch, enabled):
    _, frappe = browser
    frappe.conf["raven_chat_bridge_browser_auth_enabled"] = enabled
    frappe.session = types.SimpleNamespace(user="student")
    module = importlib.import_module("raven_chat_bridge.lms_entry")
    native = {"parent_channel_id": "parent", "raven_path": "/raven/dm-channel/parent"}
    monkeypatch.setattr(module, "ensure_assistant", lambda: dict(native))
    monkeypatch.setattr(module, "_preselect_lms_course", lambda *a: "selected")
    result = module.open_assistant(course="course")
    expected = {**native, "library_selection": "selected"}
    if enabled: expected["assistant_auth_path"] = "/assistant-api/auth/start"
    assert result == expected


@pytest.mark.parametrize("prefix", ["/nested/api", "/Upper", "/under_score", "//evil.invalid", "/a/../b", "/a?return_to=evil", '/x</script><script>evil'])
def test_invalid_auth_prefix_rejected_before_provisioning(browser, monkeypatch, prefix):
    _, frappe = browser
    frappe.conf["raven_chat_bridge_browser_api_prefix"] = prefix
    frappe.session = types.SimpleNamespace(user="student")
    module = importlib.import_module("raven_chat_bridge.lms_entry")
    monkeypatch.setattr(module, "ensure_assistant", lambda: pytest.fail("must not provision with unsafe auth config"))
    with pytest.raises(ValueError): module.open_assistant(course="course")


@pytest.mark.parametrize("auth_path,expected", [("/assistant-api/auth/start", "/assistant-api/auth/start"), ("//evil.invalid/auth/start", None), ("/a/../auth/start", None)])
def test_actual_existing_lms_button_uses_auth_path_without_browser_return_url(browser, auth_path, expected):
    import json
    module = importlib.import_module("raven_chat_bridge.lms_entry")
    script = module._button_html("/lms").split("<script>", 1)[1].split("</script>", 1)[0]
    harness = """
let handler;const button={dataset:{},style:{},addEventListener:(_,fn)=>handler=fn};
global.document={getElementById:id=>id==='raven-student-assistant'?button:{style:{}}};
let target=null;global.window={location:{pathname:'/lms/courses/course',assign:path=>target=path},csrf_token:'csrf'};
global.fetch=async()=>({ok:true,json:async()=>({message:{raven_path:'/raven/dm-channel/parent',assistant_auth_path:AUTH_PATH}})});
""".replace("AUTH_PATH", json.dumps(auth_path))
    result = subprocess.run(["node", "-e", harness + script + ";handler().then(()=>process.stdout.write(JSON.stringify(target)));"], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


def test_asset_revision_in_html_matches_actual_shipped_javascript_bytes(browser):
    import hashlib
    module, _ = browser
    response=Response('<head></head>',mimetype="text/html")
    module.include_raven_browser_adapter(response,types.SimpleNamespace(path="/raven/dm-channel/parent",method="GET"))
    digest=hashlib.sha256((APP/"raven_chat_bridge/public/js/browser_auth.js").read_bytes()).hexdigest()
    assert f'src="{module.ASSET}?v={digest}"' in response.get_data(as_text=True)
