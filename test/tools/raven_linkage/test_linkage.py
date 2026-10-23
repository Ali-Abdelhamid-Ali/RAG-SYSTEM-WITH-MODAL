"""Commissioning safety, drift, isolation and redaction using synthetic REST data."""

from __future__ import annotations

import hashlib
import hmac
import json
from copy import deepcopy
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from tools.raven_linkage.cli import main
from tools.raven_linkage.client import MAX_BYTES, Client, LinkageError, NoRedirect, RestError, load_token, read_json, resource
from tools.raven_linkage.core import STATUS_METHOD, apply, collect, creation_policy, is_reference_card, plan, snapshot, terminal_card_valid, verify_config, verify_students
from tools.raven_linkage.fixtures import FixtureClient

FIXTURES = Path(__file__).with_name("fixtures")
BOT = "University Study Assistant"
CARD_A = 'bd72e74b12f5bed1fba1f07c3cdcf4cb18f40bc0f8f24300602fee9cb4238ac6'
CARD_B = 'e1e7eb5bf92a6dbc69f006104d7ffe84a1ebdc72c9d76ba5f3bc2bab5ea9595b'


@pytest.fixture
def fixture():
    return read_json(FIXTURES / "a0.json")


@pytest.fixture
def api(fixture):
    return FixtureClient(fixture)


def test_compliant_state_and_unlinked_deferred_function_are_noop(api):
    state = collect(api, BOT)
    assert plan(state, BOT) == ([], [])
    assert verify_config(state, BOT, api.method(STATUS_METHOD)) == []
    assert apply(api, BOT)["applied"] == 0
    assert api.writes == []
    assert len(api.documents["Raven AI Function"]) == 1  # never bind/create/delete B′


def test_apply_disables_native_before_creating_one_bot_and_is_repeatable(api):
    api.documents["Raven Bot"] = []
    api.documents["Raven Settings"][0].update(enable_openai_services=1, api_key="SYNTHETIC-SECRET")
    result = apply(api, BOT)
    assert result["applied"] == 2
    assert api.writes[0][0:3] == ("update", "Raven Settings", "Raven Settings")
    assert api.writes[1][0:2] == ("create", "Raven Bot")
    assert api.documents["Raven Settings"][0]["api_key"] == ""
    assert api.documents["Raven Bot"][0]["is_ai_bot"] == 0
    assert api.documents["Raven Bot"][0]["bot_functions"] == []
    assert apply(api, BOT)["applied"] == 0
    assert len(api.writes) == 2


@pytest.mark.parametrize("field,value", [
    ("is_ai_bot", 1), ("enable_file_search", 1), ("enable_code_interpreter", 1),
    ("allow_bot_to_write_documents", 1), ("use_google_document_parser", 1),
    ("model_provider", "OpenAI"), ("bot_functions", [{"function": "unlinked-context-function"}]),
])
def test_dangerous_bot_flags_are_corrected(api, field, value):
    api.documents["Raven Bot"][0][field] = value
    assert apply(api, BOT)["applied"] == 1
    assert plan(collect(api, BOT), BOT) == ([], [])


@pytest.mark.parametrize("legacy", [True, False])
def test_duplicate_or_per_student_bots_block_before_any_mutation(api, legacy):
    row = deepcopy(api.documents["Raven Bot"][0])
    row["name"] = "legacy-student-assistant"
    if legacy:
        row.update(bot_name="student@example.invalid assistant", student_user="student@example.invalid")
    api.documents["Raven Bot"].append(row)
    api.documents["Raven Settings"][0]["enable_openai_services"] = 1
    with pytest.raises(LinkageError, match="apply_blocked"):
        apply(api, BOT)
    assert api.writes == []


def test_unrelated_bot_not_edited(api):
    api.documents["Raven Bot"].append({"name": "other-bot", "bot_name": "University staff bot", "is_ai_bot": 1})
    assert apply(api, BOT)["applied"] == 0


def test_actual_openai_password_field_discovered_from_metadata(api):
    metadata = api.documents["DocType"][0]
    next(field for field in metadata["fields"] if field["fieldname"] == "api_key")["fieldname"] = "openai_api_key"
    settings = api.documents["Raven Settings"][0]
    del settings["api_key"]
    settings["openai_api_key"] = "********"
    assert apply(api, BOT)["applied"] == 1
    assert settings["openai_api_key"] == ""


@pytest.mark.parametrize("doctype,field", [("Raven Settings", "api_key"), ("Raven Settings", "enable_ai_integration"), ("Raven Bot", "is_ai_bot")])
def test_unknown_schema_blocks_mutation(api, doctype, field):
    meta = next(row for row in api.documents["DocType"] if row["name"] == doctype)
    meta["fields"] = [row for row in meta["fields"] if row["fieldname"] != field]
    with pytest.raises(LinkageError):
        apply(api, BOT)
    assert api.writes == []


def test_partial_write_failure_does_not_print_remote_data_and_rerun_recovers(api, monkeypatch):
    api.documents["Raven Bot"] = []
    api.documents["Raven Settings"][0]["enable_openai_services"] = 1
    original = api.create
    monkeypatch.setattr(api, "create", lambda *args: (_ for _ in ()).throw(RestError(503)))
    with pytest.raises(RestError):
        apply(api, BOT)
    assert api.documents["Raven Settings"][0]["enable_openai_services"] == 0
    monkeypatch.setattr(api, "create", original)
    assert apply(api, BOT)["applied"] == 1


def test_readback_drift_is_not_reported_as_success(api, monkeypatch):
    api.documents["Raven Bot"][0]["is_ai_bot"] = 1
    monkeypatch.setattr(api, "update", lambda *args: None)
    with pytest.raises(LinkageError, match="readback_drift"):
        apply(api, BOT)


def test_snapshot_and_diff_do_not_disclose_secrets_pii_or_content(api):
    canary = "SYNTHETIC-private-canary"
    api.documents["Raven Settings"][0].update(api_key=canary, local_llm_api_url="https://" + canary)
    api.documents["Raven Bot"][0].update(instruction=canary, bot_functions=[{"params": canary}])
    api.documents["Raven Channel"][0].update(channel_name=canary, dm_user_1=canary)
    api.documents["Raven AI Function"][0]["params"] = canary
    state = collect(api, BOT)
    output = json.dumps(snapshot(state, BOT)) + json.dumps([change.safe() for change in plan(state, BOT)[0]])
    assert canary not in output and "student-a@example.invalid" not in output and "raven_tools" not in output
    assert '"api_key": true' in output
    assert len(snapshot(state, BOT)["channels"]) == 2


@pytest.mark.parametrize("field,value", [("native_dispatch_blocked", False), ("schema_version", True), ("public_entry_enabled", True),
    ("fallback_enabled", True), ("control_queue", "default"), ("files_queue", "long"), ("vault_mode", False), ("service_bot_names", [])])
