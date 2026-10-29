"""Authenticated, idempotent provisioning of one Raven bot per student."""

from __future__ import annotations

from . import pilot_scope, lms_compatibility
from .browser_handoff import browser_dispatch_enabled

from contextlib import contextmanager
from hashlib import sha256
from urllib.parse import quote

import click
import frappe


STUDENT_USER_FIELD = "student_user"
HANDOFF_STATE_FIELD = "rag_chat_handoff_state"
HANDOFF_CHANNEL_FIELD = "rag_chat_handoff_channel_id"
HANDOFF_JOB_ID_FIELD = "rag_chat_job_id"
HANDOFF_QUESTION_DIGEST_FIELD = "rag_chat_question_digest"
HANDOFF_SOURCE_REVISION_FIELD = "rag_chat_source_revision"
HANDOFF_ATTEMPTS_FIELD = "rag_chat_handoff_attempts"
HANDOFF_NEXT_ATTEMPT_FIELD = "rag_chat_next_attempt_at"
LIBRARY_SELECTION_MESSAGE_FIELD = "rag_library_selection_json"
LIBRARY_SELECTION_TOKEN_FIELD = "rag_library_selection_token"
LIBRARY_SELECTION_TOKENS_FIELD = "rag_library_selection_tokens_json"
LIBRARY_CHAT_SELECTION_FIELD = "rag_library_chat_selection_json"
LIBRARY_BOUND_COURSE_FIELD = "rag_library_bound_course_ref"
_HANDOFF_INDEX = "raven_chat_handoff_reconcile"
_handoff_schema_verified = False
_MISSING = object()

# Site-config switches.  ``raven_chat_bridge_patch_features`` must be the JSON
# boolean ``true`` (``bench set-config --parse ... True``); any other value,
# including the string "true" or "1", leaves the patch-only features off.
PATCH_FEATURES_CONFIG = "raven_chat_bridge_patch_features"
ENABLED_CONFIG = "raven_chat_bridge_enabled"
REQUIRE_STUDENT_RECORD_CONFIG = "raven_chat_bridge_require_student_record"
UNINSTALL_REVOKE_ACCESS_CONFIG = "raven_chat_bridge_revoke_student_access_on_uninstall"
DISABLED_REASON_CONFIG = "raven_chat_bridge_disabled_reason"
RECONCILE_JOB_METHOD = "raven_chat_bridge.events.reconcile_pending_handoffs"
RAVEN_USER_ROLE = "Raven User"
# Set on the User document by the bridge's own grant, before ``add_roles``
# saves it, so the ``User.validate`` keeper can tell the bridge's grant from a
# role the university gave (review fix, M13 B3).
BRIDGE_GRANT_FLAG = "raven_chat_bridge_grant"

# Roles that make an account staff rather than a plain student.  The bridge
# grants Raven's access role only to a Website User holding a configured
# student role and none of these; staff reach Raven through the university's
# own provisioning.  The names are the roles the real LMS 2.63, Education 16
# and Raven 3.0.0 DocTypes grant permissions to (``.cache/m13/doctypes``).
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

_BRIDGE_MESSAGE_ACTIONS = (
    {
        "action_name": "RAG Chat: Remember selected message",
        "title": "Remember selected message",
        "description": "Save this selected message only after your explicit approval.",
        "custom_function_path": "raven_chat_bridge.ui_actions.approve_memory_fact_from_action",
        "fields": [
            {
                "fieldname": "source_message_id",
                "label": "Selected message",
                "type": "Data",
                "hidden": 1,
                "default_value_type": "Message Field",
                "default_value": "name",
            },
            {
                "fieldname": "kind",
                "label": "Memory type",
                "type": "Select",
                "options": "preference\nprofile",
                "default_value_type": "Static",
                "default_value": "preference",
            },
        ],
    },
    {
        "action_name": "RAG Chat: Rate assistant reply",
        "title": "Rate assistant reply",
        "description": "Rate this assistant reply.",
        "custom_function_path": "raven_chat_bridge.ui_actions.set_message_feedback_from_action",
        "fields": [
            {
                "fieldname": "source_message_id",
                "label": "Selected message",
                "type": "Data",
                "hidden": 1,
                "default_value_type": "Message Field",
                "default_value": "name",
            },
            {
                "fieldname": "feedback",
                "label": "Rating",
                "type": "Select",
                "options": "like\ndislike",
                "is_required": 1,
            },
        ],
    },
    {
        "action_name": "RAG Chat: Check response status",
        "title": "Check response status",
        "description": "Show the safe delivery status for this question.",
        "custom_function_path": "raven_chat_bridge.ui_actions.handoff_status_from_action",
        "fields": [
            {
                "fieldname": "source_message_id",
                "label": "Selected message",
                "type": "Data",
                "hidden": 1,
                "default_value_type": "Message Field",
                "default_value": "name",
            },
        ],
    },
)

