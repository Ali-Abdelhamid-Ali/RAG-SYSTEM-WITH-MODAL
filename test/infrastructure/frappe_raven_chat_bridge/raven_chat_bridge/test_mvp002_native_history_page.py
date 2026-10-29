"""Actual native history endpoint with signed requests and native ownership checks.

Only Frappe's storage/session adapters, the signature configuration, and Redis
replay persistence are in-memory doubles. The endpoint, callback guard, RFC
verifier, thread/student/bot ownership, cursor, source proof and payload run.
No bench, socket, university data or database is used.
"""
from datetime import datetime, timedelta
from html import unescape
import importlib
import json
from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[4]
OWNER = "student@example.invalid"
SITE = "raven.localhost"
PATH = "/api/method/raven_chat_bridge.native_reader.native_history_page"
BASE = datetime(2026, 10, 20, 12, 0, 0)


@pytest.fixture
def history(monkeypatch):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = ModuleType("frappe")
    frappe.conf = {"raven_chat_bridge_enabled": True, "raven_service_auth_mode": "signed",
                   "raven_chat_bridge_student_roles": ["Student"], "raven_chat_bridge_timezone": "Africa/Cairo"}
    frappe.local = SimpleNamespace(site=SITE, response={})
    frappe.session = SimpleNamespace(user="Guest")
    frappe.whitelist = lambda **kwargs: lambda fn: fn
    frappe.PermissionError, frappe.ValidationError = PermissionError, ValueError
    frappe.utils = SimpleNamespace(strip_html_tags=lambda value: unescape(re.sub(r"<[^>]*>", "", value)))
    frappe.has_permission = lambda doctype, permission, name, user: user == OWNER and name == "parent"
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(ROOT / "bridge"))
    reader = importlib.import_module("raven_chat_bridge.native_reader")
    events = importlib.import_module("raven_chat_bridge.events")
    auth = importlib.import_module("raven_chat_bridge.service_auth")
    bot = SimpleNamespace(name="student-bot", student_user=OWNER, raven_user="bot-user", model_provider="Local LLM", is_ai_bot=True)
    channels = {
        "thread": SimpleNamespace(name="thread", is_thread=True, is_ai_thread=True, is_dm_thread=True,
            thread_bot=bot.name, channel_name="root", creation=BASE, last_message_timestamp=BASE + timedelta(minutes=4)),
        "parent": SimpleNamespace(name="parent", is_thread=False, is_direct_message=True,
            dm_user_1="student-raven", dm_user_2="bot-user"),
        "foreign": SimpleNamespace(name="foreign", is_thread=True, is_ai_thread=True, is_dm_thread=True,
            thread_bot="foreign-bot", channel_name="foreign-root", creation=BASE),
    }
    def message(name, channel="thread", minute=1, assistant=False, revision=1, kind="Text"):
        return SimpleNamespace(name=name, channel_id=channel, owner="service-bot" if assistant else OWNER,
            is_bot_message=assistant, bot="bot-user" if assistant else None, text=f"<p>{name} text</p>",
            message_type=kind, creation=BASE + timedelta(minutes=minute), rag_chat_source_revision=revision)
    messages = {row.name: row for row in [message("root", "parent", 0, revision=0),
        message("a", minute=1, revision=2), message("b", minute=2, assistant=True, revision=3),
        message("c", minute=2, revision=2_147_483_647), message("image", minute=3, kind="Image")]}
    state = SimpleNamespace(reader=reader, frappe=frappe, messages=messages, channels=channels,
                            bot=bot, sql_calls=[], reads=[], member=True, after_select=None)
    def get_doc(doctype, name):
        state.reads.append((doctype, name))
        if doctype == "Raven Bot":
            assert name == bot.name
            return bot
        return (channels if doctype == "Raven Channel" else messages)[name]
    def get_value(doctype, key, field, **kwargs):
        if doctype == "User": return 1 if key == OWNER else 0
        if doctype == "Raven Message": return messages[key].channel_id
        if doctype == "Raven Bot": return bot.name if key == {"student_user": OWNER} else None
        assert doctype == "Raven User"
        if isinstance(key, dict): return "student-raven" if key.get("user") == OWNER else None
        return {"type": "Bot", "bot": bot.name, "enabled": 1} if key == "bot-user" else None
    def exists(doctype, filters):
        if doctype == "Student": return filters == {"user": OWNER}
        assert doctype == "Raven Channel Member"
        return state.member and filters == {"channel_id": "parent", "user_id": "student-raven"}
    def get_all(doctype, **kwargs):
        assert doctype == "Has Role"
        return ["Student"] if kwargs["filters"]["parent"] == OWNER else []
    def sql(query, values, as_dict):
        assert as_dict and "ORDER BY creation DESC, name DESC" in query
        assert "message_type IS NULL OR LOWER(message_type) = 'text'" in query
        state.sql_calls.append((query, values))
        rows = [row for row in messages.values() if row.channel_id == values[0] and row.message_type.casefold() == "text"]
        if len(values) == 5:
            assert "name < %s" in query and values[1] == values[2]
            rows = [row for row in rows if (row.creation, row.name) < (values[1], values[3])]
        rows = sorted(rows, key=lambda row: (row.creation, row.name), reverse=True)[:values[-1]]
        result = [dict(vars(row)) for row in rows]
        if state.after_select is not None: state.after_select()
        return result
    frappe.get_doc = get_doc
    frappe.db = SimpleNamespace(get_value=get_value, exists=exists, get_all=get_all, sql=sql)
    core = auth._core()
    key = core.ServiceKey("history-native-read", core.ServicePurpose.NATIVE_READ, SITE, b"h" * 32)
    settings = core.ServiceAuthSettings(mode="signed", environment="isolated", authority=SITE, keys=(key,),
        replay_redis_url="redis://replay-double/0", allow_insecure_same_host_http=True)
    monkeypatch.setattr(auth, "_configuration", lambda: SimpleNamespace(bridge_authority=SITE, read_keyring_file="read-double", result_keyring_file="result-double"))
    monkeypatch.setattr(auth, "_settings", lambda *args: settings)
    class Replay:
        def __init__(self): self.seen = set()
        async def consume(self, *, key, ttl_seconds):
            if key in self.seen: return False
            self.seen.add(key)
            return True
        async def close(self): pass
    replay = Replay()
    monkeypatch.setattr(core.RedisReplayStore, "from_url", lambda *args, **kwargs: replay)
    def call(*, signed_owner=None, signed_channel=None, signed_path=None, tamper=False, method_name="native_history_page", **kwargs):
        payload = {"owner_user_id": OWNER, "channel_id": "thread", **kwargs}
        path = "/api/method/raven_chat_bridge.native_reader." + method_name
        body = json.dumps(payload, separators=(",", ":")).encode()
        headers = core.sign_service_request(settings=settings, purpose=core.ServicePurpose.NATIVE_READ, site=SITE,
            method="POST", transport_url="http://" + SITE + (signed_path or path), body=body,
            owner_user_id=signed_owner or payload["owner_user_id"], channel_id=signed_channel or payload["channel_id"])
        headers["Host"] = SITE  # HTTP transport supplies this authority header.
        if tamper: body += b" "
        frappe.request = SimpleNamespace(method="POST", headers=headers, is_secure=False,
            path=path, query_string=b"", get_data=lambda cache=True: body)
        return getattr(reader, method_name)(**payload)
    state.call = call
    return state


