"""Session-only provisioning: one university service bot, a private DM per student."""

from contextlib import contextmanager
from urllib.parse import quote

import frappe

from . import config, events, lms_compatibility, pilot_scope, policy, storage, personal_generic

STUDENT_USER_FIELD = "student_user"

REQUIRE_STUDENT_RECORD_CONFIG = "raven_chat_bridge_require_student_record"

RAVEN_USER_ROLE = "Raven User"

BRIDGE_GRANT_FLAG = "raven_chat_bridge_grant"

_MISSING = object()

PRIVILEGED_ROLES = frozenset(
    {
        "Administrator",
        "System Manager",
        "Instructor",
        "Moderator",
        "Course Creator",
        "Batch Evaluator",
        "Academics User",
        "Education Manager",
        "Raven Admin",
    }
)

def require_student_eligibility(user: str) -> None:
    """Shared current eligibility; no identity/role grants or session mutation."""
    if not isinstance(user, str) or not user or user in {"Guest", "Administrator"}:
        raise frappe.PermissionError("An authenticated student is required")
    if not has_configured_student_role(user):
        raise frappe.PermissionError("Only students may provision this Raven bot")
    if frappe.db.get_value("User", user, "enabled") != 1:
        raise frappe.PermissionError("The current user is disabled")
    if not has_required_student_record(user):
        raise frappe.PermissionError("An Education Student record is required")
    _require_non_staff_student_account(user)

def student_record_required() -> bool:
    """Only an explicit JSON false disables the production-safe default."""
    return pilot_scope.config_bool(REQUIRE_STUDENT_RECORD_CONFIG, True)

def has_required_student_record(user: str) -> bool:
    """Recheck Education membership even for an already provisioned assistant."""
    if not student_record_required():
        return True
    return bool(frappe.db.exists("Student", {"user": user}))

def configured_student_roles() -> tuple[str, ...]:
    """Return the explicitly configured LMS eligibility roles.

    New installations use raven_chat_bridge_student_roles as a JSON list
    or comma-separated string, for example LMS Student. The original singular
    setting remains a compatibility fallback only. This bridge never grants an
    ERP role to make a session eligible.
    """
    configured = frappe.conf.get("raven_chat_bridge_student_roles")
    if isinstance(configured, str):
        roles = tuple(role.strip() for role in configured.split(",") if role.strip())
    elif isinstance(configured, (list, tuple)):
        roles = tuple(role.strip() for role in configured if isinstance(role, str) and role.strip())
    else:
        legacy = frappe.conf.get("raven_chat_bridge_student_role")
        roles = (legacy.strip(),) if isinstance(legacy, str) and legacy.strip() else ()
    return tuple(dict.fromkeys(roles))

def has_configured_student_role(user: str) -> bool:
    """Return current eligibility from the role rows, never Frappe's role cache.

    Raven UI requests, workers, and relay rechecks can outlive the role cache
    populated for a prior session.  A removed Student role must therefore take
    effect on the next bridge authorization check rather than waiting for a
    cache eviction.  This is a narrow read of the authenticated user's own
    ``Has Role`` rows; it neither grants roles nor accepts a role claim from a
    browser request.
    """
    if not isinstance(user, str) or not user:
        return False
    roles = configured_student_roles()
    if not roles:
        return False
    current = frappe.db.get_all(
        "Has Role",
        filters={"parent": user, "parenttype": "User", "role": ["in", list(roles)]},
        pluck="role",
        limit_page_length=len(roles),
    )
    return any(isinstance(role, str) and role in roles for role in current)

def _require_non_staff_student_account(user: str) -> None:
    """Refuse staff, whether or not they already hold a Raven identity.

    A student is a Website User holding a configured student role and none of
    :data:`PRIVILEGED_ROLES`.  The grant path checks the same thing on the
    loaded User document; this check runs first and also covers the account
    that already has a ``Raven User`` record -- every System User on a site
    with Raven's ``auto_add_system_users``, e.g. an Instructor who is also
    enrolled with ``LMS Student`` -- which would otherwise get a student bot.
    """

    if frappe.db.get_value("User", user, "user_type") != "Website User":
        raise frappe.PermissionError("Only a student website account may be given a Raven assistant")
    privileged = frappe.get_all(
        "Has Role",
        filters={"parent": user, "parenttype": "User", "role": ["in", sorted(PRIVILEGED_ROLES)]},
        pluck="role",
        limit_page_length=1,
    )
    if privileged:
        raise frappe.PermissionError("Staff accounts are provisioned for Raven by the university")

