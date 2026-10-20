"""The university's deny-only LMS policy, without granting native permissions.

The audited eye_college.demo.isolation.record_is_demo follows explicit parent
and Education Course links (source SHA e28f73d8c0f5e7da6c82a9269e1b5125b7a6f6fe2a8e52d2ec6bc1fb42d7b0a2).
Do not substitute a title prefix check or the service user's privileged roles.
"""
from importlib import import_module

import frappe


def visible(doctype: str, name: str) -> bool:
    if doctype not in {"LMS Course", "Course Chapter", "Course Lesson"} or not isinstance(name, str) or not name:
        raise frappe.PermissionError("Raven LMS policy is unavailable")
    getter = getattr(frappe, "get_installed_apps", None)
    try:
        if not callable(getter):
            raise ValueError("installed apps unavailable")
        apps = getter()
        if not isinstance(apps, (list, tuple)) or any(not isinstance(app, str) for app in apps):
            raise ValueError("invalid installed apps")
        if "eye_college" not in apps:
            return True
        native = import_module("eye_college.demo.isolation")
        marked = native.record_is_demo(doctype, name)
        if type(marked) is not bool:
            raise ValueError("invalid native policy result")
        return not marked
    except Exception:
        raise frappe.PermissionError("Raven LMS policy is unavailable") from None
