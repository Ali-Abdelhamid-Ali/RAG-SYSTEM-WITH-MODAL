"""Opt-in isolated HTTP session proof for the bridge; never run against university data."""

from __future__ import annotations

import secrets
import sys
import json
import time
import traceback
from hashlib import sha256
from dataclasses import dataclass, field

import requests


SITE = "raven.localhost"
BASE_URL = "http://127.0.0.1:8000"


def _connect_site() -> None:
    import frappe

    if getattr(frappe.local, "site", None) != SITE:
        frappe.init(SITE, sites_path="sites")
        frappe.connect()
ENSURE_PATH = "/api/method/raven_chat_bridge.provisioning.ensure_assistant"
HISTORY_PATH = "/api/method/raven_chat_bridge.events.get_chat_history"


def _retrieval_result_count() -> int:
    """Read an isolated API-owned answer table without creating a Frappe DocType.

    ``model_runs`` was dropped in M8.2 (model calls are traced in LangSmith,
    not stored).  ``retrieval_results`` survives and every answered question
    writes to it, so an unchanged count still proves this auth probe
    produced no answer.
    """
    import frappe

    return int(frappe.db.sql("SELECT COUNT(*) FROM retrieval_results")[0][0])


def _activity_counts() -> dict[str, int]:
    """Count only non-content workflow artifacts to prove this auth probe is inert."""

    import frappe

    return {
        "jobs": int(frappe.db.sql("SELECT COUNT(*) FROM rag_chat_jobs")[0][0]),
        "retrieval_results": _retrieval_result_count(),
        "marked_handoffs": int(
            frappe.db.sql(
                "SELECT COUNT(*) FROM `tabRaven Message` WHERE rag_chat_handoff_state IS NOT NULL"
            )[0][0]
        ),
    }


def _close_read_snapshot() -> None:
    """Release the Bench helper's read-only Maria transaction before HTTP work."""

    import frappe

    frappe.db.rollback()


@dataclass
class Created:
    user: str
    eligibility_role: str | None = None
    student_raven_user: str | None = None
    bot: str | None = None
    bot_raven_user: str | None = None
    parent_channel: str | None = None
    fixture_root_message: str | None = None
    fixture_thread: str | None = None
    session_ids: set[str] = field(default_factory=set)


def _configured_eligibility_role() -> str:
    from raven_chat_bridge.provisioning import configured_student_roles

    roles = configured_student_roles()
    if not roles:
        raise AssertionError("isolated bridge has no configured student eligibility role")
    return roles[0]


def _setup() -> tuple[Created, str, int]:
    import frappe
    from frappe.utils.password import update_password

    marker = secrets.token_hex(12)
    user = f"session-auth-{marker}@example.invalid"
    password = secrets.token_urlsafe(32)
    eligibility_role = _configured_eligibility_role()
    created = Created(user=user, eligibility_role=eligibility_role)
    _connect_site()
    frappe.set_user("Administrator")
    before = _retrieval_result_count()
    try:
        frappe.get_doc(
            {
                "doctype": "User",
                "email": user,
                "first_name": "Session Auth Probe",
                "enabled": 1,
                "send_welcome_email": 0,
                "roles": [{"role": role} for role in dict.fromkeys((eligibility_role, "Raven User"))],
            }
        ).insert(ignore_permissions=True)
        update_password(user, password, logout_all_sessions=True)
        existing = frappe.db.get_value("Raven User", {"user": user, "type": "User"}, "name")
        if not existing:
            existing = frappe.get_doc(
                {"doctype": "Raven User", "user": user, "type": "User", "enabled": 1}
            ).insert(ignore_permissions=True).name
        created.student_raven_user = existing
        frappe.db.commit()
        return created, password, before
    except Exception:
        _cleanup(created)
        raise


def _require_eligibility_role(created: Created) -> str:
    _require_generated_test_user(created.user)
    role = created.eligibility_role
    if not isinstance(role, str) or not role:
        raise AssertionError("temporary user has no configured eligibility role")
    return role


def _retry_marker_write(operation) -> None:
    """Retry only the isolated helper's transient deadlock-prone marker writes."""

    import frappe

    for attempt in range(3):
        try:
            operation()
            frappe.db.commit()
            return
        except Exception as exc:
            # The caller may perform marker-only cleanup after this failure.
            # Always release the failed transaction first, including the final
            # deadlock attempt and non-deadlock errors that we do not retry.
            frappe.db.rollback()
            if type(exc).__name__ != "QueryDeadlockError" or attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))


