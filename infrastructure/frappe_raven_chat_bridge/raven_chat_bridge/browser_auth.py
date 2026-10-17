"""Opt-in Raven asset delivery; the external assistant owns OAuth and tokens."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from html import escape
from html.parser import HTMLParser
import re
from types import SimpleNamespace
from urllib.parse import unquote

import frappe

from . import pilot_scope
from .browser_handoff import browser_dispatch_enabled
from .provisioning import _authenticated_student_user
from .events import _student_and_bot, _has_current_channel_access, _is_owned_parent_dm, _authorized_thread_bot

ASSET = "/assets/raven_chat_bridge/js/browser_auth.js"
MARKER = "raven-bridge-browser-auth"


class _HeadAnchor(HTMLParser):
    def __init__(self, text):
        super().__init__(convert_charrefs=False)
        self.offsets = [0]
        for line in text.splitlines(keepends=True):
            self.offsets.append(self.offsets[-1] + len(line))
        self.anchor = None
        self.feed(text)

    def handle_endtag(self, tag):
        if tag == "head" and self.anchor is None:
            line, column = self.getpos()
            self.anchor = self.offsets[line - 1] + column


def _asset_url():
    digest = sha256((Path(__file__).parent / "public/js/browser_auth.js").read_bytes()).hexdigest()
    return ASSET + "?v=" + digest


def _prefix():
    value = frappe.conf.get("raven_chat_bridge_browser_api_prefix", "/assistant-api")
    if not isinstance(value, str) or re.fullmatch(r"/[a-z0-9][a-z0-9-]{0,47}", value) is None:
        raise frappe.ValidationError("Raven browser API prefix is invalid")
    return value


def assistant_auth_path():
    """A fixed local start URL for the existing LMS button, never a return URL."""
    if frappe.conf.get("raven_chat_bridge_browser_auth_enabled") is not True:
        return None
    return _prefix() + "/auth/start"


def _csp_allows_asset(policy):
    if not policy:
        return True
    directives = {}
    for raw in policy.split(";"):
        fields = raw.split()
        if fields:
            if fields[0] in directives:
                return False
            directives[fields[0]] = fields[1:]
    sources = directives.get("script-src-elem", directives.get("script-src", directives.get("default-src")))
    return sources is None or ("'self'" in sources and "'strict-dynamic'" not in sources and "'none'" not in sources)


def _native_browser_binding(user, path):
    """Read only: never provision a bot or DM because Raven HTML was requested."""
    pair = _student_and_bot(user)
    if pair is None:
        raise frappe.PermissionError("No private assistant binding")
    raven_user, bot = pair
    if pilot_scope.enabled():
        parent_name = frappe.conf.get("raven_chat_bridge_pilot_parent_channel")
        parent = frappe.get_doc("Raven Channel", parent_name)
        candidates = [parent] if _is_owned_parent_dm(parent, raven_user, bot) else []
    else:
        by_name = {}
        fields = ["name", "is_direct_message", "is_thread", "dm_user_1", "dm_user_2"]
        for first, second in ((raven_user, bot.raven_user), (bot.raven_user, raven_user)):
            rows = frappe.get_all("Raven Channel", filters={"is_direct_message": 1, "is_thread": 0, "dm_user_1": first, "dm_user_2": second}, fields=fields, limit=2)
            for row in rows:
                record = SimpleNamespace(**row)
                if _is_owned_parent_dm(record, raven_user, bot):
                    by_name[record.name] = record
        candidates = list(by_name.values())
    if len(candidates) != 1:
        raise frappe.PermissionError("Private assistant binding is ambiguous")
    parent = candidates[0]
    pilot_scope.require_channel(user, parent.name)
    if not _has_current_channel_access(user, raven_user, parent.name):
        raise frappe.PermissionError("Private assistant membership is unavailable")
    thread = None
    route = re.fullmatch(r"/raven/dm-channel/([^/]+)/thread/([^/]+)/?", path)
    if route:
        route_parent, route_thread = (unquote(value) for value in route.groups())
        if route_parent == parent.name and _authorized_thread_bot(user, route_thread) is not None:
            native = frappe.get_doc("Raven Channel", route_thread)
            if frappe.db.get_value("Raven Message", native.channel_name, "channel_id") == parent.name:
                thread = route_thread
    return parent.name, thread


def include_raven_browser_adapter(response, request):
    """Official Frappe after_request hook; never alter unrelated/cacheable bytes."""
    if frappe.conf.get("raven_chat_bridge_browser_auth_enabled") is not True:
        return
    path = getattr(request, "path", "")
    if not (path == "/raven" or path.startswith("/raven/")):
        return
    if getattr(request, "method", "GET") != "GET" or response.status_code != 200 or response.mimetype != "text/html" or response.is_streamed:
        return
    headers = response.headers
    if headers.get("Content-Encoding", "identity").lower() != "identity":
        return
    cache = headers.get("Cache-Control", "").lower()
    if any(part in cache for part in ("public", "immutable", "s-maxage", "max-age")) and "no-store" not in cache:
        return
    if not _csp_allows_asset(headers.get("Content-Security-Policy")):
        return
    try:
        user = _authenticated_student_user()
        pilot_scope.require_identity(user)
        prefix = _prefix()
        parent, thread = _native_browser_binding(user, path)
        text = response.get_data(as_text=True)
        if MARKER in text:
            return
        anchor = _HeadAnchor(text).anchor
        if anchor is None:
            return
    except Exception:  # A denied/malformed optional adapter never fails Raven HTML.
        return
    mode = browser_dispatch_enabled()
    socket_attributes = ""
    if mode:
        site = getattr(getattr(frappe, "local", None), "site", None)
        if not isinstance(site, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,253}", site):
            return
        socket_digest = sha256((Path(__file__).parent / "public/js/socket_client.js").read_bytes()).hexdigest()
        library_digest = sha256((Path(__file__).parent / "public/js/library_panel.js").read_bytes()).hexdigest()
        style_digest = sha256((Path(__file__).parent / "public/js/library_panel.css").read_bytes()).hexdigest()
        socket_attributes = f' data-browser-dispatch="true" data-socket-site="{escape(site, quote=True)}" data-socket-asset="/assets/raven_chat_bridge/js/socket_client.js?v={socket_digest}" data-library-asset="/assets/raven_chat_bridge/js/library_panel.js?v={library_digest}" data-library-style="/assets/raven_chat_bridge/js/library_panel.css?v={style_digest}"'
    script = f'<script id="{MARKER}" defer src="{_asset_url()}" data-api-prefix="{escape(prefix, quote=True)}" data-parent-channel="{escape(parent, quote=True)}" data-initial-thread="{escape(thread or "", quote=True)}"{socket_attributes}></script>'
    response.set_data(text[:anchor] + script + text[anchor:])
    headers["Cache-Control"] = "private, no-store"
    response.vary.add("Cookie")
    headers.pop("ETag", None)
    headers.pop("Content-MD5", None)


BROWSER_THREAD_LIMIT = 64

def _native_browser_context(owner_user_id):
    """Read existing private assistant scope after one owner-only signature.

    Empty production enrollment does not prevent a student's private assistant.
    Pilot bound enrollment is checked by its exact configured course guard.
    No session impersonation, ensure_assistant, insert, save, or provisioning.
    """
    from .events import _require_callback_request
    from .service_auth import service_purpose
    from .lms_read import enrolled_live_lms_courses
    if frappe.conf.get("raven_service_auth_mode") != "signed":
        raise frappe.PermissionError("Raven browser context requires signed service authentication")
    _require_callback_request(purpose=service_purpose("native-read"), owner_user_id=owner_user_id,
        channel_id=None, require_channel_claim=False)
    # Every User/Raven/LMS data read is after freshness/replay/owner verification.
    pair = _student_and_bot(owner_user_id)
    if pair is None:
        raise frappe.PermissionError("Private assistant binding is unavailable")
    enrolled_live_lms_courses(owner_user_id, limit=512)
    parent, _ = _native_browser_binding(owner_user_id, "/raven")
    student, bot = pair
    filters = {"is_thread": 1, "is_ai_thread": 1, "is_dm_thread": 1, "thread_bot": bot.name}
    if pilot_scope.enabled():
        allowed = frappe.conf.get("raven_chat_bridge_pilot_thread_channels")
        if (not isinstance(allowed, list) or len(allowed) > BROWSER_THREAD_LIMIT
                or any(not isinstance(v, str) or not v or v != v.strip() for v in allowed)
                or len(set(allowed)) != len(allowed)):
            raise frappe.PermissionError("Private assistant thread scope is unavailable")
        if not allowed:
            return {"schema_version": 1, "owner_user_id": owner_user_id,
                "parent_channel": parent, "thread_channels": []}
        filters["name"] = ("in", allowed)
    found = frappe.get_all("Raven Channel", filters=filters, fields=["name"],
        order_by="name asc", limit=BROWSER_THREAD_LIMIT + 1)
    if not isinstance(found, list) or len(found) > BROWSER_THREAD_LIMIT:
        raise frappe.PermissionError("Private assistant thread bound exceeded")
    threads = [row.get("name") for row in found]
    if (any(not isinstance(v, str) or not v or len(v) > 255 for v in threads)
            or len(set(threads)) != len(threads)
            or (pilot_scope.enabled() and set(threads) != set(allowed))):
        raise frappe.PermissionError("Private assistant thread scope is unavailable")
    for thread in threads:
        if not _has_current_channel_access(owner_user_id, student, thread):
            raise frappe.PermissionError("Private assistant thread scope is unavailable")
        verified = _authorized_thread_bot(owner_user_id, thread)
        record = frappe.get_doc("Raven Channel", thread)
        if (verified is None or verified.name != bot.name
                or frappe.db.get_value("Raven Message", record.channel_name, "channel_id") != parent):
            raise frappe.PermissionError("Private assistant thread scope is unavailable")
    return {"schema_version": 1, "owner_user_id": owner_user_id,
        "parent_channel": parent, "thread_channels": sorted(threads)}
