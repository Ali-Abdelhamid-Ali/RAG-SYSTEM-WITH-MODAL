"""Private managed-assistant visibility; ordinary Raven users/chats stay native.

Public wrappers derive the actor from the session. Permission hooks also accept
Frappe's effective user for trusted native-read checks; that is not a public
owner claim. No helper provisions a bot, channel, or membership.
"""
from __future__ import annotations

import frappe

from . import pilot_scope
from .events import _student_and_bot, _is_owned_parent_dm

_BOT_FIELDS = ["name", "raven_user", "student_user"]


def _deny():
    raise frappe.PermissionError("Raven private assistant is not authorized")


def _actor(user=None):
    value = user if user is not None else getattr(getattr(frappe, "session", None), "user", None)
    if not isinstance(value, str) or not value:
        _deny()
    return value


def _operator(user):
    if user == "Administrator":
        return True
    rows = frappe.get_all("Has Role", filters={"parent": user, "parenttype": "User", "role": "System Manager"}, fields=["parent", "role"], limit=2)
    if not isinstance(rows, list):
        _deny()
    return any(row.get("parent") == user and row.get("role") == "System Manager" for row in rows)


def _bots(selectors=None):
    # Request-local metadata only: no instructions, files, messages or global cache.
    if selectors is not None:
        selectors = sorted({value for value in selectors if isinstance(value, str) and value})
        if not selectors:
            return {}, {}
        rows = []
        seen = set()
        for field in ("name", "raven_user"):
            found = frappe.get_all("Raven Bot", filters={field: ["in", selectors]}, fields=_BOT_FIELDS, limit_page_length=0)
            if not isinstance(found, list):
                _deny()
            for row in found:
                if row.get("name") not in seen:
                    rows.append(row)
                    seen.add(row.get("name"))
    else:
        rows = frappe.get_all("Raven Bot", fields=_BOT_FIELDS, limit_page_length=0)
    if not isinstance(rows, list):
        _deny()
    by_name, by_user = {}, {}
    for row in rows:
        name, identity, owner = (row.get(key) for key in _BOT_FIELDS)
        if not isinstance(name, str) or not name or (owner is not None and not isinstance(owner, str)) or (identity is not None and not isinstance(identity, str)):
            _deny()
        if name in by_name:
            _deny()
        by_name[name] = row
        if identity:
            if identity in by_user:
                _deny()
            by_user[identity] = row
    return by_name, by_user


def _owner(row):
    return row.get("student_user") if row else None


def _row_value(doc, field):
    return doc.get(field) if isinstance(doc, dict) else getattr(doc, field, None)


def _channel_owners(doc, mapping, known_users=None):
    by_name, by_user = mapping
    rows = []
    bot = _row_value(doc, "thread_bot")
    if bot:
        if not isinstance(bot, str) or bot not in by_name:
            _deny()
        rows.append(by_name[bot])
    if _row_value(doc, "is_direct_message"):
        identities = [_row_value(doc, key) for key in ("dm_user_1", "dm_user_2")]
        if any(value is not None and not isinstance(value, str) for value in identities):
            _deny()
        unknown = {value for value in identities if value and value not in by_user and value not in by_name}
        if unknown and known_users is None:
            found = frappe.get_all("Raven User", filters={"name": ["in", sorted(unknown)]}, fields=["name", "type", "bot"], limit_page_length=0)
            known_users = {row["name"]: row for row in found if row.get("name") in unknown}
        for identity in identities:
            if identity in by_user:
                rows.append(by_user[identity])
            elif identity in by_name:
                rows.append(by_name[identity])
            elif identity:
                record = (known_users or {}).get(identity)
                if not record or record.get("type") != "User":
                    # A missing/new/deleted bot identity cannot silently become ordinary.
                    _deny()
    return {owner for row in rows if (owner := _owner(row))}


def _check_owners(owners, user):
    if owners and owners != {user}:
        _deny()