_LIBRARY_SELECTION_FIELDS = (
    {"dt": "Raven Channel", "fieldname": LIBRARY_CHAT_SELECTION_FIELD,
     "label": "RAG Library Chat Selection", "fieldtype": "Long Text",
     "insert_after": "channel_name", "read_only": 1, "hidden": 1, "no_copy": 1},
    {
        "dt": "Raven Message",
        "fieldname": LIBRARY_SELECTION_MESSAGE_FIELD,
        "label": "RAG Library Selection Snapshot",
        "fieldtype": "Long Text",
        "insert_after": HANDOFF_NEXT_ATTEMPT_FIELD,
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
    {
        "dt": "Raven Message",
        "fieldname": LIBRARY_SELECTION_TOKEN_FIELD,
        "label": "RAG Library Selection Token",
        "fieldtype": "Data",
        "insert_after": LIBRARY_SELECTION_MESSAGE_FIELD,
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
    {
        "dt": "Raven Channel",
        "fieldname": LIBRARY_BOUND_COURSE_FIELD,
        "label": "RAG Library Bound Course",
        "fieldtype": "Data",
        "insert_after": "channel_name",
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
    {
        "dt": "Raven Channel",
        "fieldname": LIBRARY_SELECTION_TOKENS_FIELD,
        "label": "RAG Library Pending Selection Tokens",
        "fieldtype": "Long Text",
        "insert_after": "channel_name",
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
)

_HANDOFF_FIELDS = (
    {
        "fieldname": HANDOFF_STATE_FIELD,
        "label": "RAG Chat Handoff State",
        "fieldtype": "Select",
        "options": "pending\nretryable\naccepted\ndelivered\nstale_source\nfailed",
        "insert_after": "message_batch_id",
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
    {
        "fieldname": HANDOFF_CHANNEL_FIELD,
        "label": "RAG Chat Handoff Channel",
        "fieldtype": "Data",
        "insert_after": HANDOFF_STATE_FIELD,
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
    {
        "fieldname": HANDOFF_JOB_ID_FIELD,
        "label": "RAG Chat Job ID",
        "fieldtype": "Data",
        "insert_after": HANDOFF_CHANNEL_FIELD,
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
    {
        "fieldname": HANDOFF_QUESTION_DIGEST_FIELD,
        "label": "RAG Chat Question Digest",
        "fieldtype": "Data",
        "insert_after": HANDOFF_JOB_ID_FIELD,
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
    {
        "fieldname": HANDOFF_SOURCE_REVISION_FIELD,
        "label": "RAG Chat Source Revision",
        "fieldtype": "Int",
        "insert_after": HANDOFF_QUESTION_DIGEST_FIELD,
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
    {
        "fieldname": HANDOFF_ATTEMPTS_FIELD,
        "label": "RAG Chat Handoff Attempts",
        "fieldtype": "Int",
        "insert_after": HANDOFF_SOURCE_REVISION_FIELD,
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
    {
        "fieldname": HANDOFF_NEXT_ATTEMPT_FIELD,
        "label": "RAG Chat Next Attempt",
        "fieldtype": "Datetime",
        "insert_after": HANDOFF_ATTEMPTS_FIELD,
        "read_only": 1,
        "hidden": 1,
        "no_copy": 1,
    },
)


def ensure_student_bot_custom_field() -> None:
    """Install the canonical unique Raven Bot → ERP User mapping."""

    if frappe.db.exists("Custom Field", {"dt": "Raven Bot", "fieldname": STUDENT_USER_FIELD}):
        _require_student_bot_custom_field()
        return
    field = frappe.get_doc(
        {
            "doctype": "Custom Field",
            "dt": "Raven Bot",
            "fieldname": STUDENT_USER_FIELD,
            "label": "Student User",
            "fieldtype": "Link",
            "options": "User",
            "insert_after": "raven_user",
            "read_only": 1,
            "unique": 1,
            "in_standard_filter": 1,
        }
    )
    try:
        field.insert(ignore_permissions=True)
    except frappe.DuplicateEntryError:
        if not frappe.db.exists("Custom Field", {"dt": "Raven Bot", "fieldname": STUDENT_USER_FIELD}):
            raise
        ensure_student_bot_custom_field()


def _require_student_bot_custom_field() -> None:
    """Verify migration-created schema without allowing request-time DDL."""

    existing = frappe.db.get_value(
        "Custom Field",
        {"dt": "Raven Bot", "fieldname": STUDENT_USER_FIELD},
        ["fieldtype", "options", "unique", "read_only"],
        as_dict=True,
    )
    if (
        not existing
        or existing.get("fieldtype") != "Link"
        or existing.get("options") != "User"
        or not existing.get("unique")
        or not existing.get("read_only")
    ):
        raise frappe.ValidationError("Raven Bot student_user field must be a read-only unique User link")


def _handoff_field_specs():
    return tuple(dict(spec, options=spec.get('options', '')) for spec in _HANDOFF_FIELDS)


def ensure_message_handoff_custom_fields() -> None:
    """Install bridge-owned durable state on native Raven messages once.

    These fields are a reconciliation marker, not a second transcript or an
    application queue.  They are installed only by lifecycle hooks, never by
    an interactive request.
    """
    global _handoff_schema_verified
    for field_spec in _handoff_field_specs():
        filters = {"dt": "Raven Message", "fieldname": field_spec["fieldname"]}
        existing = frappe.db.get_value(
            "Custom Field", filters, ["fieldtype", "options", "read_only", "hidden"], as_dict=True
        )
        if existing:
            if (
                existing.get("fieldtype") != field_spec["fieldtype"]
                or (existing.get("options") or "") != field_spec.get("options", "")
                or not existing.get("read_only")
                or not existing.get("hidden")
            ):
                raise frappe.ValidationError(f"Raven Message {field_spec['fieldname']} field is invalid")
            continue
        field = frappe.get_doc({"doctype": "Custom Field", "dt": "Raven Message", **field_spec})
        try:
            field.insert(ignore_permissions=True)
        except frappe.DuplicateEntryError:
            ensure_message_handoff_custom_fields()
            return
    _ensure_message_handoff_index()
    _handoff_schema_verified = True


def require_message_handoff_custom_fields() -> None:
    """Fail closed if a lifecycle migration has not installed bridge state."""
    global _handoff_schema_verified
    if _handoff_schema_verified:
        return
    for field_spec in _handoff_field_specs():
        existing = frappe.db.get_value(
            "Custom Field",
            {"dt": "Raven Message", "fieldname": field_spec["fieldname"]},
            ["fieldtype", "options", "read_only", "hidden"],
            as_dict=True,
        )
        if (
            not existing
            or existing.get("fieldtype") != field_spec["fieldtype"]
            or (existing.get("options") or "") != field_spec.get("options", "")
            or not existing.get("read_only")
            or not existing.get("hidden")
        ):
            raise frappe.ValidationError(f"Raven Message {field_spec['fieldname']} field is missing or invalid")
    _handoff_schema_verified = True


def _ensure_message_handoff_index() -> None:
    """Lifecycle-only index for bounded pending/retry reconciliation."""
    frappe.db.add_index(
        "Raven Message",
        [HANDOFF_STATE_FIELD, HANDOFF_NEXT_ATTEMPT_FIELD, "creation"],
        _HANDOFF_INDEX,
    )


def ensure_library_selection_custom_fields() -> None:
    """Install additive bridge-owned selection state; never alter Raven fields."""
    for spec in _LIBRARY_SELECTION_FIELDS:
        filters = {"dt": spec["dt"], "fieldname": spec["fieldname"]}
        existing = frappe.db.get_value("Custom Field", filters, ["fieldtype", "read_only", "hidden"], as_dict=True)
        if existing:
            if existing.get("fieldtype") != spec["fieldtype"] or not existing.get("read_only") or not existing.get("hidden"):
                raise frappe.ValidationError(f"{spec['dt']} {spec['fieldname']} field is invalid")
            continue
        try:
            frappe.get_doc({"doctype": "Custom Field", **spec}).insert(ignore_permissions=True)
        except frappe.DuplicateEntryError:
            ensure_library_selection_custom_fields()
            return


def require_library_selection_custom_fields() -> None:
    """Fail closed when lifecycle provisioning did not install selection fields."""
    for spec in _LIBRARY_SELECTION_FIELDS:
        existing = frappe.db.get_value("Custom Field", {"dt": spec["dt"], "fieldname": spec["fieldname"]}, ["fieldtype", "read_only", "hidden"], as_dict=True)
        if not existing or existing.get("fieldtype") != spec["fieldtype"] or not existing.get("read_only") or not existing.get("hidden"):
            raise frappe.ValidationError(f"{spec['dt']} {spec['fieldname']} field is missing or invalid")


def ensure_bridge_message_actions() -> None:
    """Install only bridge-owned native action definitions during lifecycle work."""
    for spec in _BRIDGE_MESSAGE_ACTIONS:
        existing = frappe.db.get_value(
            "Raven Message Action", {"action_name": spec["action_name"]}, ["action", "custom_function_path", "enabled"], as_dict=True
        )
        if existing:
            if (
                existing.get("action") != "Custom Function"
                or existing.get("custom_function_path") != spec["custom_function_path"]
                or not existing.get("enabled")
            ):
                raise frappe.ValidationError(f"Raven message action {spec['action_name']} is invalid")
            continue
        frappe.get_doc(
            {
                "doctype": "Raven Message Action",
                "action": "Custom Function",
                "enabled": 1,
                "success_message": "Action completed",
                **spec,
            }
        ).insert(ignore_permissions=True)


@frappe.whitelist(methods=["POST"])
def ensure_assistant() -> dict[str, str]:
    """Create/retrieve this session's bot and a native Raven direct-message path."""

    user = _authenticated_student_user()
    if not pilot_scope.config_bool(ENABLED_CONFIG):
        raise frappe.ValidationError("Raven student assistant is disabled")
    _require_student_bot_custom_field()
    _current_student_raven_user(user)
    bot = _get_student_bot(user)
    if bot is None:
        bot = _create_student_bot(user)
    _assert_student_bot(bot, user)
    parent_channel_id = bot.create_direct_message_channel(user)
    if not isinstance(parent_channel_id, str) or not parent_channel_id:
        raise frappe.ValidationError("Could not create the student Raven direct message")
    if pilot_scope.enabled() and pilot_scope.scope()["phase"] == "bound":
        pilot_scope.require_channel(user, parent_channel_id)
    _sync_student_bot_display(bot, user)
    result = {
        "bot_name": bot.name,
        "raven_user": bot.raven_user,
        "parent_channel_id": parent_channel_id,
        "raven_path": f"/raven/dm-channel/{quote(parent_channel_id, safe='')}",
    }
    if pilot_scope.enabled():
        current = pilot_scope.scope()
        result["pilot_bootstrap_receipt"] = {"site": current["site"], "user": user, "parent_channel_id": parent_channel_id, "phase": current["phase"]}
    return result


def _authenticated_student_user() -> str:
    user = getattr(frappe.session, "user", None)
    if not isinstance(user, str) or not user or user in {"Guest", "Administrator"}:
        raise frappe.PermissionError("An authenticated student session is required")
    pilot_scope.require_identity(user, bootstrap=True)
    require_student_eligibility(user)
    return user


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
    from raven.raven.doctype.raven_user.raven_user import add_user_to_raven

    add_user_to_raven(student, None)
    raven_user = frappe.db.get_value("Raven User", {"user": user, "type": "User", "enabled": 1}, "name")
    if not isinstance(raven_user, str) or not raven_user:
        raise frappe.ValidationError("Could not provision the current student's Raven identity")
    return raven_user


def keep_bridge_student_website_user(doc, method=None) -> None:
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


def _bridge_granted_raven_access(doc) -> bool:
    if getattr(getattr(doc, "flags", None), BRIDGE_GRANT_FLAG, False) is True:
        return True
    name = getattr(doc, "name", None)
    if not isinstance(name, str) or not name:
        return False
    return bool(frappe.db.exists("Raven Bot", {STUDENT_USER_FIELD: name}))


def _get_student_bot(user: str):
    name = frappe.db.get_value("Raven Bot", {STUDENT_USER_FIELD: user}, "name")
    return frappe.get_doc("Raven Bot", name) if isinstance(name, str) and name else None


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


def _create_student_bot(user: str):
    model = frappe.conf.get("raven_chat_bridge_local_model", "medmo-8b-fp8")
    if not isinstance(model, str) or not model.strip():
        raise frappe.ValidationError("raven_chat_bridge_local_model must be configured")
    bot = frappe.get_doc(
        {
            "doctype": "Raven Bot",
            "bot_name": _student_bot_name(user),
            STUDENT_USER_FIELD: user,
            "is_ai_bot": 1,
            "model_provider": "Local LLM",
            "model": model.strip(),
            "instruction": "You are this student's university assistant. Keep the conversation private to this student.",
            "allow_bot_to_write_documents": 0,
            "enable_file_search": 0,
            "enable_code_interpreter": 0,
            "use_google_document_parser": 0,
            "openai_assistant_id": None,
            "openai_vector_store_id": None,
        }
    )
    try:
        with _system_bot_write_context():
            bot.insert(ignore_permissions=True)
    except frappe.DuplicateEntryError:
        bot = _get_student_bot(user)
        if bot is None:
            raise
    return bot

def _sync_student_bot_display(bot, user):
    """Display-only migration during explicit ensure; stable identifiers never change."""
    if getattr(frappe.session, "user", None) != user:
        raise frappe.PermissionError("Raven bot display is not this student's")
    pilot_scope.require_identity(user, bootstrap=True)
    _assert_student_bot(bot, user)
    full_name = frappe.db.get_value("User", user, "full_name")
    if not isinstance(full_name, str) or not full_name.strip():
        full_name = user
    readable = " ".join("".join(char for char in full_name if ord(char) >= 32 and ord(char) != 127).split())
    display = readable[:130].rstrip() + " Assistant"
    if frappe.db.get_value("Raven User", bot.raven_user, "full_name") != display:
        frappe.db.set_value("Raven User", bot.raven_user, {"full_name": display, "first_name": display}, update_modified=False)
    # Match RavenUser.on_update cache semantics after the display write commits.
    # Also repair a stale cache when the stored display already matches.
    frappe.db.after_commit.add(lambda target=bot.raven_user: _invalidate_student_bot_display_cache(target))


def _invalidate_student_bot_display_cache(raven_user):
    from raven.api.raven_users import get_users
    frappe.clear_document_cache("Raven User", raven_user)
    get_users.clear_cache()


def _student_bot_name(user: str) -> str:
    """Keep normal student-id names readable and long ERP IDs collision-safe."""

    suffix = " assistant"
    max_length = 140
    if len(user) + len(suffix) <= max_length:
        return f"{user}{suffix}"
    digest = sha256(user.encode("utf-8")).hexdigest()[:12]
    prefix_length = max_length - len(suffix) - len(digest) - 1
    return f"{user[:prefix_length]}-{digest}{suffix}"


def _assert_student_bot(bot, user: str) -> None:
    if getattr(bot, STUDENT_USER_FIELD, None) != user:
        raise frappe.PermissionError("Raven bot is not assigned to the current student")
    if getattr(bot, "model_provider", None) != "Local LLM" or not getattr(bot, "is_ai_bot", False):
        raise frappe.ValidationError("Student Raven bot must use Local LLM")
    raven_user = getattr(bot, "raven_user", None)
    if not isinstance(raven_user, str) or not raven_user:
        raise frappe.ValidationError("Student Raven bot has no Raven bot identity")
    identity = frappe.db.get_value("Raven User", raven_user, ["type", "bot", "enabled"], as_dict=True)
    if not identity or identity.get("type") != "Bot" or identity.get("bot") != bot.name or not identity.get("enabled"):
        raise frappe.ValidationError("Student Raven bot identity is invalid")


def patch_features_enabled() -> bool:
    """True only for the JSON boolean ``raven_chat_bridge_patch_features: true``.

    Decision ق-O: the MVP installs no Raven patch, so the default is off.  The
    three ``Raven Message Action`` records serve only UI that Raven
    patches 0001/0003/0007 add. Selection fields also serve browser dispatch.
    Without patch 0001, Raven 3.0.0 shows *every* enabled message action on
    every message to every user (T3 §4.4), so installing them would put
    "RAG Chat: ..." actions into all of the university's Raven chats.  The
    isolated bench, which applies the patches, sets the switch explicitly.
    """

    return frappe.conf.get(PATCH_FEATURES_CONFIG) is True


_FEEDBACK_FIELDS=(
    {'fieldname':'rag_feedback_desired','label':'Managed feedback desired','fieldtype':'Select','options':'\nlike\ndislike\ncleared'},
    {'fieldname':'rag_feedback_revision','label':'Managed feedback revision','fieldtype':'Int','default':'0'},
    {'fieldname':'rag_feedback_ack_revision','label':'Managed feedback acknowledged revision','fieldtype':'Int','default':'0'},
    {'fieldname':'rag_feedback_attempts','label':'Managed feedback attempts','fieldtype':'Int','default':'0'},
    {'fieldname':'rag_feedback_next_attempt_at','label':'Managed feedback next attempt','fieldtype':'Datetime'},
    {'fieldname':'rag_feedback_failure_code','label':'Managed feedback failure code','fieldtype':'Data'},
    {'fieldname':'rag_feedback_reason_code','label':'Managed feedback reason','fieldtype':'Data'},
    {'fieldname':'rag_feedback_detail','label':'Managed feedback detail','fieldtype':'Long Text'},
    {'fieldname':'rag_feedback_suggested_answer','label':'Managed feedback suggested answer','fieldtype':'Long Text'},
)

def _feedback_field_specs():
    """One effective schema for creation, verification, and preflight."""
    return tuple(dict(spec, dt='Raven Message', hidden=1, read_only=1, no_copy=1,
                      options=spec.get('options', ''), default=spec.get('default', ''))
                 for spec in _FEEDBACK_FIELDS)


def ensure_native_feedback_custom_fields():
    for spec in _feedback_field_specs():
        existing=frappe.db.get_value('Custom Field',{'dt':'Raven Message','fieldname':spec['fieldname']},['fieldtype','options','read_only','hidden','default','no_copy'],as_dict=True)
        if existing:
            if existing.get('fieldtype')!=spec['fieldtype']or(existing.get('options')or'')!=spec.get('options','')or not existing.get('read_only')or not existing.get('hidden')or not existing.get('no_copy')or str(existing.get('default')or'')!=spec.get('default',''):
                raise frappe.ValidationError('managed native feedback field conflicts')
        else:frappe.get_doc({'doctype':'Custom Field',**spec}).insert(ignore_permissions=True)
    frappe.db.add_index('Raven Message',['is_bot_message','rag_feedback_next_attempt_at','name'],'rag_native_feedback_due')


def _preflight_owned_fields(*, selection: bool) -> None:
    """Inspect all existing owned fields before issuing any lifecycle DDL."""
    specs = [dict(spec, dt="Raven Message") for spec in _handoff_field_specs()]
    specs.extend(_feedback_field_specs())
    if selection:
        specs.extend(_LIBRARY_SELECTION_FIELDS)
    specs.append({"dt": "Raven Bot", "fieldname": STUDENT_USER_FIELD,
                  "fieldtype": "Link", "options": "User", "unique": 1, "read_only": 1})
    checks = ("fieldtype", "options", "read_only", "hidden", "no_copy", "default", "unique")
    for spec in specs:
        existing = frappe.db.get_value("Custom Field", {"dt": spec["dt"], "fieldname": spec["fieldname"]}, list(checks), as_dict=True)
        column_present = frappe.db.has_column(spec["dt"], spec["fieldname"])
        if not existing:
            if frappe.get_meta(spec["dt"]).has_field(spec["fieldname"]) or column_present:
                raise frappe.ValidationError("Bridge field conflicts with an existing native field or column")
            continue
        if not column_present:
            raise frappe.ValidationError("Bridge custom field is missing its native database column")
        for key in checks:
            if key not in spec:
                continue
            actual, expected = existing.get(key), spec[key]
            if key in {"read_only", "hidden", "no_copy", "unique"}:
                matches = actual in (True, 1) if expected == 1 else actual in (False, 0, None)
            elif key in {"options", "default"}:
                matches = str(actual or "") == str(expected or "")
            else:
                matches = actual == expected
            if not matches:
                raise frappe.ValidationError("Bridge custom field conflicts with native schema")
        if spec["dt"] == "Raven Bot" and spec["fieldname"] == STUDENT_USER_FIELD:
            if not frappe.db.get_column_index("tabRaven Bot", STUDENT_USER_FIELD, unique=True):
                raise frappe.ValidationError("Raven Bot student_user unique database index is missing")


def provision_lifecycle_schema() -> None:
    """Install or verify everything the bridge needs; raise on any problem.

    Always: the eight core fields (``Raven Bot.student_user`` and the seven
    handoff fields on ``Raven Message``) and the reconcile index -- the
    patch-free student path cannot run without them. Validated browser dispatch
    or patch mode also needs the five selection fields. Only patch mode installs
    message actions. With the patch switch off, bridge-owned message actions left
    by an earlier install are removed so they stop showing to every Raven
    user; selection fields that already exist are left alone (their columns
    may hold data, and hidden read-only fields show nowhere).

    Strict on purpose: ``after_install`` and the isolated bootstrap call it
    directly so a broken schema stops them.  ``after_migrate`` wraps it.
    """

    global _handoff_schema_verified
    _handoff_schema_verified = False
    # The recovery entry point must enforce the same guard as installation.
    lms_compatibility.assert_native_compatibility()
    # Validate dispatch/auth configuration before any lifecycle mutation.
    browser_mode = browser_dispatch_enabled()
    patch_mode = patch_features_enabled()
    _preflight_owned_fields(selection=browser_mode or patch_mode)
    ensure_student_bot_custom_field()
    ensure_message_handoff_custom_fields()
    ensure_native_feedback_custom_fields()
    if browser_mode or patch_mode:
        ensure_library_selection_custom_fields()
    if patch_mode:
        ensure_bridge_message_actions()
    else:
        remove_bridge_message_actions()


def before_install() -> None:
    """Refuse incompatible native dependencies before bridge installation."""
    lms_compatibility.assert_native_compatibility(installing=True)
    _preflight_owned_fields(selection=False)


def after_install() -> None:
    """Installing our own app may fail loudly: nothing of the site depends on it."""

    lms_compatibility.assert_native_compatibility(installing=True)
    provision_lifecycle_schema()


def after_migrate() -> None:
    """Never fail the university's ``bench migrate``; disable the bridge instead.

    ``after_migrate`` runs at the end of *every* migrate of the site, for
    every app's upgrade.  A raise here would stop the university's own
    migration because of our feature (T1 R1).  So a provisioning error is
    logged, the bridge is switched off in ``site_config.json``
    (``raven_chat_bridge_enabled: false`` plus
    ``raven_chat_bridge_disabled_reason``), and migrate continues.  The
    feature fails closed, the site does not: with the switch off the message
    hooks return early, ``ensure_assistant`` refuses, the reconcile cron does
    nothing, and every signed API-to-bridge callback and reader
    (``events._require_callback_request``) refuses.  One hook deliberately
    keeps running: :func:`keep_bridge_student_website_user`, so a disabled
    bridge never lets a later save promote its students to Desk.  Nothing re-enables it automatically: an operator fixes the
    cause, runs ``bench --site <site> execute
    raven_chat_bridge.provisioning.provision_lifecycle_schema`` (strict) and
    sets ``raven_chat_bridge_enabled`` again.
    """

    try:
        lms_compatibility.assert_native_compatibility()
        provision_lifecycle_schema()
    except Exception as exc:  # noqa: BLE001 - must not fail the site's migrate
        _log_bridge_error("raven_chat_bridge: after_migrate provisioning failed; bridge disabled")
        _disable_bridge(f"after_migrate provisioning failed: {type(exc).__name__}")


def _disable_bridge(reason: str) -> None:
    try:
        from frappe.installer import update_site_config

        update_site_config(ENABLED_CONFIG, False)
        update_site_config(DISABLED_REASON_CONFIG, reason)
    except Exception:  # noqa: BLE001
        _log_bridge_error("raven_chat_bridge: could not write the disabled switch")
    # The running process must stop serving the feature even if the file
    # write failed: ``frappe.conf`` is what every bridge hook reads.
    try:
        frappe.conf[ENABLED_CONFIG] = False
        frappe.conf[DISABLED_REASON_CONFIG] = reason
    except Exception:  # noqa: BLE001
        pass


def _log_bridge_error(title: str) -> None:
    try:
        frappe.log_error(title=title)
    except Exception:  # noqa: BLE001 - logging must never be the failure
        pass


def remove_bridge_message_actions() -> list[str]:
    """Delete only the bridge's own ``Raven Message Action`` records.

    A record is ours only when both its name and its function path match the
    definition this app installs, so a university action that merely reuses
    a title is never touched.  Returns the names removed.
    """

    removed: list[str] = []
    for spec in _BRIDGE_MESSAGE_ACTIONS:
        names = frappe.get_all(
            "Raven Message Action",
            filters={
                "action_name": spec["action_name"],
                "custom_function_path": spec["custom_function_path"],
            },
            pluck="name",
        )
        for name in names:
            frappe.delete_doc("Raven Message Action", name, ignore_permissions=True, force=True)
            removed.append(name)
    return removed


def remove_library_selection_custom_fields() -> list[str]:
    """Delete the five selection ``Custom Field`` records, if they exist.

    Frappe's ``CustomField.on_trash`` removes the field from the DocType's
    meta but does not ``DROP COLUMN``; the columns stay until a
    ``bench trim-tables`` an operator chooses to run (see
    :func:`before_uninstall`).
    """

    removed: list[str] = []
    for spec in _LIBRARY_SELECTION_FIELDS:
        names = frappe.get_all(
            "Custom Field",
            filters={"dt": spec["dt"], "fieldname": spec["fieldname"]},
            pluck="name",
        )
        for name in names:
            frappe.delete_doc("Custom Field", name, ignore_permissions=True, force=True)
            removed.append(name)
    return removed


def remove_reconcile_scheduled_job() -> list[str]:
    """Delete the ``Scheduled Job Type`` Frappe synced from our cron hook.

    Uninstall removes the hook, but the synced record stays until the next
    ``bench migrate`` and would keep calling a module that no longer exists.
    """

    names = frappe.get_all("Scheduled Job Type", filters={"method": RECONCILE_JOB_METHOD}, pluck="name")
    for name in names:
        frappe.delete_doc("Scheduled Job Type", name, ignore_permissions=True, force=True)
    return list(names)


def revoke_bridge_student_raven_access() -> list[str]:
    """Take back the ``Raven User`` role the bridge gave its students.

    Only accounts that own a bridge ``Raven Bot`` (``student_user``) and are
    still a Website User with none of :data:`PRIVILEGED_ROLES`; anyone the
    university made staff keeps what the university gave.  The role row is
    deleted directly, not through ``User.save``: a save would run
    ``User.validate``, whose ``set_system_user`` is exactly the promotion
    this prevents.  The student's ``Raven User`` record is disabled (no row
    is deleted), as Raven itself does when the role goes.  Returns the users
    revoked.
    """

    owners = frappe.get_all("Raven Bot", filters={STUDENT_USER_FIELD: ["is", "set"]}, pluck=STUDENT_USER_FIELD)
    revoked: list[str] = []
    for user in dict.fromkeys(owners):
        if not isinstance(user, str) or not user:
            continue
        if frappe.db.get_value("User", user, "user_type") != "Website User":
            continue
        privileged = frappe.get_all(
            "Has Role",
            filters={"parent": user, "parenttype": "User", "role": ["in", sorted(PRIVILEGED_ROLES)]},
            pluck="role",
            limit_page_length=1,
        )
        if privileged:
            continue
        frappe.db.delete("Has Role", {"parent": user, "parenttype": "User", "role": RAVEN_USER_ROLE})
        frappe.db.set_value("Raven User", {"user": user, "type": "User"}, "enabled", 0, update_modified=False)
        frappe.clear_cache(user=user)
        revoked.append(user)
    return revoked


def before_uninstall() -> None:
    """Remove what this app created that is safe to remove; keep student data.

    Removed (each step independent and logged, so one failure neither stops
    the others nor blocks the university's uninstall):

    * the three bridge ``Raven Message Action`` records -- left behind they
      would point at functions that no longer exist;
    * the five library-selection ``Custom Field`` records, if a patched
      install created them;
    * the ``Scheduled Job Type`` of the reconcile cron;
    * only with the explicit JSON-true site opt-in
      `raven_chat_bridge_revoke_student_access_on_uninstall`, the Raven access
      the bridge granted (:func:`revoke_bridge_student_raven_access`):
      for every student that owns a bridge ``Raven Bot`` and is still a plain
      Website User, its ``Raven User`` *role row* and the *enabled* flag of
      its ``Raven User`` record.  Without the ``User.validate`` hook, which
      leaves with the app, Raven's role (``desk_access=1`` on Raven 3) would
      make the student a System User with Desk on its next save.  This
      revokes a permission; it deletes no record and no message.

    Kept, by decision: the eight core fields -- ``Raven Bot.student_user``
    and the seven ``rag_chat_*`` handoff fields on ``Raven Message`` -- with
    their indexes.  They carry data (which student owns which bot, the
    delivery state of every question); deleting them is deleting data, which
    this project may not do on the university's tables.  Hidden and
    read-only, they are inert once the app is gone.  Also kept: the student
    bots, their ``Raven User`` records (disabled only with the opt-in above), DMs, threads
    and messages -- all Raven data.

    Optional, manual, only after a fresh ``bench backup`` and with the
    owner's approval (never run by this hook)::

        bench --site <site> console
        >>> for dt, f in [("Raven Bot", "student_user")] + [("Raven Message", f) for f in (
        ...     "rag_chat_handoff_state", "rag_chat_handoff_channel_id", "rag_chat_job_id",
        ...     "rag_chat_question_digest", "rag_chat_source_revision",
        ...     "rag_chat_handoff_attempts", "rag_chat_next_attempt_at")]:
        ...     frappe.delete_doc("Custom Field", f"{dt}-{f}", force=True)
        >>> frappe.db.commit()
        bench --site <site> trim-tables --dry-run   # review, then without --dry-run

    Frappe calls this hook even for ``uninstall-app --dry-run``, without
    passing the flag. Only the Click context of that exact command with
    ``dry_run is False`` proves this is a real uninstall. Every other context
    returns before any read, write, cleanup or Error Log entry.
    """

    context = click.get_current_context(silent=True)
    if (
        context is None
        or context.command.name != "uninstall-app"
        or context.params.get("dry_run") is not False
    ):
        return
    if frappe.get_meta('Raven Message').has_field('rag_feedback_revision')and frappe.db.exists('Raven Message',{'rag_feedback_revision':['>',0]}):
        raise frappe.ValidationError('native feedback state requires reviewed archive before uninstall')
    steps = [
        remove_bridge_message_actions,
        remove_library_selection_custom_fields,
        remove_reconcile_scheduled_job,
    ]
    if frappe.conf.get(UNINSTALL_REVOKE_ACCESS_CONFIG) is True:
        steps.append(revoke_bridge_student_raven_access)
    for step in steps:
        try:
            removed = step()
            print(f"raven_chat_bridge: {step.__name__}: removed {len(removed)}")
        except Exception:  # noqa: BLE001 - one step must not block the uninstall
            _log_bridge_error(f"raven_chat_bridge: {step.__name__} failed during uninstall")
            print(f"raven_chat_bridge: {step.__name__} failed; see Error Log")
