"""The console's ASGI application: Swagger UI, the signing relay and the chunk view.

* ``GET /docs`` is Swagger UI for the API's *own* OpenAPI document, fetched
  live from the API and annotated with the purpose each operation is signed
  with.  An identity bar on the page picks who the console signs as.
* Every ``/v1/...`` request is relayed to the API.  When the API's gate
  (``service_route_policy``) covers the path, the console signs the exact
  bytes it forwards, with that purpose and the claims that purpose needs, as
  the Raven bridge would.  The response comes back unchanged.
* ``/dev-console/chunks`` (page) and ``/dev-console/api/chunks`` (JSON) show a
  library version's chunks from Qdrant and from the database, read-only.

The relay never forwards a browser-supplied credential or routing header: it
forwards only ``FORWARDED_REQUEST_HEADERS`` and adds its own signature.  It
logs no request content, no claim value and no key.
"""
from __future__ import annotations

import copy
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from qdrant_client import QdrantClient
from starlette.concurrency import run_in_threadpool

from scr.integrations.service_auth import service_route_policy
from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES

from .chunks import DatabaseChunkReader, QdrantChunkReader, make_read_only_engine, summarize_lengths
from .config import (
    IDENTITIES,
    SITE,
    ConsoleSettings,
    Identity,
    identity_by_key,
    validate_channel,
    validate_synthetic_user,
)
from .signing import ClaimsRefused, ConsoleSigner, SigningUnavailable, claims_for

LOGGER = logging.getLogger("raven.dev_console")

IDENTITY_HEADER = "x-dev-console-as"
USER_HEADER = "x-dev-console-user"
CHANNEL_HEADER = "x-dev-console-channel"
SITE_HEADER = "x-dev-console-site"
#: The only request headers relayed.  Anything a browser sends as a credential
#: or a routing claim (``authorization``, ``cookie``, ``signature*``,
#: ``x-chat-owner``, ``x-raven-*``, ``host``) is dropped; the console adds its own.
FORWARDED_REQUEST_HEADERS = frozenset({"content-type", "accept", "accept-language"})
_DROPPED_RESPONSE_HEADERS = frozenset(
    {"connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding", "server", "date"}
)
#: Routing headers the API documents for the signed bridge.  The console signs
#: them itself, so Swagger must not offer them as editable fields.
_SIGNED_HEADER_PARAMETERS = frozenset({"x-chat-owner", "x-raven-channel"})
_RELAYED_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
UPSTREAM_TIMEOUT = httpx.Timeout(180.0, connect=10.0)
OPENAPI_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
CONSOLE_TAG = "dev-console (محلي، قراءة فقط)"
SWAGGER_JS_URL = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"
SWAGGER_CSS_URL = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"


def refusal(status_code: int, code: str) -> JSONResponse:
    """The API's own error envelope, with a fixed console code and no request text."""

    return JSONResponse({"error": code, "detail": code, "request_id": None}, status_code=status_code)


@dataclass
class _ConsoleState:
    settings: ConsoleSettings
    signer: ConsoleSigner
    client: httpx.AsyncClient
    qdrant_client: Any = None
    database_engine: Any = None
    owns_qdrant: bool = False
    owns_engine: bool = False

    def qdrant(self) -> Any:
        if self.qdrant_client is None and self.settings.qdrant_url is not None:
            self.qdrant_client = QdrantClient(url=self.settings.qdrant_url, timeout=10)
            self.owns_qdrant = True
        return self.qdrant_client

    def engine(self) -> Any:
        if self.database_engine is None and self.settings.database_url is not None:
            self.database_engine = make_read_only_engine(self.settings.database_url)
            self.owns_engine = True
        return self.database_engine


def _unconfigured(settings: ConsoleSettings, source: str) -> str:
    """``..._not_local`` when a non-local URL was dropped, else ``..._not_configured``."""

    return f"dev_console_{source}_not_local" if source in settings.refused_sources else f"dev_console_{source}_not_configured"