def test_runtime_unsafe_or_missing_evidence_refused(api, field, value):
    status = api.method(STATUS_METHOD)
    status[field] = value
    assert verify_config(collect(api, BOT), BOT, status)
    del status[field]
    assert verify_config(collect(api, BOT), BOT, status)


@pytest.mark.parametrize("hook,value,expected", [
    ("after_request", ["raven_chat_bridge.lms_entry.inject_lms_assistant_button"], "legacy_hook_after_request"),
    ("override_whitelisted_methods", {"raven.api.raven_channel.get_all_channels": ["other_app.override"]}, "legacy_channel_override"),
    ("extend_doctype_class", {"Raven Message": ["other_app.MessageWrapper"]}, "legacy_message_class_wrapper"),
    ("override_doctype_class", {"Raven Message": "raven_chat_bridge.overrides.BridgeRavenMessage"}, "legacy_message_class_wrapper"),
])
def test_removed_paths_have_explicit_refusal_checks(api, hook, value, expected):
    status = api.method(STATUS_METHOD)
    status["effective_hooks"][hook] = value
    assert expected in verify_config(collect(api, BOT), BOT, status)


def test_missing_hook_inventory_is_not_empty_inventory(api):
    status = api.method(STATUS_METHOD)
    status["effective_hooks"] = {}
    assert "effective_hooks_evidence_missing" in verify_config(collect(api, BOT), BOT, status)


class StudentClient:
    def __init__(self, admin, user, channel, leak=False, deny_status=403):
        self.admin, self.user, self.channel = admin, user, channel
        self.leak, self.deny_status = leak, deny_status

    def method(self, method):
        assert method == "frappe.auth.get_logged_user"
        return self.user

    def get(self, doctype, name):
        row = self.admin.get(doctype, name)
        bound = row["name"] if doctype == "Raven Channel" else row["channel_id"]
        if bound != self.channel and not self.leak:
            raise RestError(self.deny_status)
        return row

    def list(self, doctype, *, filters, **kwargs):
        rows = self.admin.list(doctype, filters=filters, **kwargs)
        if self.leak:
            return rows
        return [row for row in rows if self.admin.get(doctype, row["name"]).get("channel_id", row["name"]) == self.channel]


def students(api, **kwargs):
    return [StudentClient(api, f"student-{key}@example.invalid", f"dm-{key}", **kwargs) for key in "ab"]


def verify_pair(api, clients=None):
    samples = read_json(FIXTURES / "samples.json")
    return verify_students(api, clients or students(api), samples["students"], api.documents["Raven Bot"][0], samples["student_roles"])


def test_two_students_own_access_cross_denial_and_vault_card(api):
    assert verify_pair(api) == []
    assert api.writes == []


@pytest.mark.parametrize("owner", ["a", "b"])
@pytest.mark.parametrize("visible_users", [
    [], ["service-bot"], ["outsider"], ["raven-a", "raven-b"],
    ["{owner}", "{owner}"], ["{owner}", "service-bot"],
    ["{owner}", "outsider"], [None],
])
def test_owner_member_projection_refuses_missing_foreign_duplicate_and_bot_rows(api, owner, visible_users):
    channel = "dm-" + owner
    rows = api.documents["Raven Channel Member"]
    rows[:] = [row for row in rows if row["channel_id"] != channel]
    rows.extend({"name": f"visible-{index}", "channel_id": channel,
                 "user_id": user.replace("{owner}", "raven-" + owner) if user else None}
                for index, user in enumerate(visible_users))
    label = "student_1" if owner == "a" else "student_2"
    assert verify_pair(api) == [label + "_dm_members"]


@pytest.mark.parametrize("field,value", [
    ("is_direct_message", 0), ("is_direct_message", None),
    ("is_thread", 1), ("is_thread", None),
    ("dm_user_1", "raven-b"), ("dm_user_2", "outsider"),
])
def test_single_owner_member_row_does_not_prove_private_service_bot_dm(api, field, value):
    api.documents["Raven Channel"][0][field] = value
    assert verify_pair(api) == ["student_1_dm_pair"]


def test_single_owner_member_row_still_requires_service_bot_message(api):
    samples = read_json(FIXTURES / "samples.json")
    samples["students"][0].pop("bot_message")
    api.documents["Raven Message"] = [row for row in api.documents["Raven Message"] if row["name"] != CARD_A]
    assert verify_students(api, students(api), samples["students"], api.documents["Raven Bot"][0],
                           samples["student_roles"]) == ["student_1_bot_message_missing"]


def test_system_manager_operator_never_needs_generic_student_message_access(api, monkeypatch):
    # Students retain their own scoped REST clients. Configuration operators
    # must not need Raven Admin, DM membership or a bypass of the bridge ACL.
    clients = students(deepcopy(api))
    original_get, original_list = api.get, api.list
    def get(doctype, name):
        if doctype == 'Raven Message':
            raise RestError(403)
        return original_get(doctype, name)
    def listing(doctype, **kwargs):
        if doctype == 'Raven Message':
            raise RestError(403)
        if doctype == 'Raven Channel Member':
            return []  # Production intentionally hides operator member rows.
        return original_list(doctype, **kwargs)
    monkeypatch.setattr(api, 'get', get)
    monkeypatch.setattr(api, 'list', listing)
    assert verify_pair(api, clients) == []


def record_refusal(row):
    row['text'] = 'المساعد غير متاح حاليًا'
    row['content'] = row['text']
    metadata = row['assistant_creation_metadata']
    metadata['answer_mode'] = 'refusal'
    metadata['flags']['assistant_generation_enabled'] = False
    metadata['text_digest'] = hashlib.sha256(row['text'].encode()).hexdigest()


@pytest.mark.parametrize('generation_enabled', [False, True])
def test_historical_refusal_uses_creation_flags_even_when_generation_now_enabled(api, generation_enabled):
    samples = read_json(FIXTURES / 'samples.json')
    for row in api.documents['Raven Message']:
        if row.get('is_bot_message'):
            record_refusal(row)
    failures = verify_students(api, students(api), samples['students'], api.documents['Raven Bot'][0], samples['student_roles'],
        generation_enabled=generation_enabled)
    assert failures == []


def test_explicit_card_id_uses_owner_get_when_filtered_bot_list_is_empty(api, monkeypatch):
    clients = students(api)
    for client in clients:
        original = client.list
        monkeypatch.setattr(client, 'list', lambda doctype, *, filters, _list=original, **kw:
            [] if filters.get('is_bot_message') else _list(doctype, filters=filters, **kw))
    assert verify_pair(api, clients) == []


