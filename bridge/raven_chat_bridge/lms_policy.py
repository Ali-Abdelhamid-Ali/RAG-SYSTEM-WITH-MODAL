"""University deny-only policy; this never grants native LMS permissions.

Use eye_college's parent and Education Course traversal, rather than copying
title checks or relying on the indexing principal's privileged roles.
"""
from importlib import import_module

import frappe


def visible(doctype: str, name: str) -> bool:
    if doctype not in {'LMS Course', 'Course Chapter', 'Course Lesson'} or not isinstance(name, str) or not name:
        raise frappe.PermissionError('Raven LMS policy is unavailable')
    try:
        apps = frappe.get_installed_apps()
        if not isinstance(apps, (list, tuple)) or any(not isinstance(app, str) for app in apps):
            raise ValueError('invalid installed apps')
        if 'eye_college' not in apps:
            return True
        marked = import_module('eye_college.demo.isolation').record_is_demo(doctype, name)
        if type(marked) is not bool:
            raise ValueError('invalid native policy result')
        return not marked
    except Exception:  # noqa: BLE001 - missing/broken native policy must deny without leaking details
        raise frappe.PermissionError('Raven LMS policy is unavailable') from None
