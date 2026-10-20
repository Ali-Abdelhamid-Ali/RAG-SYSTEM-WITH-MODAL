"""Closed-by-default A0 configuration. Configuration contains paths, never keys."""
import json
import os
import stat
from pathlib import Path
from urllib.parse import urlsplit

import frappe


def enabled(name):
    value = frappe.conf.get(name, False)
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise frappe.ValidationError('Assistant configuration is invalid')


def profile():
    return frappe.conf.get('assistant_profile') == 'a0'


def site():
    return frappe.local.site


def queue(files=False):
    key, expected = ('assistant_files_queue', 'assistant_files') if files else ('raven_chat_bridge_queue', 'ai_chat')
    if frappe.conf.get(key, expected) != expected:
        raise frappe.ValidationError('Assistant dedicated queue is required')
    return expected


def keyring(name):
    """Read only; refuse final symlinks and group/other access. Mount read-only in Press."""
    path = Path(frappe.conf.get(name, ''))
    if not path.is_absolute():
        raise frappe.PermissionError('Assistant keyring unavailable')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 65536:
            raise frappe.PermissionError('Assistant keyring unavailable')
        with os.fdopen(fd, 'r', closefd=False) as stream:
            return json.load(stream)
    finally:
        os.close(fd)


def allowed_principal(user):
    principals = frappe.conf.get('assistant_pilot_principals', [])
    if not isinstance(principals, list) or user not in principals:
        raise frappe.PermissionError('Assistant is not authorized')


def allowed_course(course):
    courses = frappe.conf.get('assistant_pilot_courses', [])
    if not isinstance(courses, list) or course not in courses:
        raise frappe.PermissionError('Assistant is not authorized')


def backend_url():
    value = frappe.conf.get('raven_chat_service_url', '')
    parsed = urlsplit(value)
    authority = frappe.conf.get('raven_service_auth_api_authority')
    if parsed.scheme != 'https' or parsed.netloc != authority or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
        raise frappe.ValidationError('Assistant transport unavailable')
    return value.rstrip('/')


def dispatch_enabled():
    return profile() and enabled('raven_chat_bridge_enabled')


def authorization_mode():
    mode = frappe.conf.get('assistant_authorization_mode', 'fresh_reads')
    if mode not in ('fresh_reads', 'policy_locks'):
        raise frappe.ValidationError('Assistant authorization mode is invalid')
    return mode


def files_enabled():
    return profile() and enabled('raven_chat_bridge_enabled') and enabled('assistant_library_push_enabled')


def reject_client_claims():
    fields = getattr(frappe, 'form_dict', None) or {}
    if {'owner', 'owner_user_id', 'owner_pseudonym', 'site', 'source_revision', 'job_id',
        'answer_mode', 'no_evidence_reason', 'decision_policy_version', 'general_answer_policy'}.intersection(fields):
        raise frappe.ValidationError('client_owner_forbidden')
