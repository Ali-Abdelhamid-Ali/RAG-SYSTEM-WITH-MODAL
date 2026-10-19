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
    if {'owner', 'owner_user_id', 'owner_pseudonym', 'site', 'source_revision', 'job_id'}.intersection(fields):
        raise frappe.ValidationError('client_owner_forbidden')


# Source implementation inventory only; native order/race/realtime evidence is external.
# Runtime master remains disabled unless explicitly configured.
PERSONAL_NATIVE_COVERAGE_COMPLETE=True


def personal_configured():
    return enabled('assistant_personal_enabled') and enabled('raven_chat_bridge_enabled')


def personal_enabled():
    return personal_configured() and PERSONAL_NATIVE_COVERAGE_COMPLETE is True


def personal_principal(user):
    key='assistant_personal_pilot_principals'
    if key not in frappe.conf:return
    allowed=frappe.conf.get(key)
    if (type(allowed) is not list or len(allowed)>100 or any(type(item) is not str or not item or len(item)>140 for item in allowed)
            or len(set(allowed))!=len(allowed)):
        raise frappe.ValidationError('Personal principal policy invalid')
    if user not in allowed:
        raise frappe.PermissionError('Personal assistant unavailable')


def full_auth_configured():
    return enabled('assistant_full_enabled') and enabled('assistant_full_auth_enabled') and enabled('raven_chat_bridge_enabled')


def full_auth_enabled():
    # Full and personal coverage are separate holds. Neither defaults to enabled.
    return full_auth_configured() and personal_enabled()


def full_sources_enabled():
    # Internal observations only. No Full RPC/compute activation is implied.
    return enabled('assistant_full_enabled') and enabled('assistant_full_sources_enabled') and enabled('raven_chat_bridge_enabled')


def full_academic_transport_enabled():
    return full_sources_enabled() and enabled('assistant_full_academic_transport_enabled')


def full_contract_set_digest():
    value=frappe.conf.get('assistant_full_contract_set_digest')
    if type(value) is not str or len(value)!=64 or any(c not in '0123456789abcdef' for c in value):
        raise frappe.ValidationError('Full contract manifest unavailable')
    return value


def full_native_adapters_enabled():
    return full_auth_enabled() and full_sources_enabled() and enabled('assistant_full_native_adapters_enabled')


def full_academic_sync_enabled():
    return full_academic_transport_enabled() and enabled('assistant_full_academic_sync_enabled')


def full_native_extension_digest():
    """Root-pinned metadata negotiation, not an authority or automatic handshake."""
    expected=full_contract_set_digest()
    negotiated=frappe.conf.get('assistant_full_native_negotiated_contract_set_digest')
    if type(negotiated) is not str or negotiated!=expected:
        raise frappe.ValidationError('Full native extension not negotiated')
    return negotiated
