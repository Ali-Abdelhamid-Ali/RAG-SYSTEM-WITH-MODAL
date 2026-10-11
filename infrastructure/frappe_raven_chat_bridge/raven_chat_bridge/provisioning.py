"""Authenticated, idempotent provisioning of one Raven bot per student."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from urllib.parse import quote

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
        ["fieldtype", "options", "unique"],
        as_dict=True,
    )
    if (
        not existing
        or existing.get("fieldtype") != "Link"
        or existing.get("options") != "User"
        or not existing.get("unique")
    ):
        raise frappe.ValidationError("Raven Bot student_user field must be a unique User link")


def ensure_message_handoff_custom_fields() -> None:
    """Install bridge-owned durable state on native Raven messages once.

    These fields are a reconciliation marker, not a second transcript or an
    application queue.  They are installed only by lifecycle hooks, never by
    an interactive request.
    """
    global _handoff_schema_verified
    for field_spec in _HANDOFF_FIELDS:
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
    for field_spec in _HANDOFF_FIELDS:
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
    if not frappe.conf.get("raven_chat_bridge_enabled"):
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
    return {
        "bot_name": bot.name,
        "raven_user": bot.raven_user,
        "parent_channel_id": parent_channel_id,
        "raven_path": f"/raven/dm-channel/{quote(parent_channel_id, safe='')}",
    }


@frappe.whitelist(methods=["POST"])
def provision_current_student_bot() -> dict[str, str]:
    """Compatibility name for clients that have not moved to ensure_assistant."""

    return ensure_assistant()


def _current_student() -> tuple[str, str]:
    user = _authenticated_student_user()
    return user, _current_student_raven_user(user)


def _authenticated_student_user() -> str:
    user = getattr(frappe.session, "user", None)
    if not isinstance(user, str) or not user or user in {"Guest", "Administrator"}:
        raise frappe.PermissionError("An authenticated student session is required")
    if not has_configured_student_role(user):
        raise frappe.PermissionError("Only students may provision this Raven bot")
    if frappe.db.get_value("User", user, "enabled") != 1:
        raise frappe.PermissionError("The current user is disabled")
    return user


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


def _current_student_raven_user(user: str) -> str:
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
    """Use Raven's own User hook to add the least-privilege Raven User role."""

    if frappe.db.get_value("Role", "Raven User", "desk_access") != 0:
        raise frappe.ValidationError("Raven User role must not grant Desk access")
    student = frappe.get_doc("User", user)
    # This changes neither User.user_type nor any ERP role beyond Raven's
    # documented access role. The installed Raven hook creates type=User.
    student.flags.ignore_permissions = True
    student.add_roles("Raven User")
    from raven.raven.doctype.raven_user.raven_user import add_user_to_raven

    add_user_to_raven(student, None)
    raven_user = frappe.db.get_value("Raven User", {"user": user, "type": "User", "enabled": 1}, "name")
    if not isinstance(raven_user, str) or not raven_user:
        raise frappe.ValidationError("Could not provision the current student's Raven identity")
    return raven_user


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


def after_install() -> None:
    ensure_student_bot_custom_field()
    ensure_message_handoff_custom_fields()
    ensure_library_selection_custom_fields()
    ensure_bridge_message_actions()


def after_migrate() -> None:
    ensure_student_bot_custom_field()
    ensure_message_handoff_custom_fields()
    ensure_library_selection_custom_fields()
    ensure_bridge_message_actions()