def _remember_temporary_session(created: Created, sid: str | None) -> str:
    """Record only a current marker user's opaque sid for finally cleanup."""

    _require_generated_test_user(created.user)
    if not isinstance(sid, str) or not sid or sid == "Guest" or len(sid) > 255:
        raise AssertionError("temporary session id is invalid")
    created.session_ids.add(sid)
    return sid


def _set_temporary_user_enabled(created: Created, enabled: bool) -> None:
    import frappe

    _require_generated_test_user(created.user)
    _retry_marker_write(lambda: frappe.db.set_value("User", created.user, "enabled", int(enabled)))


def _remove_temporary_eligibility_role(created: Created) -> None:
    import frappe

    role = _require_eligibility_role(created)
    _retry_marker_write(
        lambda: frappe.db.delete(
            "Has Role",
            {"parent": created.user, "parenttype": "User", "parentfield": "roles", "role": role},
        )
    )


def _restore_temporary_eligibility_role(created: Created) -> None:
    import frappe

    role = _require_eligibility_role(created)
    filters = {"parent": created.user, "parenttype": "User", "parentfield": "roles", "role": role}
    if not frappe.db.exists("Has Role", filters):
        _retry_marker_write(lambda: frappe.get_doc({"doctype": "Has Role", **filters}).insert(ignore_permissions=True))


def _capture_created(created: Created, payload: dict) -> None:
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, dict):
        raise AssertionError("missing bridge provisioning response")
    values = {
        "bot": message.get("bot_name"),
        "bot_raven_user": message.get("raven_user"),
        "parent_channel": message.get("parent_channel_id"),
    }
    if not all(isinstance(value, str) and value for value in values.values()):
        raise AssertionError("bridge provisioning response is incomplete")
    for name, value in values.items():
        setattr(created, name, value)


def _fixture_ids(created: Created) -> tuple[str, str]:
    """Return two bounded, marker-derived names for the non-event auth fixture."""

    _require_generated_test_user(created.user)
    marker = created.user.removeprefix("session-auth-").removesuffix("@example.invalid")
    root = f"session-auth-root-{marker}"
    thread = f"session-auth-thread-{marker}"
    if max(len(root), len(thread)) > 140:
        raise AssertionError("test fixture identifier exceeds Raven's native limit")
    return root, thread


def _require_owned_parent(created: Created) -> None:
    """Prove the existing provisioned direct message belongs only to this marker user/bot."""

    import frappe

    required = (created.student_raven_user, created.bot, created.bot_raven_user, created.parent_channel)
    if not all(isinstance(value, str) and value for value in required):
        raise AssertionError("temporary student provisioning is incomplete")
    parent = frappe.db.get_value(
        "Raven Channel",
        created.parent_channel,
        ["name", "is_direct_message", "is_thread", "dm_user_1", "dm_user_2"],
        as_dict=True,
    )
    expected_users = {created.student_raven_user, created.bot_raven_user}
    if not parent or not bool(parent.get("is_direct_message")) or bool(parent.get("is_thread")):
        raise AssertionError("temporary parent channel is not a direct message")
    if {parent.get("dm_user_1"), parent.get("dm_user_2")} != expected_users:
        raise AssertionError("temporary parent channel is not bound to its marker identities")


def _insert_foreign_channel_fixture(created: Created) -> str:
    """Create one synthetic B-owned AI thread without Raven document events.

    Raven Message document hooks create AI handoffs. This direct SQL fixture is
    therefore intentionally limited to an isolated marker account and does not
    use ``Document.insert``.
    """

    import frappe

    _require_owned_parent(created)
    root_id, thread_id = _fixture_ids(created)
    # Register both names before the first write so a partially created fixture
    # remains recoverable by the guarded finally cleanup.
    created.fixture_root_message = root_id
    created.fixture_thread = thread_id
    now = frappe.utils.now_datetime()
    frappe.db.sql(
        """INSERT INTO `tabRaven Message`
            (name, creation, modified, modified_by, owner, docstatus, idx,
             channel_id, text, message_type, content, is_bot_message, is_thread)
           VALUES (%s, %s, %s, %s, %s, 0, 0, %s, %s, 'Text', %s, 0, 1)""",
        (root_id, now, now, created.user, created.user, created.parent_channel, "<p>auth fixture</p>", "auth fixture"),
    )
    frappe.db.sql(
        """INSERT INTO `tabRaven Channel`
            (name, creation, modified, modified_by, owner, docstatus, idx,
             channel_name, type, is_thread, is_ai_thread, is_dm_thread, thread_bot)
           VALUES (%s, %s, %s, %s, %s, 0, 0, %s, 'Private', 1, 1, 1, %s)""",
        (thread_id, now, now, created.user, created.user, root_id, created.bot),
    )
    frappe.db.commit()
    return thread_id


