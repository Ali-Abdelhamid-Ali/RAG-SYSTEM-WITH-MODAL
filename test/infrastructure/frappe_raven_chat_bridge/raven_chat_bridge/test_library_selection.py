"""One-use Raven batch selection behavior without a Frappe site."""

from __future__ import annotations

import importlib
import sys
import types
from datetime import timedelta
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"
_OWNER = "student@example.invalid"
_COURSE = "course/" + "a" * 64
_CLIENT_A = "00000000-0000-4000-8000-000000000001"
_CLIENT_B = "00000000-0000-4000-8000-000000000002"


class _DB:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str, str], object] = {}
        self.calls: list[tuple] = []

    def get_value(self, doctype, name, field, **kwargs):
        self.calls.append(("get", doctype, name, field, kwargs))
        return self.values.get((doctype, name, field))

    def set_value(self, doctype, name, field, value=None, **kwargs):
        self.calls.append(("set", doctype, name, field, value, kwargs))
        if isinstance(field, dict):
            for key, item in field.items():
                self.values[(doctype, name, key)] = item
        else:
            self.values[(doctype, name, field)] = value


def _selection(monkeypatch: pytest.MonkeyPatch):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {}
    frappe.ValidationError = ValueError
    frappe.PermissionError = PermissionError
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.db = _DB()
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    module = importlib.import_module("raven_chat_bridge.library_selection")
    monkeypatch.setattr(module, "require_library_selection_custom_fields", lambda: None)
    return module, frappe.db


def _source(*, client_id: str, token: str | None, name: str = "question", owner: str = _OWNER):
    return types.SimpleNamespace(
        name=name,
        owner=owner,
        channel_id="thread-1",
        message_batch_id=client_id,
        rag_library_selection_token=token,
        rag_library_selection_json=None,
    )


def test_two_tab_preparations_are_consumed_only_by_their_exact_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    module, db = _selection(monkeypatch)
    one = {"course_ref": _COURSE, "chapter_refs": ["chapter:one"], "private_resource_ids": []}
    two = {"course_ref": _COURSE, "chapter_refs": ["chapter:two"], "private_resource_ids": []}
    token_a = module._prepare(channel_id="thread-1", client_id=_CLIENT_A, owner=_OWNER, selection=one)
    token_b = module._prepare(channel_id="thread-1", client_id=_CLIENT_B, owner=_OWNER, selection=two)

    assert module.capture_library_selection_for_source(_source(client_id=_CLIENT_B, token=token_b, name="question-b")) == two
    assert module.capture_library_selection_for_source(_source(client_id=_CLIENT_A, token=token_a, name="question-a")) == one
    assert module.source_library_selection(_source(client_id=_CLIENT_A, token=None, name="question-a")) is None
    assert db.values[("Raven Message", "question-a", module.LIBRARY_SELECTION_MESSAGE_FIELD)] == module._encode_snapshot(one)
    assert db.values[("Raven Message", "question-b", module.LIBRARY_SELECTION_MESSAGE_FIELD)] == module._encode_snapshot(two)


def test_replayed_or_wrong_owner_token_is_rejected_instead_of_falling_back_to_plain_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    module, _db = _selection(monkeypatch)
    selection = {"course_ref": _COURSE, "chapter_refs": [], "private_resource_ids": []}
    token = module._prepare(channel_id="thread-1", client_id=_CLIENT_A, owner=_OWNER, selection=selection)

    with pytest.raises(PermissionError, match="not authorized"):
        module.capture_library_selection_for_source(_source(client_id=_CLIENT_A, token=token, owner="other@example.invalid"))
    assert module.capture_library_selection_for_source(_source(client_id=_CLIENT_A, token=token)) == selection
    with pytest.raises(ValueError, match="already used|unavailable"):
        module.capture_library_selection_for_source(_source(client_id=_CLIENT_A, token=token, name="replay"))


def test_expired_marked_token_fails_closed_while_unmarked_legacy_message_stays_plain(monkeypatch: pytest.MonkeyPatch) -> None:
    module, _db = _selection(monkeypatch)
    selection = {"course_ref": _COURSE, "chapter_refs": [], "private_resource_ids": []}
    token = module._prepare(channel_id="thread-1", client_id=_CLIENT_A, owner=_OWNER, selection=selection)
    entries = module._locked_entries("thread-1")
    entries[_CLIENT_A]["expires_at"] = module._timestamp(module._now() - timedelta(seconds=1))
    module._save_entries("thread-1", entries)

    with pytest.raises(ValueError, match="expired"):
        module.capture_library_selection_for_source(_source(client_id=_CLIENT_A, token=token))
    assert module.capture_library_selection_for_source(_source(client_id=_CLIENT_B, token=None)) is None