@pytest.mark.parametrize('generation_enabled', [False, True])
def test_explicit_denied_student_silence_is_pending_under_either_current_flag(api, generation_enabled):
    samples = read_json(FIXTURES / 'samples.json')
    samples['students'][1].pop('bot_message')
    samples['students'][1]['expect_bot_message'] = False
    api.documents['Raven Message'] = [row for row in api.documents['Raven Message'] if row['name'] != CARD_B]
    pending = []
    failures = verify_students(api, students(api), samples['students'], api.documents['Raven Bot'][0], samples['student_roles'],
        generation_enabled=generation_enabled, pending=pending)
    assert failures == []
    assert pending == ['student_2_bot_message_not_yet_observed']


def test_default_still_requires_a_bot_card_when_generation_is_off(api):
    samples = read_json(FIXTURES / 'samples.json')
    samples['students'][1].pop('bot_message')
    api.documents['Raven Message'] = [row for row in api.documents['Raven Message'] if row['name'] != CARD_B]
    failures = verify_students(api, students(api), samples['students'], api.documents['Raven Bot'][0], samples['student_roles'],
        generation_enabled=False)
    assert 'student_2_bot_message_missing' in failures


@pytest.mark.parametrize('expectation', [None, False, True])
def test_missing_card_is_pending_and_only_explicit_requirement_fails(api, expectation):
    samples = read_json(FIXTURES / 'samples.json')
    sample = samples['students'][1]
    sample.pop('bot_message')
    sample.pop('expect_bot_message')
    if expectation is not None:
        sample['expect_bot_message'] = expectation
    api.documents['Raven Message'] = [row for row in api.documents['Raven Message'] if row['name'] != CARD_B]
    pending = []
    failures = verify_students(api, students(api), samples['students'], api.documents['Raven Bot'][0],
                               samples['student_roles'], pending=pending)
    assert pending == ['student_2_bot_message_not_yet_observed']
    assert failures == (['student_2_bot_message_missing'] if expectation is True else [])


def test_student_who_has_not_asked_is_pending_with_empty_history(api):
    samples = read_json(FIXTURES / 'samples.json')
    sample = samples['students'][1]
    for key in ('message', 'bot_message', 'expect_bot_message'):
        sample.pop(key)
    api.documents['Raven Message'] = [row for row in api.documents['Raven Message'] if row['channel_id'] != 'dm-b']
    pending = []
    assert verify_students(api, students(api), samples['students'], api.documents['Raven Bot'][0],
                           samples['student_roles'], pending=pending) == []
    assert pending == ['student_2_bot_message_not_yet_observed']


@pytest.mark.parametrize('generation_enabled', [False, True])
def test_missing_creation_metadata_fails_with_reason_even_for_fixed_refusal(api, generation_enabled):
    row = api.documents['Raven Message'][0]
    record_refusal(row)
    del row['assistant_creation_metadata']
    samples = read_json(FIXTURES / 'samples.json')
    failures = verify_students(api, students(api), samples['students'], api.documents['Raven Bot'][0],
                               samples['student_roles'], generation_enabled=generation_enabled)
    assert 'student_1_card_creation_metadata_missing' in failures
    assert 'student_1_plaintext_or_invalid_reference_card' in failures


@pytest.mark.parametrize('field,value', [
    ('schema_version', True), ('policy_version', 'different'), ('pins', {}),
    ('flags', {'assistant_generation_enabled': 0, 'assistant_general_answer_enabled': False}),
    ('card_id', CARD_B), ('channel_id', 'dm-b'), ('text_digest', '0' * 64),
    ('answer_mode', 'unknown'),
])
def test_tampered_creation_metadata_fails_closed(api, field, value):
    api.documents['Raven Message'][0]['assistant_creation_metadata'][field] = value
    assert 'student_1_card_creation_metadata_invalid' in verify_pair(api)


def test_creation_snapshot_cannot_authorize_wrong_answer_mode(api):
    row = api.documents['Raven Message'][0]
    record_refusal(row)
    row['assistant_creation_metadata']['flags']['assistant_generation_enabled'] = True
    assert 'student_1_plaintext_or_invalid_reference_card' in verify_pair(api)


def test_historical_grounded_card_is_valid_when_generation_now_disabled(api):
    samples = read_json(FIXTURES / 'samples.json')
    assert verify_students(api, students(api), samples['students'], api.documents['Raven Bot'][0],
                           samples['student_roles'], generation_enabled=False) == []


def test_json_native_creation_metadata_is_supported(api):
    row = api.documents['Raven Message'][0]
    row['assistant_creation_metadata'] = json.dumps(row['assistant_creation_metadata'])
    assert verify_pair(api) == []


@pytest.mark.parametrize('value', ['{', '[]', 'null', [], 3])
def test_malformed_creation_metadata_is_reasoned_failure(api, value):
    api.documents['Raven Message'][0]['assistant_creation_metadata'] = value
    assert 'student_1_card_creation_metadata_invalid' in verify_pair(api)


def test_samples_cannot_supply_creation_metadata(api):
    samples = read_json(FIXTURES / 'samples.json')
    samples['students'][0]['assistant_creation_metadata'] = api.documents['Raven Message'][0].pop('assistant_creation_metadata')
    assert 'student_1_card_creation_metadata_missing' in verify_students(
        api, students(api), samples['students'], api.documents['Raven Bot'][0], samples['student_roles'])


def test_observed_card_cannot_skip_source_positive_control(api):
    samples = read_json(FIXTURES / 'samples.json')
    samples['students'][0].pop('message')
    assert 'student_1_source_message_sample_required' in verify_students(
        api, students(api), samples['students'], api.documents['Raven Bot'][0], samples['student_roles'])


def test_tampered_card_text_fails_digest_and_plaintext_checks(api):
    row = api.documents['Raven Message'][0]
    card = json.loads(row['text'])
    card['answer_id'] = 'a71c1d10-0000-4000-8000-000000000002'
    row['text'] = json.dumps(card)
    failures = verify_pair(api)
    assert 'student_1_card_creation_metadata_invalid' in failures
    assert 'student_1_plaintext_or_invalid_reference_card' in failures


@pytest.mark.parametrize('field,value', [('content', 'SYNTHETIC PRIVATE ANSWER'), ('file', '/private/files/private.txt'),
    ('image', 'private-image'), ('link_preview', 'private-preview')])
def test_fixed_status_card_refuses_extra_private_content(api, field, value):
    samples = read_json(FIXTURES / 'samples.json')
    api.documents['Raven Message'][0].update(text='المساعد غير متاح حاليًا', **{field: value})
    failures = verify_students(api, students(api), samples['students'], api.documents['Raven Bot'][0], samples['student_roles'],
        generation_enabled=False)
    assert 'student_1_plaintext_or_invalid_reference_card' in failures