def _cleanup_foreign_channel_fixture(created: Created) -> None:
    """Delete only a complete or partial marker-bound non-event fixture."""

    import frappe

    root_id, thread_id = created.fixture_root_message, created.fixture_thread
    if root_id is None and thread_id is None:
        return
    if not isinstance(root_id, str) or not isinstance(thread_id, str):
        raise AssertionError("partial foreign-channel fixture identity is invalid")
    if (root_id, thread_id) != _fixture_ids(created):
        raise AssertionError("foreign-channel fixture identifiers are not deterministic")
    def delete_revalidated_fixture() -> None:
        _require_owned_parent(created)
        thread = frappe.db.get_value(
            "Raven Channel",
            thread_id,
            ["name", "owner", "channel_name", "is_thread", "is_ai_thread", "is_dm_thread", "thread_bot"],
            as_dict=True,
        )
        root = frappe.db.get_value(
            "Raven Message",
            root_id,
            ["name", "owner", "channel_id", "message_type", "is_bot_message", "is_thread"],
            as_dict=True,
        )
        # Validate every existing side before deleting either one. An orphaned
        # thread without its exact root is ambiguous and must remain visible.
        if thread and not root:
            raise AssertionError("foreign-channel fixture thread has no marker-bound root")
        if thread and not (
            thread.get("owner") == created.user
            and thread.get("channel_name") == root_id
            and bool(thread.get("is_thread"))
            and bool(thread.get("is_ai_thread"))
            and bool(thread.get("is_dm_thread"))
            and thread.get("thread_bot") == created.bot
        ):
            raise AssertionError("foreign-channel fixture thread is not marker-bound")
        if root and not (
            root.get("owner") == created.user
            and root.get("channel_id") == created.parent_channel
            and root.get("message_type") == "Text"
            and not bool(root.get("is_bot_message"))
            and bool(root.get("is_thread"))
        ):
            raise AssertionError("foreign-channel fixture root is not marker-bound")
        if thread:
            frappe.db.sql(
                """DELETE FROM `tabRaven Channel`
                   WHERE name=%s AND owner=%s AND channel_name=%s
                     AND is_thread=1 AND is_ai_thread=1 AND is_dm_thread=1 AND thread_bot=%s""",
                (thread_id, created.user, root_id, created.bot),
            )
        if root:
            frappe.db.sql(
                """DELETE FROM `tabRaven Message`
                   WHERE name=%s AND owner=%s AND channel_id=%s
                     AND message_type='Text' AND is_bot_message=0 AND is_thread=1""",
                (root_id, created.user, created.parent_channel),
            )

    _retry_marker_write(delete_revalidated_fixture)


def _expire_temporary_session(created: Created, sid: str) -> None:
    """Force Frappe's normal cache-miss/expired-row path for one temporary sid."""

    import frappe
    from frappe.sessions import get_expired_threshold
    from frappe.utils import add_to_date

    _require_generated_test_user(created.user)
    if not isinstance(sid, str) or not sid or sid == "Guest" or len(sid) > 255:
        raise AssertionError("temporary session id is invalid")
    rows = frappe.db.sql(
        "SELECT sid, user FROM `tabSessions` WHERE sid=%s AND user=%s",
        (sid, created.user),
        as_dict=True,
    )
    if len(rows) != 1:
        raise AssertionError("temporary session is not uniquely bound to its marker user")
    expired_at = add_to_date(get_expired_threshold(), seconds=-1, as_string=True)
    frappe.db.sql(
        "UPDATE `tabSessions` SET lastupdate=%s WHERE sid=%s AND user=%s",
        (expired_at, sid, created.user),
    )
    # Persist the expired durable row before invalidating its cache entry so a
    # concurrent unchanged-cookie request cannot repopulate the old record.
    frappe.db.commit()
    # The next unchanged-cookie request must fall through to Frappe's DB
    # expiration check rather than use a still-fresh cached session object.
    frappe.cache.hdel("session", sid)


