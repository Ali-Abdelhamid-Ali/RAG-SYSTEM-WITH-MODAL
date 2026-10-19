"""Full native-session fences. No stored SID, credential inspection or background authority."""
import hmac
import uuid
from datetime import UTC, datetime

import frappe

from . import config, full_control, personal_ownership as ownership, storage
from .v21_models import Owner, SessionAuthority, SessionRevoke
from .v21_rules import wire_digest

SESSION = 'Assistant Full Session'
GRANT = 'Assistant Full Auth Grant'
EVENT = 'Assistant Full Auth Event'
CAP = 100
MAX_ACTIVE_FAMILIES = 16


def deny():
    raise frappe.PermissionError('Full authentication unavailable')


def require_enabled():
    if not config.full_auth_enabled():
        deny()


def rows(doctype, filters, fields, limit=CAP + 1, *, order_by=None):
    if doctype not in (SESSION, GRANT, EVENT) or type(limit) is not int or not 1 <= limit <= CAP + 1:
        deny()
    options = {}
    if order_by is not None:
        if doctype != SESSION or order_by != 'session_epoch desc':
            deny()
        options['order_by'] = order_by
    found = frappe.db.get_values(doctype, filters=filters, fieldname=fields,
        as_dict=True, for_update=True, cache=False, limit=limit, **options)
    if len(found) >= limit and limit == CAP + 1:
        deny()
    return found


def update(doc, **values):
    for key, value in values.items():
        setattr(doc, key, value)
    with storage.trusted():
        doc.save(ignore_permissions=True)
    return doc


def native_context():
    """Called only inside a freshly authenticated POST, never a pump/timer."""
    require_enabled()
    request = getattr(frappe.local, 'request', None)
    if request is None or request.method != 'POST' or getattr(frappe.flags, 'read_only', False):
        deny()
    headers = request.headers
    if headers.get('Authorization') or headers.get('X-Frappe-API-Key') or headers.get('X-Frappe-API-Secret'):
        deny()
    if headers.get('Origin') != 'https://' + config.site():
        deny()
    if headers.get('Sec-Fetch-Site') not in (None, 'same-origin'):
        deny()
    if 'sid' in (getattr(frappe, 'form_dict', {}) or {}):
        deny()
    sid = getattr(frappe.session, 'sid', None)
    context = getattr(frappe.local, 'session_obj', None)
    if (type(sid) is not str or not 20 <= len(sid) <= 256 or not sid.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in sid)
            or request.cookies.get('sid') != sid or context is None
            or getattr(context, 'sid', None) != sid
            or getattr(context, 'user', None) != frappe.session.user):
        deny()
    data = getattr(frappe.session, 'data', None)
    csrf = getattr(data, 'csrf_token', None)
    supplied = headers.get('X-Frappe-CSRF-Token')
    if type(csrf) is not str or not csrf or not csrf.isascii() or type(supplied) is not str or not supplied.isascii() or not hmac.compare_digest(csrf, supplied):
        deny()
    if getattr(data, 'audit_user', None) or getattr(data, 'impersonated_by', None):
        deny()
    user, _ = ownership.session_owner(mutation=True)
    owner = Owner.model_validate(ownership.projection(ownership.current(lock=True, mutation=True)))
    # Domain-separated native pseudonym; no raw SID or reversible copy is persisted.
    sid_digest = storage.identity('full-native-sid', config.site(), user, sid)
    return user, owner, sid_digest


def primary_session(user):
    """Linearize current native SID after User lock; no resume/delete/commit."""
    from frappe.sessions import get_expiry_in_seconds, get_expired_threshold
    sid = frappe.session.sid
    found = frappe.db.get_values('Sessions', filters={'sid':sid, 'user':user,
        'lastupdate':['>', get_expired_threshold()]}, fieldname=['user','status'],
        as_dict=True, for_update=True, cache=False, limit=2, order_by=None)
    if len(found) != 1 or found[0]['user'] != user or found[0]['status'] != 'Active':
        deny()
    data = frappe.session.data
    try:
        expiry = get_expiry_in_seconds(data.session_expiry)
        elapsed = frappe.utils.time_diff_in_seconds(frappe.utils.now(), data.last_updated)
        if type(expiry) is not int or expiry <= 0 or type(elapsed) not in (int,float) or elapsed < 0 or elapsed >= expiry:
            deny()
        remaining = int((expiry - elapsed) * 1000)
        session_end = getattr(data, 'session_end', None)
        if session_end:
            end = datetime.fromisoformat(session_end)
            if end.tzinfo is None:
                deny()
            remaining = min(remaining, int((end - datetime.now(UTC)).total_seconds() * 1000))
        if remaining <= 0:
            deny()
        return remaining
    except (ValueError, TypeError, AttributeError, OverflowError):
        deny()