@pytest.mark.parametrize('field,value', [('channel_id', 'dm-b'), ('bot', 'outsider'), ('is_bot_message', 0)])
def test_explicit_card_id_still_requires_the_correct_owner_channel_and_bot(api, field, value):
    api.documents['Raven Message'][0][field] = value
    if field == 'channel_id':
        with pytest.raises(RestError):
            verify_pair(api)
    else:
        assert 'student_1_plaintext_or_invalid_reference_card' in verify_pair(api)


@pytest.mark.parametrize('check', [None, {}, {'ok': False}, {'ok': True, 'canonical_vector': False}])
def test_strict_verifier_requires_successful_installed_signer_check(api, check):
    status = api.method(STATUS_METHOD)
    status['signer_selfcheck'] = check
    assert 'runtime_signer_selfcheck' in verify_config(collect(api, BOT), BOT, status)


def test_cross_student_leak_on_generic_rest_and_lists_is_detected(api):
    failures = verify_pair(api, students(api, leak=True))
    assert len(failures) == 8
    assert "student_1_cross_raven_message" in failures


def test_unauthenticated_and_server_errors_are_not_proof_of_isolation(api):
    for status in (401, 429, 500):
        with pytest.raises(RestError):
            verify_pair(api, students(api, deny_status=status))


def test_missing_negative_control_is_not_isolation_proof(api):
    api.documents["Raven Message"] = [row for row in api.documents["Raven Message"] if row["channel_id"] == "dm-a"]
    with pytest.raises(RestError):
        verify_pair(api)


@pytest.mark.parametrize("mutation,expected", [
    (lambda a: a.documents["User"][0].update(user_type="System User"), "student_1_eligibility"),
    (lambda a: a.documents["User"][0].update(roles=[]), "student_1_eligibility"),
    (lambda a: a.documents["User"][0]["roles"].append({"role": "System Manager"}), "student_1_eligibility"),
    (lambda a: a.documents["Raven Channel"][0].update(is_direct_message=0), "student_1_dm_pair"),
    (lambda a: a.documents["Raven Channel Member"].append({"name": "outsider", "channel_id": "dm-a", "user_id": "outsider"}), "student_1_dm_members"),
    (lambda a: a.documents["Raven Message"][0].update(text="SYNTHETIC PLAINTEXT ANSWER"), "student_1_plaintext_or_invalid_reference_card"),
])
def test_eligibility_dm_and_plaintext_failures(api, mutation, expected):
    mutation(api)
    assert expected in verify_pair(api)


def test_wrong_student_credential_detected_before_using_channel(api):
    clients = students(api)
    clients[0].user = "student-b@example.invalid"
    assert "student_1_credential_identity" in verify_pair(api, clients)


@pytest.mark.parametrize("value", ["<p>answer</p>", "answer", "{}", "[]", "null"])
def test_plaintext_and_invalid_cards_are_refused(value):
    assert not is_reference_card({"text": value})


@pytest.mark.parametrize("extra", [{"text": "secret"}, {"answer_id": "plaintext-answer"}, {"status": "secret"}, {"job_id": "https://external.invalid"}])
def test_reference_card_cannot_carry_answer_or_links_in_extra_fields(api, extra):
    message = deepcopy(api.documents["Raven Message"][0])
    card = json.loads(message["text"])
    card.update(extra)
    message["text"] = json.dumps(card)
    assert not is_reference_card(message)


def test_attachment_is_not_a_safe_vault_reference(api):
    assert not is_reference_card({**api.documents["Raven Message"][0], "file": "/private/files/answer.txt"})


@pytest.mark.parametrize("command", ["snapshot", "plan", "apply"])
def test_cli_fixture_rehearsal_no_network_or_fixture_mutation(command, capsys):
    path = FIXTURES / "a0.json"
    before = path.read_bytes()
    argv = ["--fixture", str(path)] + (["--yes"] if command == "apply" else ["--dry-run"] if command == "plan" else [])
    assert main(command, argv) == 0
    assert capsys.readouterr().err == ""
    assert path.read_bytes() == before


def test_apply_requires_yes_before_credentials_or_network(capsys):
    assert main("apply", []) == 2
    assert "apply_requires_yes" in capsys.readouterr().err


def test_verify_never_accepts_fixture_as_live_evidence(capsys):
    assert main("verify", ["--fixture", str(FIXTURES / "a0.json"), "--samples", str(FIXTURES / "samples.json")]) == 2
    assert "verify_requires_live_student_credentials" in capsys.readouterr().err


@pytest.mark.parametrize('required', [False, True])
def test_verify_cli_reports_pending_separately_and_required_card_failure(api, monkeypatch, tmp_path, capsys, required):
    samples = read_json(FIXTURES / 'samples.json')
    samples['students'][1].pop('bot_message')
    samples['students'][1]['expect_bot_message'] = required
    api.documents['Raven Message'] = [row for row in api.documents['Raven Message'] if row['name'] != CARD_B]
    clients = iter([api, *students(api)])
    monkeypatch.setattr('tools.raven_linkage.cli.Client', lambda *_: next(clients))
    monkeypatch.setattr('tools.raven_linkage.cli.load_token', lambda *_: 'synthetic:token')
    path = tmp_path / 'samples.json'
    path.write_text(json.dumps(samples))
    assert main('verify', ['--site', 'https://example.invalid', '--samples', str(path)]) == int(required)
    result = json.loads(capsys.readouterr().out)
    assert result == {'verified': not required,
                      'failures': ['student_2_bot_message_missing'] if required else [],
                      'pending': ['student_2_bot_message_not_yet_observed']}
    assert api.writes == []


def test_input_errors_are_redacted(tmp_path, capsys):
    path = tmp_path / "bad.json"
    path.write_text('{"private-canary":')
    assert main("snapshot", ["--fixture", str(path)]) == 2
    output = capsys.readouterr()
    assert "private-canary" not in output.err and str(path) not in output.err


def test_non_synthetic_fixture_refused(fixture):
    fixture["synthetic_only"] = False
    with pytest.raises(LinkageError, match="synthetic_only"):
        FixtureClient(fixture)


def test_token_env_and_owner_only_file(monkeypatch, tmp_path):
    token = "synthetic-key:synthetic-secret"
    monkeypatch.setenv("TEST_RAVEN_TOKEN", token)
    assert load_token("TEST_RAVEN_TOKEN") == token
    path = tmp_path / "token"
    path.write_text(token + "\n")
    path.chmod(0o600)
    assert load_token("UNSET", str(path)) == token
    path.chmod(0o644)
    with pytest.raises(LinkageError, match="owner_only"):
        load_token("UNSET", str(path))
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(OSError):
        load_token("UNSET", str(link))


