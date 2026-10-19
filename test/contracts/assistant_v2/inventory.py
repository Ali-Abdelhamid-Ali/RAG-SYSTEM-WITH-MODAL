"""Static exposure census. Never imports application or Frappe modules."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
VERBS = {"get", "post", "put", "patch", "delete", "websocket"}


def exposures() -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for source in sorted((ROOT / "scr").rglob("*.py")):
        if "build" in source.parts:
            continue
        tree = ast.parse(source.read_text())
        constants = {"LMS_SYNC_ROUTE_PREFIX": "/v1/admin/lms-sync/"}
        def value(n: ast.AST, constants=constants) -> str:
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                return n.value
            if isinstance(n, ast.Name):
                return constants.get(n.id, "")
            if isinstance(n, ast.JoinedStr):
                return "".join(value(x.value) if isinstance(x, ast.FormattedValue) else value(x) for x in n.values)
            return ""
        prefix = ""
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and value(node.value):
                        constants[target.id] = value(node.value)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "APIRouter":
                prefix = next((value(k.value) for k in node.keywords if k.arg == "prefix"), "")
        def add(method: str, path: str, source=source) -> None:
            if path.startswith("/v1"):
                found.append({"source": source.relative_to(ROOT).as_posix(), "method": method, "route": path})
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in node.decorator_list:
                    if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in VERBS and d.args:
                        route = value(d.args[0])
                        if source.parent == ROOT / "scr/routes":
                            route = "/v1" + prefix + route
                        add(d.func.attr.upper(), route)
        if source.relative_to(ROOT).as_posix() == "scr/integrations/browser_auth/http.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.Tuple) and len(node.elts) == 3:
                    method, path = value(node.elts[0]), value(node.elts[1])
                    if method in {v.upper() for v in VERBS}:
                        add(method, path)
    for source in sorted((ROOT / "bridge/raven_chat_bridge").rglob("*.py")):
        tree = ast.parse(source.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "whitelist" for d in node.decorator_list):
                module = ".".join(source.relative_to(ROOT / "bridge").with_suffix("").parts)
                found.append({"source": source.relative_to(ROOT).as_posix(), "method": "RPC", "route": module + "." + node.name})
    hooks = ROOT / "bridge/raven_chat_bridge/hooks.py"
    if hooks.exists():
        for node in ast.walk(ast.parse(hooks.read_text())):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "override_whitelisted_methods" for t in node.targets):
                for original in ast.literal_eval(node.value):
                    found.append({"source": "bridge/raven_chat_bridge/hooks.py", "method": "RPC-ALIAS", "route": original})
    return sorted(found, key=lambda x: (x["source"], x["route"], x["method"]))