def test_client_prefilled_snapshot_or_later_mutation_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    module, _db = _selection(monkeypatch)
    forged = module._encode_snapshot({"course_ref": _COURSE, "chapter_refs": [], "private_resource_ids": []})
    with pytest.raises(PermissionError, match="server managed"):
        module.reject_untrusted_library_selection_snapshot(types.SimpleNamespace(rag_library_selection_json=forged))

    previous = types.SimpleNamespace(rag_library_selection_json=forged)
    changed = types.SimpleNamespace(
        rag_library_selection_json=module._encode_snapshot({"course_ref": _COURSE, "chapter_refs": ["chapter:later"], "private_resource_ids": []}),
        is_new=lambda: False,
        get_doc_before_save=lambda: previous,
    )
    with pytest.raises(PermissionError, match="immutable"):
        module.prevent_library_selection_snapshot_mutation(changed)


def test_accepted_course_binding_persists_for_refresh_and_blocks_another_course(monkeypatch: pytest.MonkeyPatch) -> None:
    module, db = _selection(monkeypatch)
    selection = {"course_ref": _COURSE, "chapter_refs": [], "private_resource_ids": []}
    module.bind_library_course_after_acceptance("thread-1", selection)
    assert module.bound_library_course("thread-1") == _COURSE

    other = {"course_ref": "course/" + "b" * 64, "chapter_refs": [], "private_resource_ids": []}
    with pytest.raises(ValueError, match="conflicts"):
        module.bind_library_course_after_acceptance("thread-1", other)
    assert db.values[("Raven Channel", "thread-1", module.LIBRARY_BOUND_COURSE_FIELD)] == _COURSE


def test_public_prepare_for_unbound_course_creates_a_token_consumed_by_the_selected_raven_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _db = _selection(monkeypatch)
    monkeypatch.setattr(module, "library_session_owner", lambda _channel: _OWNER)

    prepared = module.prepare_library_selection(
        "thread-1",
        _CLIENT_A,
        _COURSE,
        ["chapter:one"],
        [],
    )

    assert prepared["selection"] == {
        "course_ref": _COURSE,
        "chapter_refs": ["chapter:one"],
        "private_resource_ids": [],
    }
    assert module.capture_library_selection_for_source(
        _source(client_id=_CLIENT_A, token=prepared["selection_token"])
    ) == prepared["selection"]


def test_public_prepare_allows_the_channel_bound_course(monkeypatch: pytest.MonkeyPatch) -> None:
    module, db = _selection(monkeypatch)
    monkeypatch.setattr(module, "library_session_owner", lambda _channel: _OWNER)
    db.values[("Raven Channel", "thread-1", module.LIBRARY_BOUND_COURSE_FIELD)] = _COURSE

    prepared = module.prepare_library_selection("thread-1", _CLIENT_A, _COURSE, [], [])

    assert prepared["selection"]["course_ref"] == _COURSE


def test_public_prepare_rejects_a_course_that_conflicts_with_the_channel_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    module, db = _selection(monkeypatch)
    monkeypatch.setattr(module, "library_session_owner", lambda _channel: _OWNER)
    db.values[("Raven Channel", "thread-1", module.LIBRARY_BOUND_COURSE_FIELD)] = _COURSE

    with pytest.raises(ValueError, match="already bound to a different course"):
        module.prepare_library_selection("thread-1", _CLIENT_A, "course/" + "b" * 64, [], [])


def test_channel_token_and_course_fields_cannot_be_changed_by_a_document_update(monkeypatch: pytest.MonkeyPatch) -> None:
    module, _db = _selection(monkeypatch)
    previous = types.SimpleNamespace(
        rag_library_selection_tokens_json='{"old":true}',
        rag_library_bound_course_ref=_COURSE,
    )
    changed = types.SimpleNamespace(
        rag_library_selection_tokens_json='{"attacker":true}',
        rag_library_bound_course_ref=_COURSE,
        is_new=lambda: False,
        get_doc_before_save=lambda: previous,
    )
    with pytest.raises(PermissionError, match="server managed"):
        module.prevent_library_selection_channel_state_mutation(changed)