def _current_student_raven_user(user: str) -> str:
    _require_non_staff_student_account(user)
    existing = frappe.db.get_value("Raven User", {"user": user}, ["name", "type", "enabled"], as_dict=True)
    if existing and (existing.get("type") != "User" or not existing.get("enabled")):
        raise frappe.PermissionError("The current user's Raven identity is disabled or invalid")
    if existing:
        raven_user = existing.get("name")
    else:
        raven_user = _provision_current_student_raven_user(user)
    if not isinstance(raven_user, str) or not raven_user:
        raise frappe.PermissionError("The current user is not an enabled Raven user")
    return raven_user

def _provision_current_student_raven_user(user: str) -> str:
    """Grant Raven's access role to a plain student without granting Desk.

    Why this is guarded: Frappe's ``User.set_system_user`` (run in
    ``User.validate`` on every save) makes a user a *System User*, i.e. gives
    them Desk at ``/app``, as soon as any of their roles has
    ``desk_access=1``.  On Raven 3.0.0 the ``Raven User`` role exists with
    Frappe's default ``desk_access=1`` (measured on a fresh site, T3 §4.3), so
    a bare ``add_roles("Raven User")`` would silently promote a student to
    staff.  The earlier guard refused whenever that role granted Desk, which
    refused every student on a stock Raven 3 site.

    Decision ق-T: the bridge does not change Raven's or the university's role
    settings.  It grants the role only to an account that is a student and
    not staff -- a Website User holding a configured student role
    (``raven_chat_bridge_student_roles``, e.g. LMS Student / Student, as in
    ``scr/integrations/library_access.py``) and none of
    :data:`PRIVILEGED_ROLES` -- and keeps that account a Website User: the
    ``User.validate`` hook :func:`keep_bridge_student_website_user` undoes
    the promotion Raven's role alone would cause, now and on every later save
    of the User.  The stored type is re-read afterwards and the request fails
    (its transaction, and so the grant, rolls back) unless the account is
    still a Website User, so a missing or bypassed hook can never leave a
    student on Desk, whatever ``desk_access`` the Raven User role has.
    """

    student = frappe.get_doc("User", user)
    roles = {getattr(row, "role", None) for row in (student.get("roles") or ())}
    if getattr(student, "user_type", None) != "Website User":
        raise frappe.PermissionError("Only a student website account may be given a Raven assistant")
    if roles & PRIVILEGED_ROLES:
        raise frappe.PermissionError("Staff accounts are provisioned for Raven by the university")
    if not roles & set(configured_student_roles()):
        raise frappe.PermissionError("Only students may provision this Raven bot")
    # This changes neither User.user_type nor any ERP role beyond Raven's
    # documented access role. The installed Raven hook creates type=User.
    student.flags.ignore_permissions = True
    # Marks this save as the bridge's grant for keep_bridge_student_website_user;
    # the Raven Bot that records ownership does not exist yet.
    setattr(student.flags, BRIDGE_GRANT_FLAG, True)
    student.add_roles(RAVEN_USER_ROLE)
    if frappe.db.get_value("User", user, "user_type") != "Website User":
        raise frappe.ValidationError("Granting the Raven User role would give this student Desk access")
    from raven.raven.doctype.raven_user.raven_user import add_user_to_raven  # noqa: PLC0415 - native provisioning only

    add_user_to_raven(student, None)
    raven_user = frappe.db.get_value("Raven User", {"user": user, "type": "User", "enabled": 1}, "name")
    if not isinstance(raven_user, str) or not raven_user:
        raise frappe.ValidationError("Could not provision the current student's Raven identity")
    return raven_user