def _qdrant_section(state: _ConsoleState, version_id: UUID | None, resource_id: UUID | None) -> dict[str, Any]:
    """The Qdrant half of the chunk view; every failure is one fixed code."""

    try:
        client = state.qdrant()
        if client is None:
            return {"available": False, "error": _unconfigured(state.settings, "qdrant")}
        collections = QdrantChunkReader(client).chunks(version_id=version_id, resource_id=resource_id)
    except Exception:  # noqa: BLE001 - a client message may quote the URL
        LOGGER.warning("dev console: qdrant read failed")
        return {"available": False, "error": "dev_console_qdrant_unavailable"}
    return {
        "available": True,
        "collections": [{**item, "lengths": summarize_lengths(item.get("chunks", []))} for item in collections],
    }


def _database_section(state: _ConsoleState, version_id: UUID | None, resource_id: UUID | None) -> dict[str, Any]:
    """The database half of the chunk view; every failure is one fixed code."""

    try:
        engine = state.engine()
        if engine is None:
            return {"available": False, "error": _unconfigured(state.settings, "database")}
        detail = DatabaseChunkReader(engine).version(version_id=version_id, resource_id=resource_id)
    except Exception:  # noqa: BLE001 - a driver message may quote the URL
        LOGGER.warning("dev console: database read failed")
        return {"available": False, "error": "dev_console_database_unavailable"}
    return {"available": True, **detail, "lengths": summarize_lengths(detail.get("chunks", []))}


def _resolve_identity(request: Request) -> tuple[Identity | None, str | None]:
    """The selected identity and channel, validated.  Raises ``ClaimsRefused``."""

    identity: Identity | None = None
    custom = request.headers.get(USER_HEADER)
    selected = request.headers.get(IDENTITY_HEADER)
    if custom:
        try:
            identity = Identity("custom", validate_synthetic_user(custom), "custom", "custom")
        except ValueError:
            raise ClaimsRefused("dev_console_identity_refused") from None
    elif selected:
        try:
            identity = identity_by_key(selected)
        except KeyError:
            raise ClaimsRefused("dev_console_unknown_identity") from None
    channel = request.headers.get(CHANNEL_HEADER) or (identity.default_channel if identity else None)
    if channel is not None:
        try:
            validate_channel(channel)
        except ValueError:
            raise ClaimsRefused("dev_console_channel_refused") from None
    return identity, channel


async def _read_bounded_body(request: Request, limit: int) -> bytes | None:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > limit):
        return None
    received: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        received.append(chunk)
    return b"".join(received)


def annotate_openapi(upstream: dict[str, Any], console: dict[str, Any]) -> dict[str, Any]:
    """The API's document as Swagger should see it through the console.

    * ``servers`` is dropped, so "Try it out" goes to the console;
    * each operation is labelled with the purpose the console will sign it with
      (``x-dev-console-purpose``), taken from the API's gate;
    * the signed routing headers stop being editable fields;
    * the console's own read-only endpoints are added under one tag.
    """

    spec = copy.deepcopy(upstream)
    spec.pop("servers", None)
    info = spec.setdefault("info", {})
    info["description"] = (
        "**عبر الـdev signing console المحلي.** كل طلب من هنا بيتوقّع بنفس طريقة الـbridge "
        f"(RFC 9421) للـsite المحلي `{SITE}` فقط، بالـpurpose اللي الـAPI نفسه بيطلبه للمسار. "
        "اختار «اعمل كأني» من الشريط اللي فوق.\n\n" + str(info.get("description") or "")
    )
    for path, methods in (spec.get("paths") or {}).items():
        policy = service_route_policy(path)
        for method, operation in methods.items():
            if not isinstance(operation, dict) or method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            purpose = None if policy is None else policy.purpose.value
            operation["x-dev-console-purpose"] = purpose
            parameters = operation.get("parameters")
            if isinstance(parameters, list):
                operation["parameters"] = [
                    parameter
                    for parameter in parameters
                    if not (
                        isinstance(parameter, dict)
                        and parameter.get("in") == "header"
                        and str(parameter.get("name", "")).lower() in _SIGNED_HEADER_PARAMETERS
                    )
                ]
            note = (
                "غير موقّع (health)." if purpose is None
                else f"الـconsole بيوقّع الطلب ده بـpurpose `{purpose}`."
            )
            operation["description"] = f"**{note}**\n\n" + str(operation.get("description") or "")
    paths = spec.setdefault("paths", {})
    for path, methods in (console.get("paths") or {}).items():
        paths[path] = methods
    tags = spec.setdefault("tags", [])
    tags.append({"name": CONSOLE_TAG, "description": "أدوات الـconsole المحلية: قراءة فقط من Qdrant والـDB."})
    return spec


