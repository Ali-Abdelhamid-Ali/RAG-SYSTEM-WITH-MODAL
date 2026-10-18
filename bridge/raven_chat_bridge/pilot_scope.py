"""Optional, centrally enforced single-student LMS pilot boundary.

No application imports: authorization must remain usable before provisioning,
from hooks, queued workers, and signed service endpoints alike.
"""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps
from types import MappingProxyType

import frappe

_PREFIX = "raven_chat_bridge_pilot_"
_REQUEST_SCOPE = ContextVar("raven_bridge_pilot_scope", default=None)


def request_boundary(function):
    """One immutable authorization snapshot per invocation, reset even on error.

    The first scope is populated only by the endpoint's post-signature gate.
    No snapshot survives a request, worker invocation, or callback.
    """
    @wraps(function)
    def bounded(*args, **kwargs):
        token = _REQUEST_SCOPE.set({"scope": None})
        try:
            return function(*args, **kwargs)
        finally:
            _REQUEST_SCOPE.reset(token)
    return bounded


def _snapshot(current):
    immutable = MappingProxyType(current)
    invocation = _REQUEST_SCOPE.get()
    if invocation is not None:
        invocation["scope"] = immutable
    return immutable


def config_bool(key, default=False):
    """Accept JSON booleans and persisted Frappe 0/1, never truthy strings."""
    value = frappe.conf.get(key, default)
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise frappe.ValidationError("Bridge boolean configuration is invalid")


def enabled() -> bool:
    conf = getattr(frappe, "conf", {})
    if _PREFIX + "enabled" not in conf and any(str(key).startswith(_PREFIX) for key in conf):
        _deny()
    try:
        return config_bool(_PREFIX + "enabled")
    except frappe.ValidationError:
        _deny()


def _deny():
    raise frappe.PermissionError("Raven pilot scope is not authorized")


def _text(key):
    value = frappe.conf.get(_PREFIX + key)
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 255:
        _deny()
    return value


def scope(*, discovery=False):
    if not enabled():
        return None
    invocation = _REQUEST_SCOPE.get()
    if invocation is not None and invocation["scope"] is not None:
        current = invocation["scope"]
        if current["phase"] == "discovery" and not discovery:
            _deny()
        return current
    site, user, phase = (_text(key) for key in ("site", "user", "phase"))
    if getattr(getattr(frappe, "local", None), "site", None) != site or phase not in {"discovery", "bootstrap", "bound"}:
        _deny()
    if phase == "discovery" and not discovery:
        _deny()
    users = frappe.get_all("User", filters={"name": user}, fields=["name", "enabled"], limit=2)
    if len(users) != 1 or users[0].get("name") != user or users[0].get("enabled") != 1:
        _deny()
    configured_roles = frappe.conf.get("raven_chat_bridge_student_roles")
    if isinstance(configured_roles, str):
        configured_roles = [item.strip() for item in configured_roles.split(",") if item.strip()]
    elif isinstance(configured_roles, (list, tuple)):
        configured_roles = [item.strip() for item in configured_roles if isinstance(item, str) and item.strip()]
    else:
        legacy = frappe.conf.get("raven_chat_bridge_student_role")
        configured_roles = [legacy.strip()] if isinstance(legacy, str) and legacy.strip() else []
    if not configured_roles:
        _deny()
    roles = frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User"}, fields=["parent", "role"], limit=101)
    if len(roles) > 100 or not any(row.get("parent") == user and row.get("role") in configured_roles for row in roles):
        _deny()
    require_student = config_bool("raven_chat_bridge_require_student_record", True)
    if require_student and not frappe.db.exists("Student", {"user": user}):
        _deny()
    if phase == "discovery":
        return _snapshot({"site": site, "user": user, "phase": phase})
    course = _text("course")
    # Exact comparisons after ORM filters also defeat case/PAD SPACE collation.
    enrollments = frappe.get_all("LMS Enrollment", filters={"member": user, "course": course}, fields=["member", "course"], limit=2)
    courses = frappe.get_all("LMS Course", filters={"name": course}, fields=["name", "published", "upcoming"], limit=2)
    if not any(row.get("member") == user and row.get("course") == course for row in enrollments):
        _deny()
    if len(courses) != 1 or courses[0].get("name") != course or courses[0].get("published") != 1 or courses[0].get("upcoming") not in (0, False, None):
        _deny()
    return _snapshot({"site": site, "user": user, "course": course, "phase": phase})


def require_identity(user, *, bootstrap=False, discovery=False):
    if not enabled():
        return
    # Reject another identity before querying even the pilot student's data.
    if user != _text("user"):
        _deny()
    current = scope(discovery=discovery)
    if current["phase"] == "discovery" and discovery:
        return
    if not bootstrap and current["phase"] != "bound":
        _deny()


def require_channel(user, channel):
    require_identity(user)
    if not enabled():
        return
    parent = _text("parent_channel")
    threads = frappe.conf.get(_PREFIX + "thread_channels")
    if not isinstance(threads, list) or len(threads) > 100 or any(not isinstance(item, str) or not item or item != item.strip() for item in threads):
        _deny()
    if channel != parent and channel not in threads:
        _deny()
    if channel != parent:
        record = frappe.get_doc("Raven Channel", channel)
        root = getattr(record, "channel_name", None)
        if not getattr(record, "is_thread", False) or not root or frappe.db.get_value("Raven Message", root, "channel_id") != parent:
            _deny()


def require_lms():
    current = scope()
    if current and current["phase"] != "bound":
        _deny()
    return current


def course_filters(doctype):
    current = require_lms()
    return ({"name" if doctype == "LMS Course" else "course": current["course"]} if current else {})


def course_allowed(course):
    current = require_lms()
    return current is None or course == current["course"]


def deny_optional_feature():
    if enabled():
        _deny()