def test_native_history_page_success_and_keyset_next_page_include_root_once(history):
    first = history.call(limit=2)
    assert [row["message_id"] for row in first["sources"]] == ["c", "b"] and first["has_more"] is True
    assert [row["source_revision"] for row in first["sources"]] == [2_147_483_647, 3]
    assert first["sources"][1]["role"] == "assistant"
    assert first["sources"][1]["owner_user_id"] == OWNER
    cursor = first["sources"][-1]
    second = history.call(limit=2, before_timestamp=cursor["message_created_at"], before_message_id=cursor["message_id"])
    assert [row["message_id"] for row in second["sources"]] == ["a", "root"] and second["has_more"] is False
    assert second["sources"][-1]["message_channel_id"] == "parent"
    assert second["sources"][-1]["conversation_channel_id"] == "thread"
    assert second["sources"][-1]["source_revision"] == 0
    assert all(row["content_type"] == "plain" and row["source_title"] is None for row in first["sources"] + second["sources"])
    # Cursor transport is UTC; the SQL keyset receives the native Cairo naive domain.
    assert history.sql_calls[-1][1] == ("thread", BASE + timedelta(minutes=2), BASE + timedelta(minutes=2), "b", 3)
    last = second["sources"][-1]
    assert history.call(before_timestamp=last["message_created_at"], before_message_id=last["message_id"])["sources"] == []