@pytest.mark.parametrize("token", ["", "secret", "a:b:c", "a:b\ncanary", "a:" + "x" * 4097])
def test_missing_malformed_tokens_are_refused_without_echo(monkeypatch, token):
    monkeypatch.setenv("TEST_RAVEN_TOKEN", token)
    with pytest.raises(LinkageError) as error:
        load_token("TEST_RAVEN_TOKEN")
    assert str(error.value) == "token_missing_or_invalid"


@pytest.mark.parametrize("site", ["http://site.invalid", "https://u:p@site.invalid", "https://site.invalid/path", "https://site.invalid?x=y", "https://site.invalid/#frag", "//site.invalid"])
def test_only_https_origin_accepted(site):
    with pytest.raises(LinkageError, match="https_origin"):
        Client(site, "synthetic:credential")


def test_redirects_refused_before_auth_can_move_to_other_host():
    with pytest.raises(LinkageError, match="redirect_refused"):
        NoRedirect().redirect_request(None, None, 302, "private-canary", {}, "https://evil.invalid")


class Response:
    status = 200

    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self, size):
        return self.body[:size]


class Opener:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_rest_frappe_auth_envelope_escaping_and_timeout():
    client = Client("https://site.invalid", "synthetic:credential")
    client._opener = Opener(Response(b'{"data":{"name":"x"}}'))
    assert client.get("Raven Bot", "student/a@example.invalid")["name"] == "x"
    request, timeout = client._opener.calls[0]
    assert request.full_url.endswith("Raven%20Bot/student%2Fa%40example.invalid")
    assert request.get_header("Authorization") == "token synthetic:credential"
    assert timeout == 20
    assert resource("Raven Settings", "Raven Settings").startswith("/api/resource/")


@pytest.mark.parametrize("body", [b'not json private-canary', b'{"exc":"private-canary"}', b'[]', b'x' * (MAX_BYTES + 1)])
def test_invalid_or_large_responses_never_echo_body(body):
    client = Client("https://site.invalid", "synthetic:credential")
    client._opener = Opener(Response(body))
    with pytest.raises(LinkageError) as error:
        client.get("Raven Bot", "x")
    assert "private-canary" not in str(error.value)


def test_remote_errors_only_expose_status():
    client = Client("https://site.invalid", "synthetic:credential")
    for error in (HTTPError("https://private-canary", 403, "private-canary", {}, None), URLError("private-canary")):
        client._opener = Opener(error)
        with pytest.raises(LinkageError) as caught:
            client.get("Raven Bot", "x")
        assert "private-canary" not in str(caught.value)


def test_list_pages_all_results_and_refuses_duplicate_page(monkeypatch):
    client = Client("https://site.invalid", "synthetic:credential")
    calls = []
    def page(method, path, *, params):
        calls.append(params)
        start = params["limit_start"]
        return {"data": [{"name": str(i)} for i in range(start, min(start + 100, 205))]}
    monkeypatch.setattr(client, "request", page)
    assert len(client.list("Raven Bot")) == 205
    assert [call["limit_start"] for call in calls] == [0, 100, 200]
    monkeypatch.setattr(client, "request", lambda *args, **kwargs: {"data": [{"name": str(i)} for i in range(100)]})
    with pytest.raises(LinkageError, match="pagination_not_progressing"):
        client.list("Raven Bot")


def test_empty_passwords_returned_as_null_remain_idempotent(api):
    api.documents["Raven Settings"][0].update(api_key=None, openai_compatible_api_key=None, local_llm_api_url=None)
    assert apply(api, BOT)["applied"] == 0
    assert api.writes == []


def test_snapshot_includes_legacy_bot_threads_without_exposing_channel_text(api):
    api.documents["Raven Channel"].append({"name": "legacy-thread", "thread_bot": "university-study-assistant", "is_thread": 1, "channel_name": "private-canary"})
    result = snapshot(collect(api, BOT), BOT)
    assert len(result["channels"]) == 3
    assert "private-canary" not in json.dumps(result)


@pytest.mark.parametrize("hook,value", [("after_request", [None]), ("override_whitelisted_methods", {"x": 1}), ("extend_doctype_class", [])])
def test_malformed_effective_hook_evidence_fails_closed(api, hook, value):
    status = api.method(STATUS_METHOD)
    status["effective_hooks"][hook] = value
    assert "effective_hooks_evidence_invalid" in verify_config(collect(api, BOT), BOT, status)