def current(*, create=False):
    user, owner, sid_digest = native_context()
    frappe.get_doc('User', user, for_update=True)  # serializes absent rows and revoke hooks
    native_remaining_ms = primary_session(user)
    found = rows(SESSION, {'site':owner.site, 'native_owner':user, 'sid_digest':sid_digest,
        'state':'active', 'expires_at_ms':['>', storage.now_ms()]}, ['name'], 2)
    if len(found) > 1:
        deny()
    now = storage.now_ms()
    if found:
        doc = frappe.get_doc(SESSION, found[0]['name'], for_update=True)
        if (doc.site, doc.native_owner, doc.owner_digest, doc.sid_digest, doc.state) != (
            owner.site, user, owner_digest(owner), sid_digest, 'active'
        ) or now >= doc.expires_at_ms:
            deny()
    elif create:
        # User lock serializes the count and insert, including distinct native SIDs.
        active = rows(SESSION, {'site': owner.site, 'native_owner': user, 'state': 'active',
            'expires_at_ms': ['>', now]}, ['name'], MAX_ACTIVE_FAMILIES + 1)
        if len(active) >= MAX_ACTIVE_FAMILIES:
            deny()
        existing = rows(SESSION, {'site': owner.site, 'native_owner': user}, ['session_epoch'], 1, order_by='session_epoch desc')
        epoch = max([now] + [item['session_epoch'] + 1 for item in existing])
        name = str(uuid.uuid4())
        doc = storage.insert(SESSION, name, site=owner.site, native_owner=user,
            owner_digest=owner_digest(owner), owner_json=owner.model_dump_json(), sid_digest=sid_digest,
            family_id=name, session_epoch=epoch, state='active', issued_at_ms=now,
            expires_at_ms=now + min(900_000, native_remaining_ms), revision=1)
    else:
        deny()
    authority = SessionAuthority(owner=owner, family_id=doc.family_id, session_epoch=doc.session_epoch,
        authority_id=str(uuid.uuid4()), issued_at_ms=now, expires_at_ms=min(now + 60_000, now + native_remaining_ms, doc.expires_at_ms))
    if authority.expires_at_ms <= now:
        deny()
    return doc, authority


def owner_digest(owner):
    return wire_digest(owner)


def revoke(doc, *, reason):
    """Idempotent durable local fence and outbound event; caller owns transaction."""
    if reason not in {'logout', 'expired', 'password-reset', 'account-disabled', 'role-loss'}:
        deny()
    if doc.state != 'active':
        return
    owner = Owner.model_validate_json(doc.owner_json)
    payload = SessionRevoke(contract='assistant-v2.1', profile='full-r1', domain='session.revoke',
        owner=owner, session_epoch=doc.session_epoch, family_id=doc.family_id,
        revocation_id=storage.identity('full-revoke', doc.name, doc.revision),
        revoked_at_ms=storage.now_ms(), reason=reason, preserve_durable_data=True)
    update(doc, state='revoked', revision=doc.revision + 1)
    for record in rows(GRANT, {'family_id': doc.family_id, 'state': ['in', ['pending', 'acked']], 'expires_at_ms': ['>', storage.now_ms()]}, ['name']):
        update(frappe.get_doc(GRANT, record['name'], for_update=True), state='revoked')
    full_control.enqueue(payload, owner=owner, expires_at_ms=None)


def revoke_user(doc, method=None):
    """Conservative every-User-save fence; never inspect password/reset fields."""
    if not frappe.db.table_exists(SESSION):
        return
    user = doc.name
    frappe.get_doc('User', user, for_update=True)
    for row in rows(SESSION, {'site': config.site(), 'native_owner': user, 'state': 'active', 'expires_at_ms': ['>', storage.now_ms()]}, ['name']):
        revoke(frappe.get_doc(SESSION, row['name'], for_update=True), reason='account-disabled' if getattr(doc, 'enabled', 1) == 0 else 'password-reset')


def on_logout(login_manager=None):
    """Only the current SID is known here; target-user revocation uses doc.name."""
    if not frappe.db.table_exists(SESSION):
        return
    user = getattr(frappe.session, 'user', None)
    sid = getattr(frappe.session, 'sid', None)
    if not user or user == 'Guest' or not sid or sid == 'Guest':
        return
    frappe.get_doc('User', user, for_update=True)
    digest = storage.identity('full-native-sid', config.site(), user, sid)
    for row in rows(SESSION, {'site': config.site(), 'native_owner': user, 'sid_digest': digest, 'state': 'active', 'expires_at_ms': ['>', storage.now_ms()]}, ['name']):
        revoke(frappe.get_doc(SESSION, row['name'], for_update=True), reason='logout')


def on_session_creation(login_manager=None):
    """Never mint authority at login. Password/reset is fenced by User.on_update.

    New SID creates a separate family only at an authenticated explicit bootstrap.
    Resume/expiry without hooks cannot be inferred by background records.
    """
    return None