def _alias(user_id, mapping):
    """Classify raw User.user/Bot.name and Raven User.name without rewriting it."""
    if not isinstance(user_id, str) or not user_id:
        _deny()
    by_name, by_user = mapping
    owners, resolved = set(), set()
    for row in (by_name.get(user_id), by_user.get(user_id)):
        if row:
            if _owner(row):
                owners.add(_owner(row))
            if row.get("raven_user"):
                resolved.add(row["raven_user"])
    fields = ["name", "user", "bot", "type", "enabled"]
    for field in ("name", "user", "bot"):
        rows = frappe.get_all("Raven User", filters={field: user_id}, fields=fields, limit=2)
        if not isinstance(rows, list):
            _deny()
        for row in rows:
            if row.get(field) != user_id or not isinstance(row.get("name"), str):
                _deny()
            resolved.add(row["name"])
            bot_name = row.get("bot")
            if bot_name:
                if not isinstance(bot_name, str) or bot_name not in by_name:
                    _deny()
                if _owner(by_name[bot_name]):
                    owners.add(_owner(by_name[bot_name]))
    if len(resolved) > 1:
        _deny()
    return owners, next(iter(resolved), None)


@frappe.whitelist()
def get_user_list():
    from raven.api.raven_users import get_list as native
    user = _actor()
    if _operator(user):
        return native()
    rows = native()
    _, by_user = _bots()
    if not isinstance(rows, list):
        _deny()
    if any(row.get("type") == "Bot" and row.get("name") not in by_user for row in rows):
        _deny()
    return [dict(row) for row in rows if not _owner(by_user.get(row.get("name"))) or _owner(by_user.get(row.get("name"))) == user]


def _filter_channels(rows, user, mapping):
    if not isinstance(rows, list):
        _deny()
    names = [row.get("name") for row in rows]
    if any(not isinstance(name, str) or not name for name in names):
        _deny()
    metadata = frappe.get_all("Raven Channel", filters={"name": ["in", names]}, fields=["name", "is_direct_message", "thread_bot", "dm_user_1", "dm_user_2"], limit_page_length=0) if names else []
    by_name = {row["name"]: row for row in metadata if row.get("name") in names}
    if set(by_name) != set(names):
        _deny()
    identities = {row.get(field) for row in metadata if row.get("is_direct_message") for field in ("dm_user_1", "dm_user_2") if isinstance(row.get(field), str) and row.get(field) not in mapping[0] and row.get(field) not in mapping[1]}
    found = frappe.get_all("Raven User", filters={"name": ["in", sorted(identities)]}, fields=["name", "type", "bot"], limit_page_length=0) if identities else []
    known_users = {row["name"]: row for row in found if row.get("name") in identities}
    return [dict(row) for row in rows if not (owners := _channel_owners(by_name[row["name"]], mapping, known_users)) or owners == {user}]


@frappe.whitelist()
def get_all_channels(hide_archived: bool | str = True):
    from raven.api.raven_channel import get_all_channels as native
    user = _actor()
    if _operator(user):
        return native(hide_archived=hide_archived)
    result = native(hide_archived=hide_archived)
    mapping = _bots()
    if not isinstance(result, dict) or set(result) != {"channels", "dm_channels"}:
        _deny()
    return {**result, "channels": _filter_channels(result["channels"], user, mapping), "dm_channels": _filter_channels(result["dm_channels"], user, mapping)}


@frappe.whitelist()
def get_channels(hide_archived: bool | str = False):
    from raven.api.raven_channel import get_channels as native
    user = _actor()
    if _operator(user):
        return native(hide_archived=hide_archived)
    result = native(hide_archived=hide_archived)
    return _filter_channels(result, user, _bots())


@frappe.whitelist(methods=["POST"])
def create_direct_message_channel(user_id: str):
    from raven.api.raven_channel import create_direct_message_channel as native
    user = _actor()
    owners = set()
    if not _operator(user):
        owners, _resolved = _alias(user_id, _bots({user_id}))
        _check_owners(owners, user)
        if owners:
            pilot_scope.require_identity(user, bootstrap=True)
    result = native(user_id=user_id)
    if owners and pilot_scope.enabled() and pilot_scope.scope()["phase"] == "bound":
        pilot_scope.require_channel(user, result)
    return result