@pytest.mark.parametrize("cursor", [
    {"before_timestamp": "2026-10-20T10:00:00Z"}, {"before_message_id": "b"},
    {"before_timestamp": "invalid", "before_message_id": "b"},
    {"before_timestamp": "2026-10-20T10:00:00", "before_message_id": "b"},
    {"before_timestamp": "2026-10-20T10:00:00Z", "before_message_id": ""},
])
def test_native_history_page_rejects_unpaired_naive_or_malformed_cursor_before_sql(history, cursor):
    with pytest.raises(ValueError): history.call(**cursor)
    assert history.sql_calls == []


@pytest.mark.parametrize("kwargs", [{"signed_owner": "other"}, {"signed_channel": "other"}, {"tamper": True}, {"signed_path": "/api/method/raven_chat_bridge.native_reader.resolve_native_source"}])
def test_native_history_page_rejects_mismatched_signed_claims_or_digest_before_native_reads(history, kwargs):
    with pytest.raises(PermissionError): history.call(**kwargs)
    assert history.reads == [] and history.sql_calls == []


@pytest.mark.parametrize("kwargs", [{"owner_user_id": "other"}, {"channel_id": "foreign"}])
def test_native_history_page_rejects_cross_owner_or_foreign_thread_before_text_sql(history, kwargs):
    with pytest.raises(PermissionError): history.call(**kwargs)
    assert history.sql_calls == []


def test_native_history_page_revoked_membership_is_denied_despite_cached_permission(history):
    history.member = False
    with pytest.raises(PermissionError): history.call()
    assert history.sql_calls == []


@pytest.mark.parametrize("change", ["owner", "channel", "nonroot_parent_channel", "assistant_bot", "role", "revision_negative", "revision_bool", "revision_overflow"])
def test_native_history_page_reproves_each_current_source_and_refuses_whole_page(history, change):
    def mutate():
        row = history.messages["c"]
        if change == "owner": row.owner = "another"
        elif change == "channel": row.channel_id = "foreign"
        elif change == "nonroot_parent_channel": row.channel_id = "parent"
        elif change == "assistant_bot":
            row.is_bot_message = True
            row.bot = "foreign-bot"
        elif change == "role": row.is_bot_message = True
        elif change == "revision_negative": row.rag_chat_source_revision = -1
        elif change == "revision_bool": row.rag_chat_source_revision = True
        else: row.rag_chat_source_revision = 2_147_483_648
    history.after_select = mutate
    with pytest.raises((PermissionError, ValueError)): history.call(limit=2)
    assert len(history.sql_calls) == 1


def test_native_history_page_replay_is_refused_before_another_storage_read(history):
    history.call(limit=2)
    history.reads.clear()
    before = len(history.sql_calls)
    with pytest.raises(PermissionError):
        history.reader.native_history_page(owner_user_id=OWNER, channel_id="thread", limit=2)
    assert history.reads == [] and len(history.sql_calls) == before


@pytest.mark.parametrize("limit", [0, 101, "invalid"])
def test_native_history_page_rejects_an_invalid_page_bound_before_sql(history, limit):
    with pytest.raises(ValueError): history.call(limit=limit)
    assert history.sql_calls == []


def test_native_history_page_rejects_unowned_parent_root_even_when_it_is_not_a_thread_row(history):
    history.messages["root"].owner = "another"
    with pytest.raises(PermissionError): history.call(limit=30)
    assert len(history.sql_calls) == 1


def test_native_history_page_refuses_noncanonical_assistant_rich_content(history):
    history.messages["b"].text = "<h1>Untrusted rich assistant content</h1>"
    with pytest.raises(ValueError, match="plain text"): history.call(limit=30)