def _cleanup_temporary_sessions(created: Created) -> None:
    """Clear cache/database session rows owned by this one generated user only."""

    import frappe

    _require_generated_test_user(created.user)
    def delete_revalidated_sessions() -> None:
        rows = frappe.db.sql("SELECT sid FROM `tabSessions` WHERE user=%s", created.user, as_dict=True)
        session_ids = set(created.session_ids)
        for row in rows:
            sid = row.get("sid")
            if not isinstance(sid, str) or not sid:
                raise AssertionError("marker user has an invalid session row")
            session_ids.add(sid)
        for sid in session_ids:
            frappe.db.delete("Sessions", {"sid": sid, "user": created.user})
        # Cache mutation follows only the exact, revalidated user-scoped rows.
        for sid in session_ids:
            frappe.cache.hdel("session", sid)

    _retry_marker_write(delete_revalidated_sessions)


def _assert_expired_session_deleted(created: Created, sid: str) -> None:
    """Verify Frappe's expiry branch removed exactly the temporary sid."""

    import frappe

    _require_generated_test_user(created.user)
    rows = frappe.db.sql(
        "SELECT sid FROM `tabSessions` WHERE sid=%s AND user=%s",
        (sid, created.user),
        as_dict=True,
    )
    if rows or frappe.cache.hget("session", sid) is not None:
        raise AssertionError("Frappe did not remove the expired temporary session")


def _student_bot_name(user: str) -> str:
    """Match the bridge's deterministic student-bot name without guessing IDs."""

    suffix = " assistant"
    max_length = 140
    if len(user) + len(suffix) <= max_length:
        return f"{user}{suffix}"
    digest = sha256(user.encode("utf-8")).hexdigest()[:12]
    prefix_length = max_length - len(suffix) - len(digest) - 1
    return f"{user[:prefix_length]}-{digest}{suffix}"


def _require_generated_test_user(user: str) -> None:
    marker_prefix = "session-auth-"
    suffix = "@example.invalid"
    if not user.startswith(marker_prefix) or not user.endswith(suffix):
        raise AssertionError("refusing cleanup for a non-test user")
    marker = user.removeprefix(marker_prefix).removesuffix(suffix)
    if len(marker) != 24 or any(character not in "0123456789abcdef" for character in marker):
        raise AssertionError("refusing cleanup for an invalid test-user marker")


def _one_or_none(records: list[dict], description: str):
    if len(records) > 1:
        raise AssertionError(f"ambiguous {description}; refusing cleanup")
    return records[0] if records else None