def managed_document_permission(doc, ptype=None, user=None, **kwargs):
    """True continues native role/controller checks; foreign raises before shares.

    G2 must verify this hook runs first: an earlier false native hook can stop
    Frappe's hook loop before our exception and reach its share fallback.
    """
    actor = _actor(user)
    if _operator(actor):
        return True
    doctype, name = _row_value(doc, "doctype"), _row_value(doc, "name")
    rows = []
    if doctype == "Raven Channel" and isinstance(name, str) and name:
        rows = frappe.get_all("Raven Channel", filters={"name": name}, fields=["name", "is_direct_message", "thread_bot", "dm_user_1", "dm_user_2"], limit=2)
        if any(row.get("name") != name for row in rows):
            _deny()
    selectors = {name, _row_value(doc, "bot")}
    for record in [doc, *rows]:
        selectors.update(_row_value(record, field) for field in ("thread_bot", "dm_user_1", "dm_user_2"))
    mapping = _bots(selectors)
    if doctype == "Raven User":
        _check_owners({_owner(mapping[1].get(name))} - {None, ""}, actor)
    elif doctype == "Raven Bot":
        _check_owners({_owner(mapping[0].get(name))} - {None, ""}, actor)
    elif doctype == "Raven Channel":
        for record in [doc, *rows]:
            _check_owners(_channel_owners(record, mapping), actor)
    return True


def user_query_conditions(user=None):
    actor = _actor(user)
    if _operator(actor):
        return ""
    quoted = frappe.db.escape(actor)
    return f"NOT EXISTS (SELECT 1 FROM `tabRaven Bot` rb WHERE rb.raven_user = `tabRaven User`.name AND COALESCE(rb.student_user, '') <> '' AND BINARY rb.student_user <> BINARY {quoted})"


def bot_query_conditions(user=None):
    actor = _actor(user)
    if _operator(actor):
        return ""
    quoted = frappe.db.escape(actor)
    return f"(COALESCE(`tabRaven Bot`.student_user, '') = '' OR BINARY `tabRaven Bot`.student_user = BINARY {quoted})"


def channel_query_conditions(user=None):
    actor = _actor(user)
    if _operator(actor):
        return ""
    quoted = frappe.db.escape(actor)
    return f"NOT EXISTS (SELECT 1 FROM `tabRaven Bot` rb WHERE COALESCE(rb.student_user, '') <> '' AND BINARY rb.student_user <> BINARY {quoted} AND (rb.name = `tabRaven Channel`.thread_bot OR (`tabRaven Channel`.is_direct_message = 1 AND (rb.raven_user = `tabRaven Channel`.dm_user_1 OR rb.raven_user = `tabRaven Channel`.dm_user_2))))"


def validate_private_assistant_channel(doc, method=None):
    user = _actor()
    if _operator(user):
        return
    mapping = _bots()
    owners = _channel_owners(doc, mapping)
    participants = []
    if _row_value(doc, "is_direct_message"):
        participants = [_row_value(doc, key) for key in ("dm_user_1", "dm_user_2")]
        if not all(isinstance(value, str) and value for value in participants):
            raw = _row_value(doc, "channel_name")
            participants = raw.split(" _ ") if isinstance(raw, str) else []
        for participant in participants:
            if isinstance(participant, str) and participant:
                owners.update(_alias(participant, mapping)[0])
    _check_owners(owners, user)
    if not owners:
        return
    pilot_scope.require_identity(user, bootstrap=bool(_row_value(doc, "is_direct_message")))
    pair = _student_and_bot(user)
    if pair is None:
        _deny()
    raven_user, bot = pair
    if _row_value(doc, "is_direct_message"):
        if len(participants) != 2:
            _deny()
        resolved = [_alias(value, mapping)[1] for value in participants]
        if set(resolved) != {raven_user, bot.raven_user}:
            _deny()
        if pilot_scope.enabled() and pilot_scope.scope()["phase"] == "bound":
            pilot_scope.require_channel(user, _row_value(doc, "name"))
    else:
        if not (_row_value(doc, "is_thread") and _row_value(doc, "is_ai_thread") and _row_value(doc, "is_dm_thread") and _row_value(doc, "thread_bot") == bot.name):
            _deny()
        root = _row_value(doc, "channel_name")
        rows = frappe.get_all("Raven Message", filters={"name": root}, fields=["name", "owner", "channel_id"], limit=2)
        if len(rows) != 1 or rows[0].get("name") != root or rows[0].get("owner") != user:
            _deny()
        parent = frappe.get_doc("Raven Channel", rows[0].get("channel_id"))
        if not _is_owned_parent_dm(parent, raven_user, bot):
            _deny()
        pilot_scope.require_channel(user, parent.name)