def keep_bridge_student_website_user(doc, method=None) -> None:  # noqa: ARG001 - native hook signature
    """``User.validate`` hook: the bridge's Raven grant never promotes a student to Desk.

    Frappe runs the controller's ``validate`` first and the ``doc_events``
    hooks after it, so this sees the type ``set_system_user`` just chose.  It
    acts only when all of these hold:

    * an existing Website User just turned into a System User, holds
      ``Raven User`` and none of :data:`PRIVILEGED_ROLES`;
    * the Raven access is the bridge's: this save is the bridge's own grant
      (:data:`BRIDGE_GRANT_FLAG`), or a ``Raven Bot`` is owned by the account
      (``student_user``).  Ownership, not the current student role, decides,
      so a bridge student whose LMS/Student role the university later removes
      is still not promoted by Raven's role, and a Website User the
      university itself gave ``Raven User`` is left exactly as Frappe
      decides;
    * ``Raven User`` is the account's only Desk-granting role.

    Then it restores ``Website User``.  Any other promotion -- a university
    admin adding Instructor, System Manager or any other Desk role -- is left
    as Frappe decided.  It does not consult ``raven_chat_bridge_enabled``: a
    disabled bridge must not let the next save of its students open Desk.

    It never raises: it runs inside the university's own User saves, which it
    must not be able to fail.  If the ownership or Desk lookup fails for an
    account of the shape above, it fails closed for Desk -- it keeps the
    account a Website User and logs "Desk check failed" for an operator to
    review -- rather than letting Raven's role alone promote it.
    """

    try:
        if getattr(doc, "user_type", None) != "System User" or doc.is_new():
            return
        before = doc.get_doc_before_save()
        if before is None or getattr(before, "user_type", None) != "Website User":
            return
        roles = {getattr(row, "role", None) for row in (doc.get("roles") or ())}
        roles.discard(None)
        if RAVEN_USER_ROLE not in roles or roles & PRIVILEGED_ROLES:
            return
    except Exception:  # noqa: BLE001 - must never fail the university's save
        _log_bridge_error("raven_chat_bridge: reading a User save for the Desk check failed")
        return
    try:
        if not _bridge_granted_raven_access(doc):
            return
        desk_roles = set(
            frappe.get_all(
                "Role",
                filters={"name": ["in", sorted(roles)], "desk_access": 1},
                pluck="name",
                limit_page_length=len(roles),
            )
        )
        if desk_roles == {RAVEN_USER_ROLE}:
            doc.user_type = "Website User"
    except Exception:  # noqa: BLE001 - must never fail the university's save
        _log_bridge_error(
            "raven_chat_bridge: Desk check failed during a User save; kept the account a Website User"
        )
        doc.user_type = "Website User"

@contextmanager
def _system_bot_write_context():
    """Temporarily allow Raven's nested Bot → Raven User lifecycle write.

    RavenBot.on_update saves a newly loaded Raven User without forwarding the
    Bot document's ``ignore_permissions`` flag.  This is the smallest Frappe
    context required for that internal hook: caller authentication, student
    eligibility, and the constrained Bot payload are all checked before this
    context is entered. Restore the complete request-local state even when
    Raven's hook raises so the student request never retains system context.
    """

    session = frappe.session
    session_state = {
        name: getattr(session, name, _MISSING)
        for name in ("user", "sid", "data")
    }
    local_state = {
        name: getattr(frappe.local, name, _MISSING)
        for name in (
            "cache",
            "form_dict",
            "jenv_restricted",
            "jenv_unrestricted",
            "role_permissions",
            "new_doc_templates",
            "user_perms",
        )
    }
    original_user = session_state["user"]
    if not isinstance(original_user, str) or not original_user:
        raise frappe.PermissionError("An authenticated student session is required")

    try:
        frappe.set_user("Administrator")
        yield
    finally:
        # `set_user` resets several thread-local request attributes. Its own
        # restoration is useful for normal Frappe bookkeeping, but the saved
        # snapshot is authoritative and must still run if that call fails.
        try:
            frappe.set_user(original_user)
        finally:
            for name, value in session_state.items():
                _restore_local_attribute(session, name, value)
            for name, value in local_state.items():
                _restore_local_attribute(frappe.local, name, value)

def _restore_local_attribute(target, name: str, value: object) -> None:
    if value is _MISSING:
        try:
            delattr(target, name)
        except AttributeError:
            pass
    else:
        setattr(target, name, value)


def _log_bridge_error(_title):
    # No exception, stack, document or user text reaches logs.
    frappe.logger('assistant').error('assistant_configuration_unavailable')