def _recover_uncaptured_provisioning(created: Created) -> None:
    """Verify and recover only artifacts deterministically bound to this User.

    ``ensure_assistant`` can commit its Bot/Raven User/DM before a malformed
    response reaches this helper.  Response values are never trusted for
    cleanup: every recorded value must match the fresh marker-bound Bot,
    Raven identity, and direct-message pair in the isolated site's database.
    Any missing or ambiguous relation fails closed.
    """

    import frappe

    _require_generated_test_user(created.user)
    expected_bot_name = _student_bot_name(created.user)

    student_identity = None
    if created.student_raven_user:
        student_identity = _one_or_none(
            frappe.db.get_all(
                "Raven User",
                filters={"name": created.student_raven_user, "user": created.user, "type": "User"},
                fields=["name", "user", "type", "enabled"],
                limit_page_length=2,
            ),
            "temporary student Raven identity",
        )
        if student_identity is None:
            raise AssertionError("temporary student Raven identity is not marker-bound")

    bot = _one_or_none(
        frappe.db.get_all(
            "Raven Bot",
            filters={"student_user": created.user, "bot_name": expected_bot_name},
            fields=["name", "student_user", "bot_name", "raven_user"],
            limit_page_length=2,
        ),
        "test-owned Raven Bot",
    )
    if bot is None:
        if created.bot or created.bot_raven_user or created.parent_channel:
            raise AssertionError("captured provisioning artifact is not marker-bound")
        return

    bot_name = bot.get("name")
    if not isinstance(bot_name, str) or not bot_name:
        raise AssertionError("test-owned Raven Bot has no name")
    if created.bot and created.bot != bot_name:
        raise AssertionError("response Bot conflicts with deterministic test Bot")
    created.bot = bot_name

    identity = _one_or_none(
        frappe.db.get_all(
            "Raven User",
            filters={"bot": bot_name, "type": "Bot"},
            fields=["name", "bot", "type", "enabled"],
            limit_page_length=2,
        ),
        "test-owned Raven bot identity",
    )
    if identity is None:
        if created.bot_raven_user or created.parent_channel:
            raise AssertionError("captured Bot identity is not marker-bound")
        return
    identity_name = identity.get("name")
    if not isinstance(identity_name, str) or not identity_name:
        raise AssertionError("test-owned Raven bot identity has no name")
    if created.bot_raven_user and created.bot_raven_user != identity_name:
        raise AssertionError("response Raven identity conflicts with deterministic test identity")
    created.bot_raven_user = identity_name

    if student_identity is None:
        if created.parent_channel:
            raise AssertionError("captured channel lacks a marker-bound student identity")
        return
    first, second = sorted((student_identity["name"], identity_name), reverse=True)
    channel = _one_or_none(
        frappe.db.get_all(
            "Raven Channel",
            filters={"is_direct_message": 1, "dm_user_1": first, "dm_user_2": second},
            fields=["name", "is_direct_message", "dm_user_1", "dm_user_2"],
            limit_page_length=2,
        ),
        "test-owned Raven direct message",
    )
    if channel is None:
        if created.parent_channel:
            raise AssertionError("captured channel is not marker-bound")
        return
    channel_name = channel.get("name")
    if not isinstance(channel_name, str) or not channel_name:
        raise AssertionError("test-owned Raven direct message has no name")
    if created.parent_channel and created.parent_channel != channel_name:
        raise AssertionError("response channel conflicts with deterministic test channel")
    created.parent_channel = channel_name

def _cleanup(created: Created) -> None:
    import frappe

    _connect_site()
    frappe.set_user("Administrator")
    # A previous read-only helper query can otherwise retain a REPEATABLE READ
    # snapshot while the HTTP server commits login/session work.  Never carry
    # that snapshot into teardown writes.
    _close_read_snapshot()
    _cleanup_foreign_channel_fixture(created)
    _cleanup_temporary_sessions(created)
    _recover_uncaptured_provisioning(created)
    _close_read_snapshot()

    def delete_parent() -> None:
        name = created.parent_channel
        if not isinstance(name, str) or not name:
            return
        parent = frappe.db.get_value(
            "Raven Channel",
            name,
            ["name", "is_direct_message", "is_thread", "dm_user_1", "dm_user_2"],
            as_dict=True,
        )
        if parent is None:
            return
        expected = {created.student_raven_user, created.bot_raven_user}
        if (
            not bool(parent.get("is_direct_message"))
            or bool(parent.get("is_thread"))
            or {parent.get("dm_user_1"), parent.get("dm_user_2")} != expected
        ):
            raise AssertionError("temporary parent channel is not bound to its marker identities")
        frappe.delete_doc("Raven Channel", name, force=1, ignore_permissions=True)

    _retry_marker_write(delete_parent)

    def delete_bot_and_identity() -> None:
        bot_name = created.bot
        identity_name = created.bot_raven_user
        if not isinstance(bot_name, str) or not bot_name:
            if isinstance(identity_name, str) and identity_name:
                raise AssertionError("marker Bot identity remains without its marker Bot")
            return
        bot = frappe.db.get_value(
            "Raven Bot",
            bot_name,
            ["name", "student_user", "bot_name", "raven_user"],
            as_dict=True,
        )
        if bot is None:
            if isinstance(identity_name, str) and identity_name and frappe.db.exists("Raven User", identity_name):
                raise AssertionError("marker Bot identity remains without its marker Bot")
            return
        if (
            bot.get("student_user") != created.user
            or bot.get("bot_name") != _student_bot_name(created.user)
            or bot.get("raven_user") != identity_name
        ):
            raise AssertionError("test-owned Raven Bot is not marker-bound")
        identity = frappe.db.get_value(
            "Raven User",
            identity_name,
            ["name", "bot", "type"],
            as_dict=True,
        )
        if not identity or identity.get("bot") != bot_name or identity.get("type") != "Bot":
            raise AssertionError("test-owned Raven bot identity is not marker-bound")
        frappe.delete_doc("Raven Bot", bot_name, force=1, ignore_permissions=True)
        frappe.delete_doc("Raven User", identity_name, force=1, ignore_permissions=True)

    _retry_marker_write(delete_bot_and_identity)

    def delete_student_identity_and_user() -> None:
        identity_name = created.student_raven_user
        identity = (
            frappe.db.get_value("Raven User", identity_name, ["name", "user", "type"], as_dict=True)
            if isinstance(identity_name, str) and identity_name
            else None
        )
        if identity is not None:
            if identity.get("user") != created.user or identity.get("type") != "User":
                raise AssertionError("temporary student Raven identity is not marker-bound")
            frappe.delete_doc("Raven User", identity_name, force=1, ignore_permissions=True)
        if frappe.db.exists("User", created.user):
            _require_generated_test_user(created.user)
            frappe.delete_doc("User", created.user, force=1, ignore_permissions=True)

    _retry_marker_write(delete_student_identity_and_user)