def test_verify_cli_wires_both_student_credentials_and_runtime_evidence(api, monkeypatch, capsys):
    from tools.raven_linkage import cli
    identities = {"synthetic:admin": api, "synthetic:a": students(api)[0], "synthetic:b": students(api)[1]}
    monkeypatch.setenv("RAVEN_SITE_TOKEN", "synthetic:admin")
    monkeypatch.setenv("RAVEN_STUDENT_A_TOKEN", "synthetic:a")
    monkeypatch.setenv("RAVEN_STUDENT_B_TOKEN", "synthetic:b")
    for name in ("RAVEN_SITE_TOKEN_FILE", "RAVEN_STUDENT_A_TOKEN_FILE", "RAVEN_STUDENT_B_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli, "Client", lambda site, token: identities[token])
    args = ["--site", "https://site.invalid", "--samples", str(FIXTURES / "samples.json")]
    assert main("verify", args) == 0
    assert json.loads(capsys.readouterr().out)["verified"] is True
    api.documents["Raven Message"][0]["text"] = "SYNTHETIC-PRIVATE-CANARY"
    assert main("verify", args) == 1
    output = capsys.readouterr()
    assert "SYNTHETIC-PRIVATE-CANARY" not in output.out + output.err
    assert json.loads(output.out)["verified"] is False
    monkeypatch.setattr(api, "method", lambda *args, **kwargs: (_ for _ in ()).throw(RestError(404)))
    assert main("verify", args) == 2
    assert json.loads(capsys.readouterr().err) == {"error": "rest_status_404"}


def test_created_response_may_use_http_201():
    client = Client("https://site.invalid", "synthetic:credential")
    response = Response(b'{"data":{"name":"bot"}}')
    response.status = 201
    client._opener = Opener(response)
    assert client.create("Raven Bot", {"bot_name": "bot"})["data"]["name"] == "bot"


def test_direct_plan_script_dry_run_without_pythonpath(tmp_path):
    import subprocess
    import sys
    script = Path(__file__).resolve().parents[3] / "tools/raven_linkage/plan.py"
    result = subprocess.run([sys.executable, "-I", str(script), "--dry-run", "--fixture", str(FIXTURES / "a0.json")], cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"dry_run": True, "changes": [], "blockers": []}


def question_card(api, owner='a', *, status='ready', mode='general'):
    """Render the native publisher's terminal shape with synthetic evidence."""
    row = next(row for row in api.documents['Raven Message'] if row['channel_id'] == 'dm-' + owner and row.get('is_bot_message') == 1)
    source = next(row for row in api.documents['Raven Message'] if row['name'] == 'source-' + owner)
    source['modified'] = '2026-10-19 00:00:00.000001'
    card = {'type': 'assistant_question_reference', 'job_id': 'b71c1d10-0000-4000-8000-000000000001',
            'channel_id': row['channel_id'], 'source_id': source['name'], 'source_revision': 1792368000000001,
            'sequence': 4, 'status': status, 'card_id': row['name'],
            'answer_id': 'a71c1d10-0000-4000-8000-000000000001' if status == 'ready' else None,
            'answer_mode': mode}
    if mode == 'general':
        card['warning'] = 'إجابة عامة غير مستندة إلى مواد الجامعة'
    update_card(row, card)
    metadata = row['assistant_creation_metadata']
    metadata['answer_mode'] = mode if status == 'ready' else 'refusal'
    metadata['flags'].update(assistant_generation_enabled=True, assistant_general_answer_enabled=mode == 'general')
    return row, card


def update_card(row, card):
    row['text'] = json.dumps(card, ensure_ascii=False)
    row['assistant_creation_metadata']['text_digest'] = hashlib.sha256(row['text'].encode()).hexdigest()


def test_general_ready_and_not_authorized_student_b_are_valid_together(api):
    question_card(api)
    question_card(api, 'b', status='refused', mode='grounded')
    assert verify_pair(api) == []
    assert api.writes == []


@pytest.mark.parametrize('mode', ['grounded', 'general', 'refusal'])
@pytest.mark.parametrize('generation', [False, True])
def test_signed_refusal_is_valid_independent_of_generation_flag(api, mode, generation):
    row, _ = question_card(api, 'b', status='refused', mode=mode)
    row['assistant_creation_metadata']['flags']['assistant_generation_enabled'] = generation
    assert verify_pair(api) == []


@pytest.mark.parametrize('field,value', [
    ('status', 'received'), ('status', 'searching'), ('status', 'generating'), ('status', 'deferred'),
    ('status', 'not_authorized'), ('status', 'unavailable'),
    ('warning', 'arbitrary private text'), ('warning', None), ('answer_mode', 'grounded'),
    ('answer_id', None), ('answer_id', 'plaintext'), ('job_id', 'not-a-uuid'),
    ('source_revision', True), ('source_revision', 0), ('source_revision', 1792368000000002),
    ('sequence', True), ('sequence', 0), ('source_id', 'source-b'),
    ('channel_id', 'dm-b'), ('card_id', CARD_B), ('extra', 'private answer'),
])
def test_general_card_invalid_shape_or_source_binding_is_refused(api, field, value):
    row, card = question_card(api)
    card[field] = value
    update_card(row, card)  # Even an intact native text digest cannot authorize this shape.
    assert 'student_1_plaintext_or_invalid_reference_card' in verify_pair(api)


@pytest.mark.parametrize('field,value', [('modified', None), ('modified', 'invalid'), ('is_bot_message', 1)])
def test_question_card_requires_current_native_student_source(api, field, value):
    question_card(api)
    next(row for row in api.documents['Raven Message'] if row['name'] == 'source-a')[field] = value
    assert 'student_1_plaintext_or_invalid_reference_card' in verify_pair(api)


@pytest.mark.parametrize('field,value', [('answer_mode', 'grounded'), ('answer_mode', 'refusal'),
    ('assistant_generation_enabled', False), ('assistant_general_answer_enabled', False)])
def test_general_requires_matching_creation_mode_and_both_flags(api, field, value):
    row, _ = question_card(api)
    metadata = row['assistant_creation_metadata']
    (metadata if field == 'answer_mode' else metadata['flags'])[field] = value
    assert 'student_1_plaintext_or_invalid_reference_card' in verify_pair(api)


@pytest.mark.parametrize('status', ['ready', 'refused'])
def test_question_cards_without_native_creation_provenance_are_refused(api, status):
    row, _ = question_card(api, status=status)
    del row['assistant_creation_metadata']
    failures = verify_pair(api)
    assert 'student_1_card_creation_metadata_missing' in failures
    assert 'student_1_plaintext_or_invalid_reference_card' in failures


def test_refusal_cannot_carry_an_answer_reference(api):
    row, card = question_card(api, 'b', status='refused', mode='grounded')
    card['answer_id'] = 'a71c1d10-0000-4000-8000-000000000001'
    update_card(row, card)
    assert 'student_2_plaintext_or_invalid_reference_card' in verify_pair(api)


def test_refusal_requires_terminal_creation_mode(api):
    row, _ = question_card(api, 'b', status='refused', mode='grounded')
    row['assistant_creation_metadata']['answer_mode'] = 'grounded'
    assert 'student_2_plaintext_or_invalid_reference_card' in verify_pair(api)


@pytest.fixture
def production_card():
    return read_json(FIXTURES / 'commission29-reference.json')


def test_commission29_digest_proves_reference_text_and_duplicate_content_is_safe(production_card):
    message = production_card['message']
    metadata, reason = creation_policy(message)
    assert reason is None
    assert hashlib.sha256(message['text'].encode()).hexdigest() == metadata['text_digest']
    assert set(json.loads(message['text'])) == {'type', 'answer_id', 'job_id', 'status'}
    # The original is_reference_card guard unconditionally rejected this field.
    assert message['content'] == message['text']
    assert any(message.get(key) for key in ('file', 'content', 'image', 'link_preview'))
    assert is_reference_card(message)
    assert terminal_card_valid(message, metadata, production_card['source'])


def install_production_card(api, evidence):
    """Keep fixture identities synthetic; use the preserved card/binding bytes."""
    message, source = evidence['message'], evidence['source']
    api.documents['Raven Message'][:1] = [message]
    api.documents['Raven Message'][2] = source
    for rows in api.documents.values():
        for row in rows:
            for key in ('channel_id', 'name'):
                if row.get(key) == 'dm-a':
                    row[key] = message['channel_id']
    samples = read_json(FIXTURES / 'samples.json')
    samples['students'][0].update(channel=message['channel_id'], message=source['name'], bot_message=message['name'])
    clients = students(api)
    clients[0].channel = message['channel_id']
    return samples, clients


def test_commission29_reference_passes_student_verification_with_current_flags_off(api, production_card):
    samples, clients = install_production_card(api, production_card)
    assert verify_students(api, clients, samples['students'], api.documents['Raven Bot'][0],
                           samples['student_roles'], generation_enabled=False) == []
    assert api.writes == []


@pytest.fixture
def commission30_card():
    return read_json(FIXTURES / 'commission30-reference.json')


def test_commission30_preserved_owner_get_passes_verification(api, commission30_card):
    message = commission30_card['message']
    assert commission30_card['provenance']['native_metadata_signature_verified'] is True
    assert isinstance(message['assistant_creation_metadata'], str)
    assert json.loads(message['text'])['status'] == 'ready'
    assert json.loads(message['content'])['status'] == 'received'
    assert message['text'] != message['content']
    metadata, reason = creation_policy(message)
    assert reason is None
    assert is_reference_card(message)
    assert terminal_card_valid(message, metadata, commission30_card['source'])
    samples, clients = install_production_card(api, commission30_card)
    assert verify_students(api, clients, samples['students'], api.documents['Raven Bot'][0],
                           samples['student_roles'], generation_enabled=False) == []
    assert api.writes == []


@pytest.mark.parametrize('content', [None, '', 'duplicate'])
def test_commission30_empty_or_equal_content_passes(commission30_card, content):
    message = commission30_card['message']
    message['content'] = message['text'] if content == 'duplicate' else content
    metadata, reason = creation_policy(message)
    assert reason is None
    assert is_reference_card(message)
    assert terminal_card_valid(message, metadata, commission30_card['source'])


@pytest.mark.parametrize('status', ['received', 'searching', 'warming', 'generating', 'deferred', 'ready', 'refused'])
@pytest.mark.parametrize('mode', ['grounded', 'general', 'refusal'])
def test_content_validates_all_native_question_states_in_same_lineage(commission30_card, status, mode):
    message = commission30_card['message']
    content = json.loads(message['content'])
    content.update(status=status, answer_mode=mode,
                   answer_id=json.loads(message['text'])['answer_id'] if status == 'ready' else None)
    if mode == 'general':
        content['warning'] = 'إجابة عامة غير مستندة إلى مواد الجامعة'
    message['content'] = json.dumps(content, ensure_ascii=False)
    metadata, reason = creation_policy(message)
    assert reason is None
    expected = not (status == 'ready' and mode == 'refusal')
    assert is_reference_card(message) is expected
    assert terminal_card_valid(message, metadata, commission30_card['source']) is expected


@pytest.mark.parametrize('field,value', [
    ('job_id', 'b71c1d10-0000-4000-8000-000000000001'), ('card_id', CARD_B),
    ('channel_id', 'foreign-channel'), ('source_id', 'foreign-source'),
    ('source_revision', 1792744838962772), ('source_revision', True),
    ('sequence', True), ('sequence', 0), ('status', 'unknown'),
    ('answer_id', 'private answer'), ('answer_id', 'a71c1d10-0000-4000-8000-000000000001'),
    ('answer_mode', 'unknown'), ('warning', 'private source label'),
    ('text', 'private answer'), ('sources', ['private source label']),
])
def test_commission30_content_refuses_foreign_lineage_or_invalid_reference(api, commission30_card, field, value):
    message = commission30_card['message']
    content = json.loads(message['content'])
    content[field] = value
    message['content'] = json.dumps(content)
    metadata, reason = creation_policy(message)
    assert reason is None  # The signed text still matches; content must be checked independently.
    assert not terminal_card_valid(message, metadata, commission30_card['source'])
    samples, clients = install_production_card(api, commission30_card)
    failures = verify_students(api, clients, samples['students'], api.documents['Raven Bot'][0],
                               samples['student_roles'])
    assert 'student_1_plaintext_or_invalid_reference_card' in failures


@pytest.mark.parametrize('content', [
    'SYNTHETIC PRIVATE ANSWER', '<p>SYNTHETIC PRIVATE ANSWER</p>',
    '[]', 'null', '1', '{invalid', {'answer': 'private'},
    '{"type":"assistant_answer_reference","type":"assistant_answer_reference"}',
])
def test_commission30_content_refuses_plaintext_html_and_nonreferences(commission30_card, content):
    message = commission30_card['message']
    message['content'] = content
    assert not is_reference_card(message)
    metadata, _ = creation_policy(message)
    assert not terminal_card_valid(message, metadata, commission30_card['source'])


@pytest.mark.parametrize('field', ['file', 'image', 'link_preview'])
def test_commission30_reference_content_never_allows_attachments(commission30_card, field):
    message = commission30_card['message']
    message[field] = 'private payload'
    assert not is_reference_card(message)


def test_content_compact_reference_of_another_job_is_refused(commission30_card):
    message = commission30_card['message']
    content = json.loads(message['text'])
    content['job_id'] = 'b71c1d10-0000-4000-8000-000000000001'
    message['content'] = json.dumps(content)
    assert not is_reference_card(message)


@pytest.mark.parametrize('field', ['text', 'content'])
def test_reference_parser_rejects_duplicate_keys_in_either_field(commission30_card, field):
    message = commission30_card['message']
    message[field] = message[field].replace('"status":', '"status":"private answer","status":')
    assert not is_reference_card(message)


@pytest.mark.parametrize('field', ['source_id', 'source_revision', 'job_id'])
def test_two_expanded_references_require_same_source_lineage(api, field):
    message, card = question_card(api)
    content = {**card, 'status': 'received', 'answer_id': None}
    content[field] = {'source_id': 'foreign-source', 'source_revision': card['source_revision'] + 1,
                      'job_id': 'b71c1d10-0000-4000-8000-000000000002'}[field]
    message['content'] = json.dumps(content, ensure_ascii=False)
    assert not is_reference_card(message)


@pytest.mark.parametrize('text_shape,content_shape', [
    ('question', 'answer'), ('question', 'question'), ('answer', 'answer'),
])
def test_both_native_reference_shapes_can_be_sibling_content(commission30_card, text_shape, content_shape):
    message = commission30_card['message']
    answer = json.loads(message['text'])
    question = json.loads(message['content'])
    question.update(status='ready', answer_id=answer['answer_id'])
    shapes = {'question': question, 'answer': answer}
    metadata = json.loads(message['assistant_creation_metadata'])
    message['assistant_creation_metadata'] = metadata
    update_card(message, shapes[text_shape])
    content = deepcopy(shapes[content_shape])
    if content_shape == 'question':
        content.update(status='searching', answer_id=None)
    else:
        content['answer_id'] = 'a71c1d10-0000-4000-8000-000000000001'
    message['content'] = json.dumps(content, indent=2)
    assert message['text'] != message['content']
    assert is_reference_card(message)
    assert terminal_card_valid(message, metadata, commission30_card['source'])


@pytest.mark.parametrize('field,value', [
    ('content', 'SYNTHETIC PRIVATE ANSWER'), ('content', {'answer': 'private'}),
    ('file', '/private/files/answer.txt'), ('image', 'private'), ('link_preview', 'private'),
])
def test_production_reference_still_refuses_other_payloads(production_card, field, value):
    production_card['message'][field] = value
    message = production_card['message']
    assert not is_reference_card(message)
    assert not terminal_card_valid(message, message['assistant_creation_metadata'], production_card['source'])


@pytest.mark.parametrize('field', ['text', 'answer', 'answer_text', 'source_name', 'sources', 'citations'])
def test_even_rehashed_reference_with_answer_or_source_names_is_refused(production_card, field):
    message = production_card['message']
    card = json.loads(message['text'])
    card[field] = 'SYNTHETIC PRIVATE ANSWER OR SOURCE'
    update_card(message, card)
    message['content'] = message['text']
    metadata, reason = creation_policy(message)
    assert reason is None
    assert not terminal_card_valid(message, metadata, production_card['source'])


@pytest.mark.parametrize('content', [None, '', 'duplicate'])
@pytest.mark.parametrize('mode,status', [('grounded', 'ready'), ('general', 'ready'),
                                       ('grounded', 'refused'), ('general', 'refused'), ('refusal', 'refused')])
def test_native_question_modes_accept_only_exact_duplicate_content(api, content, mode, status):
    message, _ = question_card(api, mode=mode, status=status)
    message['content'] = message['text'] if content == 'duplicate' else content
    assert verify_pair(api) == []


@pytest.mark.parametrize('change', ['revision', 'channel', 'bot', 'job', 'missing_source'])
def test_compact_grounded_reference_requires_current_source_binding(production_card, change):
    message, source = production_card['message'], production_card['source']
    if change == 'revision':
        source['modified'] = '2026-10-23 07:37:05.128306'
    elif change == 'channel':
        source['channel_id'] = 'foreign-channel'
    elif change == 'bot':
        source['is_bot_message'] = 1
    elif change == 'job':
        card = json.loads(message['text'])
        card['job_id'] = 'b71c1d10-0000-4000-8000-000000000001'
        update_card(message, card)
        message['content'] = message['text']
    else:
        source = None
    assert not terminal_card_valid(message, message['assistant_creation_metadata'], source)


def sealed_production_snapshot(evidence):
    """Synthetic HMAC envelope over preserved public metadata; no live key."""
    projection = evidence['message']['assistant_creation_metadata']
    value = {'algorithm': 'hmac-sha256', 'key_id': 'test-metadata-v1', 'snapshot': {
        'site': evidence['binding']['site'], 'binding': deepcopy(evidence['binding']),
        'projection': deepcopy(projection), 'authorization_mode': 'fresh_reads',
        'deployment': evidence['deployment'], 'created_at_ms': 1792733844970, 'provenance_status': 'proven',
        **{key: projection[key] for key in ('card_id', 'channel_id', 'text_digest')},
    }}
    keys = {'test-metadata-v1': bytes(range(32))}  # Public, test-only key.
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    value['signature'] = hmac.new(keys[value['key_id']], b'assistant-card-creation-v1\x00' + canonical.encode(),
                                  hashlib.sha256).hexdigest()
    return value, keys


@pytest.mark.parametrize('with_key', [True, False])
def test_optional_private_snapshot_uses_native_hmac_scheme(production_card, with_key):
    sealed, keys = sealed_production_snapshot(production_card)
    metadata, reason = creation_policy(production_card['message'], sealed_metadata=json.dumps(sealed),
        metadata_keys=keys if with_key else None, source=production_card['source'])
    assert reason is None
    assert metadata == production_card['message']['assistant_creation_metadata']


@pytest.mark.parametrize('change', ['missing', 'signature', 'key_id', 'algorithm', 'mode', 'flags',
    'source', 'revision', 'timestamp', 'legacy', 'projection_missing', 'site', 'job'])
def test_invalid_or_unsigned_private_snapshot_fails_closed(production_card, change):
    sealed, keys = sealed_production_snapshot(production_card)
    if change == 'missing': sealed = None
    elif change == 'signature': sealed['signature'] = '0' * 64
    elif change == 'key_id': sealed['key_id'] = 'unknown'
    elif change == 'algorithm': sealed['algorithm'] = 'sha256'
    elif change == 'mode': sealed['snapshot']['projection']['answer_mode'] = 'general'
    elif change == 'flags': sealed['snapshot']['projection']['flags']['assistant_generation_enabled'] = False
    elif change == 'source': sealed['snapshot']['binding']['source_id'] = 'foreign-source'
    elif change == 'revision': sealed['snapshot']['binding']['source_revision'] += 1
    elif change == 'timestamp': sealed['snapshot']['created_at_ms'] = True
    elif change == 'legacy': sealed['snapshot']['provenance_status'] = 'legacy_unprovenanced'
    elif change == 'projection_missing': del sealed['snapshot']['projection']
    elif change == 'site': sealed['snapshot']['binding']['site'] = 'foreign.invalid'
    elif change == 'job': sealed['snapshot']['binding']['job_id'] = 'b71c1d10-0000-4000-8000-000000000001'
    metadata, reason = creation_policy(production_card['message'], sealed_metadata=sealed,
                                      metadata_keys=keys, source=production_card['source'])
    assert metadata is None and reason == 'card_creation_metadata_invalid'


@pytest.mark.parametrize('field,value', [('created_at_ms', True), ('created_at_ms', 0),
    ('provenance_status', 'legacy_unprovenanced'), ('authorization_mode', 'cached')])
def test_snapshot_structure_remains_required_without_operator_key(production_card, field, value):
    sealed, _ = sealed_production_snapshot(production_card)
    sealed['snapshot'][field] = value
    assert creation_policy(production_card['message'], sealed_metadata=sealed,
        source=production_card['source']) == (None, 'card_creation_metadata_invalid')


def test_operator_keys_require_snapshot_and_verify_students_checks_hmac(api, production_card):
    samples, clients = install_production_card(api, production_card)
    sealed, keys = sealed_production_snapshot(production_card)
    args = (api, clients, samples['students'], api.documents['Raven Bot'][0], samples['student_roles'])
    snapshots = {production_card['message']['name']: sealed}
    # Student B also needs a private snapshot when keys are explicitly supplied.
    assert 'student_1_card_creation_metadata_invalid' not in verify_students(*args,
        creation_snapshots=snapshots, metadata_keys=keys)
    assert 'student_2_card_creation_metadata_invalid' in verify_students(*args,
        creation_snapshots=snapshots, metadata_keys=keys)
    sealed['signature'] = '0' * 64
    failures = verify_students(*args, creation_snapshots=snapshots, metadata_keys=keys)
    assert 'student_1_card_creation_metadata_invalid' in failures
    assert 'student_1_plaintext_or_invalid_reference_card' in failures