def _bridge_granted_raven_access(doc):
    if getattr(getattr(doc, 'flags', None), BRIDGE_GRANT_FLAG, False) is True:
        return True
    user = getattr(doc, 'name', None)
    if not user:
        return False
    # Every provisioned student has a native DM with the one service bot.
    identity = frappe.db.get_value('Raven User', {'user': user, 'type': 'User'}, 'name')
    bot_name = frappe.conf.get('assistant_service_bot')
    bot_user = frappe.db.get_value('Raven Bot', bot_name, 'raven_user') if bot_name else None
    if not identity or not bot_user:
        return False
    return bool(frappe.db.exists('Raven Channel', {'is_direct_message': 1, 'dm_user_1': identity, 'dm_user_2': bot_user}) or
                frappe.db.exists('Raven Channel', {'is_direct_message': 1, 'dm_user_2': identity, 'dm_user_1': bot_user}))


def service_bot():
    name = frappe.conf.get('assistant_service_bot')
    if not isinstance(name, str) or not name:
        raise frappe.PermissionError('Assistant service bot unavailable')
    bot = frappe.get_doc('Raven Bot', name)
    # A0 uses Raven's UI only. A native AI bot must never dispatch alongside us.
    if bot.name != name or getattr(bot, 'is_ai_bot', True) or not getattr(bot, 'raven_user', None) or getattr(bot, 'student_user', None):
        raise frappe.PermissionError('Assistant service bot unavailable')
    return bot


def ensure_assistant():
    """Only open_assistant calls this mutating helper; never document hooks."""
    user = getattr(frappe.session, 'user', None)
    config.allowed_principal(user)
    require_student_eligibility(user)
    if not config.profile() or not config.enabled('raven_chat_bridge_enabled'):
        raise frappe.PermissionError('Assistant disabled')
    bot = service_bot()
    _current_student_raven_user(user)
    channel = bot.create_direct_message_channel(user)
    if not isinstance(channel, str) or not channel:
        raise frappe.PermissionError('Assistant is not authorized')
    events.require_channel(user, channel)
    return {'bot_name': bot.name, 'raven_user': bot.raven_user, 'parent_channel_id': channel,
            'raven_path': '/raven/dm-channel/' + quote(channel, safe='')}