def _assert_cleanup(created: Created) -> None:
    """Prove that the exact temporary Frappe objects no longer exist."""
    import frappe

    _connect_site()
    _close_read_snapshot()
    try:
        exact_objects = (
            ("User", created.user),
            ("Raven User", created.student_raven_user),
            ("Raven Bot", created.bot),
            ("Raven User", created.bot_raven_user),
            ("Raven Channel", created.parent_channel),
            ("Raven Channel", created.fixture_thread),
            ("Raven Message", created.fixture_root_message),
        )
        if any(
            isinstance(name, str) and name and frappe.db.exists(doctype, name)
            for doctype, name in exact_objects
        ):
            raise AssertionError("test-owned Frappe object remained after cleanup")
        for channel_name in (created.parent_channel, created.fixture_thread):
            if not isinstance(channel_name, str) or not channel_name:
                continue
            members = int(
                frappe.db.sql(
                    "SELECT COUNT(*) FROM `tabRaven Channel Member` WHERE channel_id=%s",
                    channel_name,
                )[0][0]
            )
            if members:
                raise AssertionError("test-owned Raven channel memberships remained after cleanup")
        sessions = int(frappe.db.sql("SELECT COUNT(*) FROM `tabSessions` WHERE user=%s", created.user)[0][0])
        if sessions:
            raise AssertionError("test-owned Frappe sessions remained after cleanup")
        if any(frappe.cache.hget("session", sid) is not None for sid in created.session_ids):
            raise AssertionError("test-owned Frappe session cache entry remained after cleanup")
    finally:
        _close_read_snapshot()


_SAFE_ASSERTION_PREFIXES = (
    "guest expected",
    "login expected",
    "session provisioning expected",
    "disabled student expected",
    "role-revocation login expected",
    "removed student role expected",
    "restored student expected",
    "logout expected",
    "post-logout expected",
    "isolation-student login expected",
    "isolation-student ensure expected",
    "foreign-owner login expected",
    "foreign-owner provisioning expected",
    "foreign-owner history expected",
    "foreign student expected",
    "pre-expiry session expected",
    "expired session expected",
    "session proof must not",
    "Frappe did not remove",
)


def _safe_failure_marker(exc: Exception) -> dict[str, str]:
    """Return opt-in diagnostic evidence without serializing request/session data."""

    marker = {"exception_class": type(exc).__name__}
    if isinstance(exc, AssertionError):
        message = str(exc)
        if message.startswith(_SAFE_ASSERTION_PREFIXES):
            marker["assertion"] = message
    for frame in reversed(traceback.extract_tb(exc.__traceback__)):
        if frame.filename.endswith("runtime_http_session_auth.py"):
            marker["helper_stage"] = frame.name
            break
    return marker