def test_malformed_pending_expiry_is_rejected_without_plain_chat_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    module, _db = _selection(monkeypatch)
    selection = {"course_ref": _COURSE, "chapter_refs": [], "private_resource_ids": []}
    token = module._prepare(channel_id="thread-1", client_id=_CLIENT_A, owner=_OWNER, selection=selection)
    entries = module._locked_entries("thread-1")
    entries[_CLIENT_A]["expires_at"] = 12
    module._save_entries("thread-1", entries)
    with pytest.raises(ValueError, match="state is invalid"):
        module.capture_library_selection_for_source(_source(client_id=_CLIENT_A, token=token))


def test_verified_parent_dm_is_limited_to_library_prepare_while_thread_auth_stays_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    module, _db = _selection(monkeypatch)
    import raven_chat_bridge.events as events

    module.frappe.session = types.SimpleNamespace(user=_OWNER)
    monkeypatch.setattr(events, "_session_owner_for_thread", lambda _channel: (_ for _ in ()).throw(PermissionError("thread only")))
    monkeypatch.setattr(events, "_student_and_bot", lambda _user: ("raven-user", types.SimpleNamespace(name="bot-a")))
    monkeypatch.setattr(events, "_has_current_channel_access", lambda *_args: True)
    monkeypatch.setattr(events, "_is_owned_parent_dm", lambda *_args: True)
    module.frappe.get_doc = lambda doctype, name: types.SimpleNamespace(name=name, is_direct_message=True)

    assert module.library_session_owner("parent-dm") == _OWNER


def test_multicourse_snapshots_are_batch_bound_and_reloadable(monkeypatch):
    module, db = _selection(monkeypatch)
    monkeypatch.setattr(module, "library_session_owner", lambda channel: _OWNER)
    courses = [{"course_ref": "course/" + letter * 64, "chapter_refs": ["chapter:" + letter], "private_resource_ids": []} for letter in "ba"]
    prepared = module.prepare_library_selection("thread-1", _CLIENT_A, courses=courses)
    source = _source(client_id=_CLIENT_A, token=prepared["selection_token"])
    selected = module.capture_library_selection_for_source(source)
    assert selected["courses"][0]["course_ref"] == _COURSE
    module.bind_library_course_after_acceptance("thread-1", selected)
    assert module.saved_library_selection("thread-1") == selected
    assert module.bound_library_course("thread-1") is None
    with pytest.raises(ValueError):
        module.prepare_library_selection("thread-1", _CLIENT_B, course_ref=_COURSE, courses=courses)
    with pytest.raises(ValueError):
        module._validate_selection({"courses": [courses[0], courses[0]]})
    for entries in ([], courses * 5):
        with pytest.raises(ValueError):
            module._validate_selection({"courses": entries})


def test_explicit_saved_preference_survives_older_acceptance(monkeypatch):
    module, db = _selection(monkeypatch)
    monkeypatch.setattr(module, "library_session_owner", lambda channel: _OWNER)
    old = {"courses": [{"course_ref": _COURSE, "chapter_refs": [], "private_resource_ids": []}]}
    new = [{"course_ref": "course/" + "b" * 64, "chapter_refs": [], "private_resource_ids": []}]
    module.save_library_selection("thread-1", new)
    module.bind_library_course_after_acceptance("thread-1", old)
    assert module.saved_library_selection("thread-1") == {"courses": new}


@pytest.mark.parametrize("count", [1, 8])
def test_multicourse_exact_supported_bounds(monkeypatch, count):
    module, db = _selection(monkeypatch)
    entries = [{"course_ref": "course/" + format(index, "064x"), "chapter_refs": [], "private_resource_ids": []} for index in range(count)]
    assert len(module._validate_selection({"courses": entries})["courses"]) == count
    if count == 8:
        with pytest.raises(ValueError):
            module._validate_selection({"courses": entries + [{**entries[0], "course_ref": "course/" + "f" * 64}]})


def test_saved_preference_cannot_cross_session_channel_access(monkeypatch):
    module, db = _selection(monkeypatch)
    def deny(channel):
        raise PermissionError("not owned")
    monkeypatch.setattr(module, "library_session_owner", deny)
    with pytest.raises(PermissionError):
        module.save_library_selection("other-student", [{"course_ref": _COURSE, "chapter_refs": [], "private_resource_ids": []}])
    assert db.calls == []