def provision_lifecycle_schema():
    personal_generic.activation_preflight()
    if config.enabled('assistant_personal_enabled') or config.full_auth_configured() or config.full_sources_enabled() or config.full_academic_transport_enabled() or config.full_native_adapters_enabled() or config.full_academic_sync_enabled():
        raise frappe.ValidationError('Disable personal assistant before schema lifecycle')
    """Schema/index changes run only on install/migrate with runtime switches off."""
    lms_compatibility.assert_native_compatibility()
    specs = {
        storage.OUTBOX: [('site', 'event_id'), ('site', 'purpose', 'idempotency_key')],
        storage.INBOX: [('site', 'record_kind', 'event_id'), ('site', 'result_id'), ('site', 'permit_id')],
        storage.POLICY: [('site', 'scope_kind', 'scope_id')],
        storage.VAULT: [('site', 'result_id'), ('site', 'job_id', 'source_revision'), ('site', 'key_id', 'nonce_b64')],
        storage.TOMBSTONE: [('site', 'scope_kind', 'scope_id', 'generation')],
    }
    for doctype, keys in specs.items():
        for fields in keys:
            frappe.db.add_unique(doctype, list(fields), 'u_' + storage.identity(doctype, *fields)[:20])
    frappe.db.add_index(storage.OUTBOX, ['state', 'next_attempt_at'], 'assistant_due')
    frappe.db.add_index(storage.TOMBSTONE, ['state', 'occurred_at'], 'assistant_deletions')
    # Context needed to bind a question to one native course; never client owner.
    spec = {'dt': 'Raven Channel', 'fieldname': 'assistant_course', 'label': 'Assistant Course',
            'fieldtype': 'Link', 'options': 'LMS Course', 'read_only': 1, 'hidden': 1, 'no_copy': 1}
    existing = frappe.db.get_value('Custom Field', {'dt': spec['dt'], 'fieldname': spec['fieldname']}, ['fieldtype', 'options', 'read_only'], as_dict=True)
    if existing and any(existing.get(k) != spec[k] for k in ('fieldtype', 'options', 'read_only')):
        raise frappe.ValidationError('Assistant field conflicts')
    if not existing:
        frappe.get_doc({'doctype': 'Custom Field', **spec}).insert(ignore_permissions=True)
    for doctype,columns in {
        'Assistant Personal Ownership':['native_owner','student_raven_user','bot_id','bot_raven_user','assistant_id','owner_pseudonym','parent_channel_id'],
        'Assistant Personal Conversation':['conversation_id','root_message_id','channel_id','creation_key'],
    }.items():
        for column in columns:
            frappe.db.add_unique(doctype,[column],'u_'+storage.identity(doctype,column)[:20])
    for doctype, fields in {
        'Assistant Full Session': [('site', 'family_id')],
        'Assistant Full Auth Grant': [('site', 'transaction_id'), ('site', 'code_digest')],
        'Assistant Full Auth Event': [('site', 'event_id')],
    }.items():
        for columns in fields:
            frappe.db.add_unique(doctype, list(columns), 'u_' + storage.identity(doctype, *columns)[:20])
    frappe.db.add_index('Assistant Full Session', ['site', 'native_owner', 'sid_digest', 'state'], 'assistant_full_sid')
    frappe.db.add_index('Assistant Full Session', ['site', 'native_owner', 'session_epoch'], 'assistant_full_owner_epoch')
    frappe.db.add_index('Assistant Full Auth Grant', ['family_id', 'issued_at_ms'], 'assistant_full_grant_rate')
    frappe.db.add_index('Assistant Full Auth Event', ['state', 'lease_until_ms'], 'assistant_full_auth_due')
    frappe.db.add_unique('Assistant Full Source', ['site','alias'], 'assistant_full_source_alias')
    frappe.db.add_index('Assistant Full Source', ['site','kind','native_name','parent_alias'], 'assistant_full_source_reverse')
    frappe.db.add_index('Assistant Full Source', ['site','state','catalog_generation'], 'assistant_full_source_state')
    frappe.db.add_unique('Assistant Full Academic Event',['site','event_id'],'assistant_full_academic_event_id')
    frappe.db.add_index('Assistant Full Academic Event',['site','plan_id'],'assistant_full_academic_plan')
    frappe.db.add_index('Assistant Full Academic Event',['site','state','next_eligible_ms','lease_until_ms'],'assistant_full_academic_due')
    frappe.db.add_index('Assistant Full Academic Transfer',['site','state','next_eligible_ms','lease_until_ms'],'assistant_full_transfer_due')
    frappe.db.add_index('Assistant Full Academic Transfer',['event_name'],'assistant_full_transfer_event')
    for doctype, columns in {
        'Assistant Full Turn': [('site','request_id','owner_digest'),('site','job_id')],
        'Assistant Full Decision': [('site','record_kind','event_id')],
        'Assistant Full Private Resource': [('site','request_key'),('site','upload_id')],
        'Assistant Full Academic Dirty': [('site','record_kind','native_doctype','native_name')],
    }.items():
        for fields in columns:
            frappe.db.add_unique(doctype,list(fields),'u_'+storage.identity(doctype,*fields)[:20])
    frappe.db.add_index('Assistant Full Turn',['site','owner_digest','conversation_id','job_id'],'assistant_full_turn_owner')
    frappe.db.add_index('Assistant Full Decision',['site','parent_kind','parent_id','state'],'assistant_full_decision_due')
    frappe.db.add_index('Assistant Full Private Resource',['site','owner_digest','state'],'assistant_full_private_owner')
    frappe.db.add_index('Assistant Full Academic Dirty',['site','record_kind','state','lease_until_ms'],'assistant_full_dirty_due')
    policy.provision_site_lock()


def before_install():
    if config.enabled('assistant_personal_enabled') or config.full_auth_configured() or config.full_sources_enabled() or config.full_academic_transport_enabled() or config.full_native_adapters_enabled() or config.full_academic_sync_enabled():
        raise frappe.ValidationError('Disable personal assistant before install')
    lms_compatibility.assert_native_compatibility(installing=True)


def after_install():
    provision_lifecycle_schema()


def after_migrate():
    provision_lifecycle_schema()


def before_uninstall():
    if any(config.enabled(k) for k in ('assistant_generation_enabled', 'assistant_view_enabled', 'assistant_library_push_enabled')):
        raise frappe.ValidationError('Disable assistant before uninstall')
    # Vault/tombstones are retained; teardown is an explicit retention operation.