def _main() -> int:
    created: Created | None = None
    foreign_created: Created | None = None
    session = requests.Session()
    foreign_session = requests.Session()
    isolation_session = requests.Session()
    try:
        created, password, before = _setup()
        activity_before = _activity_counts()
        _close_read_snapshot()
        guest = requests.post(BASE_URL + ENSURE_PATH, timeout=10)
        if guest.status_code not in {401, 403}:
            raise AssertionError(f"guest expected 401/403, got {guest.status_code}")
        login = session.post(BASE_URL + "/api/method/login", data={"usr": created.user, "pwd": password}, timeout=10)
        if login.status_code != 200:
            raise AssertionError(f"login expected 200, got {login.status_code}")
        _remember_temporary_session(created, session.cookies.get("sid"))
        provision = session.post(BASE_URL + ENSURE_PATH, timeout=15)
        if provision.status_code != 200:
            raise AssertionError(f"session provisioning expected 200, got {provision.status_code}")
        _capture_created(created, provision.json())

        _set_temporary_user_enabled(created, False)
        disabled = session.post(BASE_URL + ENSURE_PATH, timeout=10)
        if disabled.status_code not in {401, 403}:
            raise AssertionError(f"disabled student expected 401/403, got {disabled.status_code}")
        _set_temporary_user_enabled(created, True)

        role_session = requests.Session()
        try:
            role_login = role_session.post(
                BASE_URL + "/api/method/login", data={"usr": created.user, "pwd": password}, timeout=10
            )
            if role_login.status_code != 200:
                raise AssertionError(f"role-revocation login expected 200, got {role_login.status_code}")
            _remember_temporary_session(created, role_session.cookies.get("sid"))
            _remove_temporary_eligibility_role(created)
            role_removed = role_session.post(BASE_URL + ENSURE_PATH, timeout=10)
            if role_removed.status_code not in {401, 403}:
                raise AssertionError(f"removed student role expected 401/403, got {role_removed.status_code}")
            _restore_temporary_eligibility_role(created)
            restored = role_session.post(BASE_URL + ENSURE_PATH, timeout=10)
            if restored.status_code != 200:
                raise AssertionError(f"restored student expected 200, got {restored.status_code}")
            logout = role_session.post(BASE_URL + "/api/method/logout", timeout=10)
            if logout.status_code != 200:
                raise AssertionError(f"logout expected 200, got {logout.status_code}")
            post_logout = role_session.post(BASE_URL + ENSURE_PATH, timeout=10)
            if post_logout.status_code not in {401, 403}:
                raise AssertionError(f"post-logout expected 401/403, got {post_logout.status_code}")
        finally:
            _restore_temporary_eligibility_role(created)
            role_session.close()

        # Reauthenticate A after the role-session/logout check. Its immediate
        # successful request proves a later B-channel denial is isolation, not
        # an invalidated cookie.
        isolation_login = isolation_session.post(
            BASE_URL + "/api/method/login", data={"usr": created.user, "pwd": password}, timeout=10
        )
        if isolation_login.status_code != 200:
            raise AssertionError(f"isolation-student login expected 200, got {isolation_login.status_code}")
        _remember_temporary_session(created, isolation_session.cookies.get("sid"))
        isolation_positive = isolation_session.post(BASE_URL + ENSURE_PATH, timeout=15)
        if isolation_positive.status_code != 200:
            raise AssertionError(f"isolation-student ensure expected 200, got {isolation_positive.status_code}")

        # Build a separate, marker-bound student's valid AI-thread topology.
        # It is created with raw fixture rows only, so this authorization probe
        # cannot enqueue a handoff or ask a model to answer the root message.
        foreign_created, foreign_password, _ = _setup()
        foreign_login = foreign_session.post(
            BASE_URL + "/api/method/login",
            data={"usr": foreign_created.user, "pwd": foreign_password},
            timeout=10,
        )
        if foreign_login.status_code != 200:
            raise AssertionError(f"foreign-owner login expected 200, got {foreign_login.status_code}")
        _remember_temporary_session(foreign_created, foreign_session.cookies.get("sid"))
        foreign_provision = foreign_session.post(BASE_URL + ENSURE_PATH, timeout=15)
        if foreign_provision.status_code != 200:
            raise AssertionError(f"foreign-owner provisioning expected 200, got {foreign_provision.status_code}")
        _capture_created(foreign_created, foreign_provision.json())
        foreign_thread = _insert_foreign_channel_fixture(foreign_created)
        foreign_owner = foreign_session.post(
            BASE_URL + HISTORY_PATH,
            data={"channel_id": foreign_thread, "limit": "1"},
            timeout=15,
        )
        if foreign_owner.status_code != 200:
            raise AssertionError(f"foreign-owner history expected 200, got {foreign_owner.status_code}")
        foreign_denied = isolation_session.post(
            BASE_URL + HISTORY_PATH,
            data={"channel_id": foreign_thread, "limit": "1"},
            timeout=15,
        )
        if foreign_denied.status_code not in {401, 403}:
            raise AssertionError(f"foreign student expected 401/403, got {foreign_denied.status_code}")

        # Keep the same successful A session cookie. Expiring just its durable
        # row and cache entry makes Frappe itself turn that cookie into Guest.
        pre_expiry = isolation_session.post(BASE_URL + ENSURE_PATH, timeout=15)
        if pre_expiry.status_code != 200:
            raise AssertionError(f"pre-expiry session expected 200, got {pre_expiry.status_code}")
        sid = _remember_temporary_session(created, isolation_session.cookies.get("sid"))
        _expire_temporary_session(created, sid)
        expired = isolation_session.post(BASE_URL + ENSURE_PATH, timeout=15)
        if expired.status_code not in {401, 403}:
            raise AssertionError(f"expired session expected 401/403, got {expired.status_code}")
        _assert_expired_session_deleted(created, sid)

        _connect_site()
        after = _retrieval_result_count()
        activity_after = _activity_counts()
        _close_read_snapshot()
        if after != before:
            raise AssertionError("session proof must not create retrieval results")
        if activity_after != activity_before:
            raise AssertionError("session proof must not create jobs, retrieval results, or marked handoffs")
        print(
            "RAVEN_SESSION_AUTH_EVIDENCE="
            + json.dumps(
                {
                    "guest_status": guest.status_code,
                    "login_status": login.status_code,
                    "provision_status": provision.status_code,
                    "disabled_status": disabled.status_code,
                    "role_login_status": role_login.status_code,
                    "role_removed_status": role_removed.status_code,
                    "restored_status": restored.status_code,
                    "logout_status": logout.status_code,
                    "post_logout_status": post_logout.status_code,
                    "foreign_owner_status": foreign_owner.status_code,
                    "foreign_denied_status": foreign_denied.status_code,
                    "isolation_positive_status": isolation_positive.status_code,
                    "pre_expiry_status": pre_expiry.status_code,
                    "expired_status": expired.status_code,
                    "retrieval_results_unchanged": True,
                    "workflow_artifacts_unchanged": True,
                },
                sort_keys=True,
            )
        )
        return 0
    finally:
        session.close()
        foreign_session.close()
        isolation_session.close()
        primary_error = sys.exc_info()[0] is not None
        cleanup_error: Exception | None = None
        for candidate in (foreign_created, created):
            if candidate is None:
                continue
            try:
                _cleanup(candidate)
                _assert_cleanup(candidate)
            except Exception as exc:
                # Preserve the actual setup/authentication failure. A cleanup
                # problem is still raised when there was no primary error.
                cleanup_error = cleanup_error or exc
                # A failed candidate must not leave its transaction state for
                # the next marker account's independent cleanup attempt.
                _close_read_snapshot()
        if cleanup_error is not None and not primary_error:
            raise cleanup_error
        if cleanup_error is not None:
            print(
                "RAVEN_SESSION_AUTH_CLEANUP_FAILURE="
                + json.dumps({"cleanup_error_class": type(cleanup_error).__name__}, sort_keys=True),
                file=sys.stderr,
            )
        if created is not None and foreign_created is not None and cleanup_error is None:
            print(
                "RAVEN_SESSION_AUTH_CLEANUP="
                + json.dumps(
                    {
                        "exact_objects_remaining": 0,
                        "channel_memberships_remaining": 0,
                        "sessions_remaining": 0,
                    },
                    sort_keys=True,
                )
            )


def main() -> int:
    try:
        return _main()
    except Exception as exc:
        print("RAVEN_SESSION_AUTH_FAILURE=" + json.dumps(_safe_failure_marker(exc), sort_keys=True))
        raise


if __name__ == "__main__":
    raise SystemExit(main())