def create_console_app(
    settings: ConsoleSettings,
    *,
    signer: ConsoleSigner,
    upstream: httpx.AsyncBaseTransport | None = None,
    qdrant_client: Any = None,
    database_engine: Any = None,
) -> FastAPI:
    """Build the console.  ``upstream``/``qdrant_client``/``database_engine`` are test seams."""

    state = _ConsoleState(
        settings=settings,
        signer=signer,
        # ``trust_env=False``: a proxy variable must never carry signed
        # requests (or the replies they return) off the host.
        client=httpx.AsyncClient(transport=upstream, timeout=UPSTREAM_TIMEOUT, trust_env=False),
        qdrant_client=qdrant_client,
        database_engine=database_engine,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        LOGGER.info("dev console ready: %d signing purposes loaded for %s", len(signer.purposes), SITE)
        for source in settings.refused_sources:
            LOGGER.warning("dev console: the configured %s URL is not local; that chunk source is disabled", source)
        try:
            yield
        finally:
            await state.client.aclose()
            if state.owns_qdrant and state.qdrant_client is not None:
                state.qdrant_client.close()
            if state.owns_engine and state.database_engine is not None:
                state.database_engine.dispose()

    app = FastAPI(
        title="Raven dev signing console",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.dev_console = state

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse("/docs")

    @app.get("/docs", include_in_schema=False)
    async def docs() -> HTMLResponse:
        return HTMLResponse(SWAGGER_PAGE)

    @app.get("/dev-console/chunks", include_in_schema=False)
    async def chunks_page() -> HTMLResponse:
        return HTMLResponse(CHUNKS_PAGE)

    @app.get("/dev-console/api/status", tags=[CONSOLE_TAG], summary="حالة الـconsole")
    async def status() -> dict[str, Any]:
        return {
            "site": SITE,
            "api_url": settings.api_url,
            "signing_purposes": sorted(purpose.value for purpose in signer.purposes),
            "qdrant_configured": settings.qdrant_url is not None or state.qdrant_client is not None,
            "database_configured": settings.database_url is not None or state.database_engine is not None,
            "refused_sources": list(settings.refused_sources),
        }

    @app.get("/dev-console/api/identities", tags=[CONSOLE_TAG], summary="المستخدمين التجريبيين المتاحين")
    async def identities() -> dict[str, Any]:
        return {
            "site": SITE,
            "identities": [
                {
                    "key": identity.key,
                    "user_id": identity.user_id,
                    "role": identity.role,
                    "label": identity.label,
                    "default_channel": identity.default_channel,
                }
                for identity in IDENTITIES
            ],
        }

    @app.get("/dev-console/api/versions", tags=[CONSOLE_TAG], summary="آخر الملفات/النسخ المرفوعة (من الـDB، قراءة فقط)")
    async def versions(limit: int = Query(25, ge=1, le=100)) -> Response:
        try:
            engine = state.engine()
            if engine is None:
                return refusal(503, _unconfigured(settings, "database"))
            rows = await run_in_threadpool(DatabaseChunkReader(engine).recent_versions, limit=limit)
        except Exception:  # noqa: BLE001 - a driver message may quote the URL
            LOGGER.warning("dev console: database read failed")
            return refusal(502, "dev_console_database_unavailable")
        return JSONResponse({"versions": rows})

    @app.get("/dev-console/api/chunks", tags=[CONSOLE_TAG], summary="الـchunks بتاعة ملف (version أو resource)، قراءة فقط")
    async def chunks(version_id: UUID | None = None, resource_id: UUID | None = None) -> Response:
        if (version_id is None) == (resource_id is None):
            return refusal(422, "dev_console_one_of_version_id_or_resource_id")
        result: dict[str, Any] = {
            "version_id": None if version_id is None else str(version_id),
            "resource_id": None if resource_id is None else str(resource_id),
        }
        result["qdrant"] = await run_in_threadpool(_qdrant_section, state, version_id, resource_id)
        result["database"] = await run_in_threadpool(_database_section, state, version_id, resource_id)
        return JSONResponse(result)

    console_routes = list(app.routes)

    @app.get("/openapi.json", include_in_schema=False)
    async def openapi() -> JSONResponse:
        console_spec = get_openapi(title=app.title, version=app.version, routes=console_routes)
        try:
            response = await state.client.get(f"{settings.api_url}/openapi.json", timeout=OPENAPI_TIMEOUT)
            response.raise_for_status()
            upstream_spec = response.json()
            if not isinstance(upstream_spec, dict):
                raise ValueError
        except Exception:  # noqa: BLE001 - the console still documents itself
            LOGGER.warning("dev console: the API OpenAPI document is unavailable")
            upstream_spec = {
                "openapi": console_spec.get("openapi", "3.1.0"),
                "info": {
                    "title": "Raven API (غير متاح)",
                    "version": "unavailable",
                    "description": "الـAPI مش شغال أو الـdocs مقفولة. شغّل الـstack المعزول الأول.",
                },
                "paths": {},
            }
        return JSONResponse(annotate_openapi(upstream_spec, console_spec))

    @app.api_route("/v1/{rest:path}", methods=_RELAYED_METHODS, include_in_schema=False)
    async def relay(request: Request, rest: str) -> Response:
        del rest
        site = request.headers.get(SITE_HEADER)
        if site is not None and site != SITE:
            return refusal(400, "dev_console_site_refused")
        scope_path = request.scope["path"]
        policy = service_route_policy(scope_path)
        limit = MAX_SIGNED_BODY_BYTES if policy is None else policy.maximum_bytes
        body = await _read_bounded_body(request, limit)
        if body is None:
            return refusal(413, "dev_console_request_too_large")
        raw_path = request.scope.get("raw_path") or scope_path.encode("ascii")
        query = request.scope.get("query_string") or b""
        try:
            target = httpx.URL(
                settings.api_url + raw_path.decode("ascii") + (("?" + query.decode("ascii")) if query else "")
            )
        except (UnicodeDecodeError, httpx.InvalidURL):
            return refusal(400, "dev_console_invalid_target")
        headers = {name: value for name, value in request.headers.items() if name.lower() in FORWARDED_REQUEST_HEADERS}
        purpose_label = "none"
        if policy is not None:
            try:
                identity, channel = _resolve_identity(request)
                claims = claims_for(scope_path, identity, channel)
            except ClaimsRefused as refused:
                return refusal(400, refused.code)
            try:
                headers.update(
                    signer.sign(
                        purpose=policy.purpose,
                        method=request.method,
                        url=target,
                        body=body,
                        claims=claims,
                        content_type=request.headers.get("content-type"),
                    )
                )
            except SigningUnavailable:
                LOGGER.warning("dev console: no usable %s keyring", policy.purpose.value)
                return refusal(503, "dev_console_signing_unavailable")
            purpose_label = policy.purpose.value
        try:
            upstream_response = await state.client.request(request.method, target, content=body, headers=headers)
        except httpx.HTTPError:
            LOGGER.warning("dev console: the API is unreachable")
            return refusal(502, "dev_console_upstream_unavailable")
        response = Response(content=upstream_response.content, status_code=upstream_response.status_code)
        for name, value in upstream_response.headers.multi_items():
            if name.lower() not in _DROPPED_RESPONSE_HEADERS:
                response.headers.append(name, value)
        response.headers["x-dev-console-purpose"] = purpose_label
        return response

    return app


SWAGGER_PAGE = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Raven dev console</title>
<link rel="stylesheet" href="{SWAGGER_CSS_URL}">
<style>
  #dev-bar {{ position: sticky; top: 0; z-index: 10; display: flex; flex-wrap: wrap; gap: 12px; align-items: center;
    padding: 10px 16px; background: #1f2937; color: #f9fafb; font: 14px system-ui, sans-serif; direction: rtl; }}
  #dev-bar label {{ display: flex; gap: 6px; align-items: center; }}
  #dev-bar input, #dev-bar select {{ padding: 4px 6px; border-radius: 4px; border: 1px solid #9ca3af; }}
  #dev-bar a {{ color: #93c5fd; }}
  #dev-bar code {{ background: #374151; padding: 1px 4px; border-radius: 3px; }}
</style>
</head>
<body>
<div id="dev-bar">
  <strong>Dev signing console</strong>
  <span>الـsite: <code>{SITE}</code></span>
  <label>اعمل كأني:
    <select id="dev-as"><option value="">(بدون هوية)</option></select>
  </label>
  <label>أو مستخدم تجريبي: <input id="dev-user" placeholder="name@example.invalid" size="34"></label>
  <label>الـchannel: <input id="dev-channel" placeholder="raven channel id" size="14"></label>
  <span id="dev-who"></span>
  <a href="/dev-console/chunks" target="_blank">عرض الـchunks</a>
</div>
<div id="swagger-ui"></div>
<script src="{SWAGGER_JS_URL}"></script>
<script>
(function () {{
  var KEY = "raven-dev-console-identity";
  var select = document.getElementById("dev-as");
  var user = document.getElementById("dev-user");
  var channel = document.getElementById("dev-channel");
  var who = document.getElementById("dev-who");
  var saved = {{}};
  try {{ saved = JSON.parse(window.localStorage.getItem(KEY) || "{{}}"); }} catch (e) {{ saved = {{}}; }}
  function persist() {{
    try {{ window.localStorage.setItem(KEY, JSON.stringify({{as: select.value, user: user.value, channel: channel.value}})); }} catch (e) {{}}
    var text = user.value ? user.value : (select.selectedOptions[0] ? select.selectedOptions[0].dataset.user || "" : "");
    who.textContent = text ? ("← " + text) : "";
  }}
  fetch("/dev-console/api/identities").then(function (r) {{ return r.json(); }}).then(function (data) {{
    data.identities.forEach(function (identity) {{
      var option = document.createElement("option");
      option.value = identity.key;
      option.textContent = identity.label + " (" + identity.role + ")";
      option.dataset.user = identity.user_id;
      option.dataset.channel = identity.default_channel || "";
      select.appendChild(option);
    }});
    if (saved.as) {{ select.value = saved.as; }}
    if (saved.user) {{ user.value = saved.user; }}
    if (saved.channel) {{ channel.value = saved.channel; }}
    persist();
  }});
  select.addEventListener("change", function () {{
    var option = select.selectedOptions[0];
    if (option && option.dataset.channel && !channel.value) {{ channel.value = option.dataset.channel; }}
    persist();
  }});
  user.addEventListener("input", persist);
  channel.addEventListener("input", persist);
  window.ui = SwaggerUIBundle({{
    url: "/openapi.json",
    dom_id: "#swagger-ui",
    deepLinking: true,
    persistAuthorization: false,
    requestInterceptor: function (request) {{
      if (select.value) {{ request.headers["X-Dev-Console-As"] = select.value; }}
      if (user.value) {{ request.headers["X-Dev-Console-User"] = user.value; }}
      if (channel.value) {{ request.headers["X-Dev-Console-Channel"] = channel.value; }}
      request.headers["X-Dev-Console-Site"] = "{SITE}";
      return request;
    }}
  }});
}})();
</script>
</body>
</html>
"""


CHUNKS_PAGE = """<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Library chunks</title>
<style>
  :root { --bg: #ffffff; --fg: #111827; --muted: #6b7280; --line: #e5e7eb; --card: #f9fafb; }
  @media (prefers-color-scheme: dark) { :root { --bg: #111827; --fg: #f9fafb; --muted: #9ca3af; --line: #374151; --card: #1f2937; } }
  body { margin: 0; padding: 16px; background: var(--bg); color: var(--fg); font: 14px system-ui, sans-serif; }
  form { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 12px; }
  input { padding: 6px; min-width: 22em; max-width: 100%; }
  table { border-collapse: collapse; width: 100%; margin: 8px 0 24px; }
  th, td { border: 1px solid var(--line); padding: 6px; vertical-align: top; text-align: start; }
  td.text { white-space: pre-wrap; direction: auto; unicode-bidi: plaintext; }
  .muted { color: var(--muted); }
  details { background: var(--card); padding: 4px 8px; }
  pre { white-space: pre-wrap; direction: ltr; text-align: left; margin: 0; }
  h2, h3 { margin: 16px 0 6px; }
</style>
</head>
<body>
<h1>الـchunks بتاعة ملف (قراءة فقط)</h1>
<p class="muted">من Qdrant (scroll بفلتر الـversion) ومن الـDB (<code>extraction_manifest</code>). الصفحة دي ما بتكتبش حاجة.</p>
<form id="lookup">
  <input id="version" placeholder="version_id (UUID)">
  <span>أو</span>
  <input id="resource" placeholder="resource_id (UUID)">
  <button type="submit">اعرض</button>
  <a href="/docs">رجوع لـSwagger</a>
</form>
<div id="recent"></div>
<div id="out"></div>
<script>
function el(tag, text, cls) { var node = document.createElement(tag); if (text !== undefined && text !== null) { node.textContent = String(text); } if (cls) { node.className = cls; } return node; }
function table(chunks, withPoint) {
  var t = el("table");
  var head = el("tr");
  ["#", "الصفحة", "الطول", "النص", "الـpayload"].forEach(function (h) { head.appendChild(el("th", h)); });
  t.appendChild(head);
  chunks.forEach(function (c) {
    var row = el("tr");
    row.appendChild(el("td", c.chunk_index));
    row.appendChild(el("td", c.pages && c.pages.length ? c.pages.join("، ") : (c.page === null || c.page === undefined ? "—" : c.page)));
    row.appendChild(el("td", c.length));
    row.appendChild(el("td", c.text, "text"));
    var cell = el("td");
    var d = el("details");
    d.appendChild(el("summary", withPoint ? ("point " + c.point_id) : "manifest"));
    d.appendChild(el("pre", JSON.stringify(c.payload, null, 2)));
    cell.appendChild(d);
    row.appendChild(cell);
    t.appendChild(row);
  });
  return t;
}
function render(data) {
  var out = document.getElementById("out");
  out.textContent = "";
  var db = data.database || {};
  out.appendChild(el("h2", "الـDB"));
  if (!db.available) { out.appendChild(el("p", db.error, "muted")); }
  else if (!db.found) { out.appendChild(el("p", "مش موجود في الـDB.", "muted")); }
  else {
    out.appendChild(el("p", "الملف: " + db.resource.title + " — scope: " + db.resource.scope + " — publication: " + db.resource.publication_state));
    if (db.version) { out.appendChild(el("p", "النسخة " + db.version.version_number + " (" + db.version.id + ") — state: " + db.version.state + " — profile: " + db.version.index_profile)); }
    (db.jobs || []).forEach(function (j) { out.appendChild(el("p", "job " + j.kind + ": " + j.state + (j.failure_code ? " (" + j.failure_code + ")" : "") + " — attempts " + j.attempts, "muted")); });
    out.appendChild(el("h3", "chunks من الـmanifest: " + db.lengths.count + " (الطول: أقل " + db.lengths.min + "، أكبر " + db.lengths.max + ")"));
    out.appendChild(table(db.chunks || [], false));
  }
  var q = data.qdrant || {};
  out.appendChild(el("h2", "Qdrant"));
  if (!q.available) { out.appendChild(el("p", q.error, "muted")); return; }
  q.collections.forEach(function (c) {
    if (!c.exists) { out.appendChild(el("p", c.collection + ": الـcollection مش موجودة.", "muted")); return; }
    out.appendChild(el("h3", c.collection + " (" + c.index_profile + "): " + c.count + " chunk" + (c.truncated ? " (مقطوعة)" : "")));
    if (c.count) { out.appendChild(table(c.chunks, true)); }
  });
}
function lookup(version, resource) {
  var query = version ? ("version_id=" + encodeURIComponent(version)) : ("resource_id=" + encodeURIComponent(resource));
  fetch("/dev-console/api/chunks?" + query).then(function (r) { return r.json(); }).then(render);
}
document.getElementById("lookup").addEventListener("submit", function (event) {
  event.preventDefault();
  lookup(document.getElementById("version").value.trim(), document.getElementById("resource").value.trim());
});
fetch("/dev-console/api/versions?limit=15").then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
  if (!data) { return; }
  var box = document.getElementById("recent");
  box.appendChild(el("h2", "آخر النسخ المرفوعة"));
  data.versions.forEach(function (v) {
    var link = el("a", v.title + " — v" + v.version_number + " — " + v.state + " — " + (v.source_name || ""));
    link.href = "#";
    link.addEventListener("click", function (event) { event.preventDefault(); document.getElementById("version").value = v.version_id; lookup(v.version_id, ""); });
    var p = el("p"); p.appendChild(link); box.appendChild(p);
  });
});
var params = new URLSearchParams(window.location.search);
if (params.get("version_id") || params.get("resource_id")) { lookup(params.get("version_id"), params.get("resource_id")); }
</script>
</body>
</html>
"""
