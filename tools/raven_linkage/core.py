"""Desired state and safe projections. Live attestation is a WP2 integration port."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from tools.raven_linkage.client import LinkageError, RestError

STATUS_METHOD = "raven_chat_bridge.commissioning.linkage_status"
SETTINGS_FLAGS = ("enable_ai_integration", "enable_openai_services", "enable_local_llm")
BOT_OFF = ("is_ai_bot", "enable_file_search", "enable_code_interpreter", "allow_bot_to_write_documents", "use_google_document_parser")
BOT_FIELDS = {**dict.fromkeys(BOT_OFF, 0), "model_provider": "Local LLM", "model": "medmo-8b-fp8", "bot_functions": []}
# Password field spelling is discovered from the installed DocType, never guessed.
OPENAI_KEYS = {"api_key", "openai_api_key"}
STAFF_ROLES = {"System Manager", "Instructor", "Moderator", "Course Creator", "Batch Evaluator", "Academics User", "Education Manager", "Raven Admin"}
FORBIDDEN_HOOKS = {
    "after_request": ("raven_chat_bridge.",),
    "override_whitelisted_methods": ("raven_chat_bridge.managed_visibility.",),
    "override_doctype_class": ("raven_chat_bridge.overrides.",),
    "extend_doctype_class": ("raven_chat_bridge.overrides.",),
}


@dataclass
class State:
    settings: dict
    bots: list[dict]
    functions: list[dict]
    channels: list[dict]
    metadata: dict


@dataclass
class Change:
    target: str
    values: dict = field(repr=False)
    name: str | None = field(default=None, repr=False)

    def safe(self) -> dict:
        return {"target": self.target, "operation": "create" if self.name is None else "update", "fields": sorted(self.values)}


def collect(api, bot_name: str) -> State:
    metadata = {kind: api.get("DocType", kind) for kind in ("Raven Settings", "Raven Bot")}
    settings = api.get("Raven Settings", "Raven Settings")
    # Include all legacy per-student bots; unrelated university bots are not edited.
    bots = [api.get("Raven Bot", row["name"]) for row in api.list("Raven Bot")]
    related = [bot for bot in bots if managed(bot, bot_name)]
    functions = [api.get("Raven AI Function", row["name"]) for row in api.list("Raven AI Function", filters={"function_path": ["like", "raven_chat_bridge.%"]})]
    users = {bot.get("raven_user") for bot in related} - {None, ""}
    channels = {}
    for user in sorted(users):
        for fieldname in ("dm_user_1", "dm_user_2"):
            for row in api.list("Raven Channel", filters={fieldname: user}):
                channels[row["name"]] = api.get("Raven Channel", row["name"])
    for bot in related:
        for row in api.list("Raven Channel", filters={"thread_bot": bot["name"]}):
            channels[row["name"]] = api.get("Raven Channel", row["name"])
    return State(settings, bots, functions, list(channels.values()), metadata)


def managed(bot: dict, bot_name: str) -> bool:
    return bot.get("bot_name") == bot_name or bot.get("name") == bot_name or bool(bot.get("student_user"))


def fields_of(state: State, doctype: str) -> dict:
    fields = state.metadata.get(doctype, {}).get("fields")
    if not isinstance(fields, list):
        raise LinkageError("doctype_metadata_missing")
    return {field["fieldname"]: field for field in fields if isinstance(field, dict) and "fieldname" in field}


def desired_settings(state: State) -> dict:
    fields = fields_of(state, "Raven Settings")
    passwords = sorted(OPENAI_KEYS.intersection(fields))
    if not passwords or any(fields[key].get("fieldtype") != "Password" for key in passwords + ["openai_compatible_api_key"] if key in fields):
        raise LinkageError("openai_password_metadata_unrecognized")
    desired = {**dict.fromkeys(SETTINGS_FLAGS, 0), **dict.fromkeys(passwords, ""), "openai_compatible_api_key": "", "local_llm_api_url": ""}
    if not desired.keys() <= fields.keys():
        raise LinkageError("raven_settings_fields_missing")
    return desired


def plan(state: State, bot_name: str) -> tuple[list[Change], list[str]]:
    desired = desired_settings(state)
    bot_fields = fields_of(state, "Raven Bot")
    if not (BOT_FIELDS.keys() | {"bot_name", "raven_user"}) <= bot_fields.keys():
        raise LinkageError("raven_bot_fields_missing")
    changes, blockers = [], []
    matches = [bot for bot in state.bots if managed(bot, bot_name)]
    if len(matches) > 1 or any(bot.get("student_user") for bot in matches):
        blockers.append("legacy_or_duplicate_bots_require_wp2_migration")
    diff = {key: value for key, value in desired.items()
            if state.settings.get(key) != value and not (value == "" and state.settings.get(key) is None)}
    if diff:
        changes.append(Change("Raven Settings", diff, "Raven Settings"))
    exact = [bot for bot in matches if bot.get("name") == bot_name or bot.get("bot_name") == bot_name]
    if not exact:
        changes.append(Change("Raven Bot", {"bot_name": bot_name, **BOT_FIELDS}))
    elif len(exact) == 1:
        diff = {key: value for key, value in BOT_FIELDS.items() if exact[0].get(key) != value}
        if diff:
            changes.append(Change("Raven Bot", diff, exact[0]["name"]))
    return changes, blockers


def apply(api, bot_name: str) -> dict:
    # Re-read immediately before writing. Never accept a stale plan artifact.
    changes, blockers = plan(collect(api, bot_name), bot_name)
    if blockers:
        raise LinkageError("apply_blocked_legacy_or_duplicate_bots")
    # Global native dispatch is disabled before any bot is created/changed.
    for change in changes:
        if change.name is None:
            api.create(change.target, change.values)
        else:
            api.update(change.target, change.name, change.values)
    remaining, blockers = plan(collect(api, bot_name), bot_name)
    if remaining or blockers:
        raise LinkageError("apply_readback_drift")
    return {"applied": len(changes), "remaining": 0, "acceptance": "run_verify_separately"}


def alias(value) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:20]


def snapshot(state: State, bot_name: str) -> dict:
    """Allowlist projection: no text, instructions, URLs, schemas or credentials."""
    settings = {key: state.settings.get(key) in (1, True, "1") for key in SETTINGS_FLAGS}
    keys = OPENAI_KEYS | {"openai_compatible_api_key"}
    settings["credentials_present"] = {key: bool(state.settings.get(key)) for key in sorted(keys) if key in fields_of(state, "Raven Settings")}
    settings["local_url_present"] = bool(state.settings.get("local_llm_api_url"))
    return {
        "schema": "raven-linkage-redacted-v1", "settings": settings,
        "bots": [{"ref": alias(bot["name"]), "legacy_student_binding": bool(bot.get("student_user")),
                  "native_ai": bot.get("is_ai_bot") in (1, True, "1"), "function_count": len(bot.get("bot_functions") or [])}
                 for bot in state.bots if managed(bot, bot_name)],
        "functions": [{"ref": alias(fn["name"]), "bridge_function": str(fn.get("function_path", "")).startswith("raven_chat_bridge.")}
                      for fn in state.functions],
        "channels": [{"ref": alias(ch["name"]), "direct_message": ch.get("is_direct_message") in (1, True, "1"),
                      "participants": [alias(ch[key]) for key in ("dm_user_1", "dm_user_2") if ch.get(key)]} for ch in state.channels],
    }


def flatten_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from flatten_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from flatten_strings(item)


def hook_tree_valid(value) -> bool:
    if isinstance(value, str):
        return bool(value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and hook_tree_valid(item) for key, item in value.items())
    if isinstance(value, list):
        return all(hook_tree_valid(item) for item in value)
    return False


def verify_config(state: State, bot_name: str, status: dict) -> list[str]:
    changes, failures = plan(state, bot_name)
    if changes:
        failures.append("configuration_drift")
    bots = [bot for bot in state.bots if managed(bot, bot_name)]
    if len(bots) != 1 or not bots[0].get("raven_user"):
        failures.append("exactly_one_service_bot_required")
    expected = {"schema_version": 1, "profile": "a0", "raven_version": "3.0.0", "native_dispatch_blocked": True,
                "vault_mode": True, "public_entry_enabled": False, "fallback_enabled": False, "stream_enabled": False,
                "shared_cache_enabled": False, "facade_enabled": False, "tracing_enabled": False,
                "control_queue": "ai_chat", "files_queue": "assistant_files", "reference_card_format": "assistant-reference-v1"}
    for key, value in expected.items():
        if type(status.get(key)) is not type(value) or status[key] != value:
            failures.append("runtime_" + key)
    signer = status.get('signer_selfcheck')
    if not isinstance(signer, dict) or signer.get('ok') is not True or signer.get('canonical_vector') is not True:
        failures.append('runtime_signer_selfcheck')
    mode = status.get('authorization_mode')
    if mode not in ('fresh_reads', 'policy_locks'):
        failures.append('runtime_authorization_mode')
    if mode == 'policy_locks' and status.get('flags', {}).get('assistant_policy_lock_coverage') is not True:
        failures.append('runtime_policy_lock_coverage')
    if len(bots) != 1 or status.get("service_bot_names") != [bots[0]["name"]]:
        failures.append("runtime_service_bot_inventory")
    hooks = status.get("effective_hooks")
    if not isinstance(hooks, dict) or not FORBIDDEN_HOOKS.keys() <= hooks.keys():
        failures.append("effective_hooks_evidence_missing")
    else:
        for hook, prefixes in FORBIDDEN_HOOKS.items():
            if any(item.startswith(prefixes) for item in flatten_strings(hooks[hook])):
                failures.append("legacy_hook_" + hook)
        methods = hooks["override_whitelisted_methods"]
        classes = [hooks[key] for key in ("override_doctype_class", "extend_doctype_class")]
        if (not isinstance(methods, dict) or any(not isinstance(value, dict) for value in classes)
                or not isinstance(hooks["after_request"], list) or not hook_tree_valid(hooks)):
            failures.append("effective_hooks_evidence_invalid")
        else:
            if any(methods.get("raven.api.raven_channel." + name) for name in ("get_all_channels", "get_channels", "create_direct_message_channel")):
                failures.append("legacy_channel_override")
            if any(value.get("Raven Message") for value in classes):
                failures.append("legacy_message_class_wrapper")
    return sorted(set(failures))


GENERAL_WARNING = 'إجابة عامة غير مستندة إلى مواد الجامعة'
QUESTION_KEYS = {'type', 'job_id', 'channel_id', 'source_id', 'source_revision',
                 'sequence', 'status', 'card_id', 'answer_id', 'answer_mode'}
REFERENCE_STATES = ('received', 'searching', 'warming', 'generating', 'deferred', 'ready', 'refused')


def _reference_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _parse_reference(value, message: dict) -> dict | None:
    """Parse the exact native shapes, including intermediate question states."""
    try:
        card = json.loads(value, object_pairs_hook=_reference_object)
        if not isinstance(card, dict):
            return None
        if set(card) == {"type", "answer_id", "job_id", "status"}:
            if (card['type'] == 'assistant_answer_reference' and card['status'] == 'ready'
                    and all(str(UUID(card[key])) == card[key] for key in ('answer_id', 'job_id'))):
                return card
            return None
        general = card.get('answer_mode') == 'general'
        if (set(card) != QUESTION_KEYS | ({'warning'} if general else set())
                or card['type'] != 'assistant_question_reference'
                or card['card_id'] != message.get('name') or card['channel_id'] != message.get('channel_id')
                or not isinstance(card['source_id'], str) or not card['source_id']
                or any(type(card[key]) is not int or card[key] < 1 for key in ('source_revision', 'sequence'))
                or str(UUID(card['job_id'])) != card['job_id']
                or card['status'] not in REFERENCE_STATES
                or card['answer_mode'] not in ('grounded', 'general', 'refusal')
                or (general and card['warning'] != GENERAL_WARNING)):
            return None
        if card['status'] == 'ready':
            if card['answer_mode'] in ('grounded', 'general') and str(UUID(card['answer_id'])) == card['answer_id']:
                return card
            return None
        return card if card['answer_id'] is None else None
    except (TypeError, ValueError, AttributeError, KeyError):
        return None


def _card_identity(job_id: str, revision: int) -> str:
    identity = json.dumps(('card', job_id, revision), ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(identity.encode()).hexdigest()


def is_reference_card(message: dict) -> bool:
    """Require terminal text and reference-only content from the same lineage."""
    if any(message.get(key) for key in ('file', 'image', 'link_preview')):
        return False
    card = _parse_reference(message.get('text'), message)
    if card is None or card['status'] not in ('ready', 'refused'):
        return False
    if message.get('content') in (None, '', message.get('text')):
        return True
    content = _parse_reference(message['content'], message)
    if content is None or content['job_id'] != card['job_id']:
        return False
    questions = [value for value in (card, content) if value['type'] == 'assistant_question_reference']
    if len(questions) == 2:
        return all(card[key] == content[key] for key in ('source_id', 'source_revision'))
    # Compact answer references omit the source tuple. An expanded sibling
    # must derive the same deterministic card ID from its job and revision.
    return all(_card_identity(value['job_id'], value['source_revision']) == message.get('name')
               for value in questions)


def source_revision(source: dict) -> int:
    modified = datetime.fromisoformat(source['modified'].replace('Z', '+00:00'))
    if modified.tzinfo is None:
        modified = modified.replace(tzinfo=UTC)
    delta = modified.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return max(1, (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds)


def terminal_card_valid(message: dict, metadata: dict | None, source: dict | None) -> bool:
    """Classify using the signature-checked native projection and owner source."""
    if metadata is None:
        return False
    if message.get('text') == 'المساعد غير متاح حاليًا':
        return (metadata['answer_mode'] == 'refusal'
                and metadata['flags']['assistant_generation_enabled'] is False
                and message.get('content') in (None, '', message['text'])
                and not any(message.get(key) for key in ('file', 'image', 'link_preview')))
    if not is_reference_card(message):
        return False
    card = json.loads(message['text'])
    if (source is None or source.get('channel_id') != message.get('channel_id')
            or source.get('is_bot_message') != 0):
        return False
    try:
        revision = source_revision(source)
        references = [card]
        if message.get('content') not in (None, '', message['text']):
            references.append(json.loads(message['content']))
        for reference in references:
            if reference['type'] == 'assistant_answer_reference':
                if message.get('name') != _card_identity(reference['job_id'], revision):
                    return False
            elif (source.get('name') != reference['source_id']
                    or source.get('channel_id') != reference['channel_id']
                    or reference['source_revision'] != revision):
                return False
    except (KeyError, ValueError, TypeError, AttributeError):
        return False
    if card['status'] == 'refused':
        # Native not_authorized refusals may occur while generation is enabled.
        # The attempted mode in the card can be grounded/general; the signed
        # creation projection records the terminal mode as refusal.
        return metadata['answer_mode'] == 'refusal'
    mode = card.get('answer_mode', 'grounded')
    return (metadata['answer_mode'] == mode and metadata['flags']['assistant_generation_enabled'] is True
            and (mode != 'general' or metadata['flags']['assistant_general_answer_enabled'] is True))


def verify_creation_snapshot(message, metadata, sealed, keys, source):
    """Optional private ledger evidence; keys are dedicated metadata key bytes."""
    value = json.loads(sealed) if isinstance(sealed, str) else sealed
    if (not isinstance(value, dict) or set(value) != {'algorithm', 'key_id', 'snapshot', 'signature'}
            or value['algorithm'] != 'hmac-sha256'
            or not isinstance(value['key_id'], str) or not value['key_id']
            or not isinstance(value['signature'], str) or not re.fullmatch('[0-9a-f]{64}', value['signature'])):
        raise ValueError
    if keys is not None:
        key = keys[value['key_id']]
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError
        signed = {name: value[name] for name in ('algorithm', 'key_id', 'snapshot')}
        canonical = json.dumps(signed, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        expected = hmac.new(key, b'assistant-card-creation-v1\x00' + canonical.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, value['signature']):
            raise ValueError
    saved = value['snapshot']
    if (not isinstance(saved, dict) or set(saved) != {'site', 'binding', 'projection', 'authorization_mode',
            'deployment', 'created_at_ms', 'provenance_status', 'card_id', 'channel_id', 'text_digest'}
            or saved['projection'] != metadata or saved['provenance_status'] != 'proven'
            or saved['authorization_mode'] not in ('fresh_reads', 'policy_locks')
            or type(saved['created_at_ms']) is not int or saved['created_at_ms'] <= 0
            or not isinstance(saved['deployment'], dict) or not saved['deployment']
            or any(saved[name] != metadata[name] for name in ('card_id', 'channel_id', 'text_digest'))):
        raise ValueError
    binding = saved['binding']
    if (not isinstance(binding, dict) or set(binding) != {'site', 'owner_pseudonym', 'channel_id',
            'source_id', 'source_revision', 'job_id'}
            or not isinstance(saved['site'], str) or not saved['site'] or binding['site'] != saved['site']
            or binding['channel_id'] != message['channel_id']
            or not isinstance(binding['owner_pseudonym'], str) or not re.fullmatch('[0-9a-f]{64}', binding['owner_pseudonym'])
            or source is None or binding['source_id'] != source['name']
            or type(binding['source_revision']) is not int or binding['source_revision'] != source_revision(source)
            or str(UUID(binding['job_id'])) != binding['job_id']
            or (message['text'] != 'المساعد غير متاح حاليًا'
                and binding['job_id'] != json.loads(message['text'])['job_id'])):
        raise ValueError


def creation_policy(message: dict, *, sealed_metadata=None, metadata_keys=None, source=None) -> tuple[dict | None, str | None]:
    """Read native creation evidence, never sample-supplied or current flags.

    Native GET already verifies the private signed ledger. Operators with its
    snapshot and dedicated keys can additionally verify the HMAC locally.
    """
    metadata = message.get('assistant_creation_metadata')
    if metadata in (None, ''):
        return None, 'card_creation_metadata_missing'
    try:
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        if not isinstance(metadata, dict) or set(metadata) != {
            'schema_version', 'policy_version', 'pins', 'flags', 'answer_mode',
            'card_id', 'channel_id', 'text_digest',
        }:
            raise ValueError
        if type(metadata['schema_version']) is not int or metadata['schema_version'] != 1:
            raise ValueError
        pins = metadata['pins']
        digests = {'model_digest', 'tokenizer_digest', 'image_digest', 'template_digest',
                   'policy_digest', 'embedding_digest', 'reranker_digest'}
        if (not isinstance(pins, dict) or set(pins) != digests | {'model_id', 'template_version', 'policy_version'}
                or pins['model_id'] != 'medmo-8b-fp8'
                or any(not isinstance(pins[key], str) or not re.fullmatch('[0-9a-f]{64}', pins[key]) for key in digests)
                or any(not isinstance(pins[key], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', pins[key])
                       for key in ('template_version', 'policy_version'))
                or metadata['policy_version'] != pins['policy_version']):
            raise ValueError
        flags = metadata['flags']
        if (not isinstance(flags, dict) or set(flags) != {'assistant_generation_enabled', 'assistant_general_answer_enabled'}
                or any(type(value) is not bool for value in flags.values())
                or metadata['answer_mode'] not in ('grounded', 'general', 'refusal')
                or metadata['card_id'] != message['name'] or metadata['channel_id'] != message['channel_id']
                or metadata['text_digest'] != hashlib.sha256(message['text'].encode()).hexdigest()):
            raise ValueError
        if sealed_metadata is not None or metadata_keys is not None:
            verify_creation_snapshot(message, metadata, sealed_metadata, metadata_keys, source)
        return metadata, None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None, 'card_creation_metadata_invalid'


def verify_students(admin, students: list, samples: list[dict], bot: dict, allowed_roles: list[str], *,
                    generation_enabled=True, pending: list[str] | None = None,
                    creation_snapshots: dict | None = None, metadata_keys: dict | None = None) -> list[str]:
    # Retain the keyword for callers; present-day flags never classify old cards.
    del generation_enabled
    if len(students) != 2 or len(samples) != 2 or not allowed_roles or len({s.get("user") for s in samples}) != 2 or len({s.get("channel") for s in samples}) != 2:
        raise LinkageError("two_distinct_student_samples_required")
    failures = []
    for index, (api, sample) in enumerate(zip(students, samples, strict=True)):
        label = "student_" + str(index + 1)
        user = admin.get("User", sample["user"])
        roles = {row.get("role") for row in user.get("roles", [])}
        if (user.get("enabled") != 1 or user.get("user_type") != "Website User"
                or not set(allowed_roles).intersection(roles) or STAFF_ROLES.intersection(roles)):
            failures.append(label + "_eligibility")
        if api.method("frappe.auth.get_logged_user") != sample["user"]:
            failures.append(label + "_credential_identity")
            continue
        raven_users = admin.list("Raven User", filters={"user": sample["user"], "type": "User", "enabled": 1})
        if len(raven_users) != 1:
            failures.append(label + "_raven_identity")
            continue
        channel = api.get("Raven Channel", sample["channel"])
        pair = {raven_users[0]["name"], bot["raven_user"]}
        if (channel.get("is_direct_message") != 1 or channel.get("is_thread") not in (0, False)
                or {channel.get("dm_user_1"), channel.get("dm_user_2")} != pair):
            failures.append(label + "_dm_pair")
        # Raven's owner-authenticated member projection exposes only the owner's
        # row, not the service bot. The DM pair above and bot card below prove
        # bot participation without expanding native member permissions.
        members = api.list("Raven Channel Member", filters={"channel_id": sample["channel"]}, fields=["name", "user_id"])
        if len(members) != 1 or members[0].get("user_id") != raven_users[0]["name"]:
            failures.append(label + "_dm_members")
        # Prove own history is accessible; cross checks alone could pass on a broken ACL.
        own = api.list("Raven Message", filters={"channel_id": sample["channel"]})
        if not own and sample.get('message'):
            failures.append(label + "_own_history_missing")
        own_message = api.get("Raven Message", sample['message']) if sample.get('message') else None
        if own_message is not None and own_message.get("channel_id") != sample["channel"]:
            failures.append(label + "_own_message_binding")
        other = samples[1 - index]
        controls = [("Raven Channel", other["channel"])]
        if other.get('message'):
            controls.append(("Raven Message", other['message']))
        for doctype, name in controls:
            try:
                api.get(doctype, name)
            except RestError as error:
                if error.status not in (403, 404):
                    raise
            else:
                failures.append(label + "_cross_" + doctype.replace(" ", "_").lower())
        # A list must filter the foreign data or explicitly deny it; 401 is never evidence.
        for doctype, filters in (("Raven Channel", {"name": other["channel"]}), ("Raven Message", {"channel_id": other["channel"]})):
            try:
                rows = api.list(doctype, filters=filters)
                if rows:
                    failures.append(label + "_cross_list_" + doctype.replace(" ", "_").lower())
            except RestError as error:
                if error.status != 403:
                    raise
        # System Manager is the configuration operator, not a DM participant.
        # Raven correctly denies their generic message reads. Read each control
        # through its authenticated owner; never elevate the operator's DM ACL.
        # Native list projections can hide bot rows even when an owner GET is
        # authorized. A supplied card ID is read through that same owner; never
        # trust the sample's contents or fall back to an operator read.
        card_id = sample.get("bot_message")
        latest = ([{"name": card_id}] if card_id else api.list("Raven Message",
            filters={"channel_id": sample["channel"], "is_bot_message": 1, "bot": bot["raven_user"]},
            order_by="creation desc, name desc", limit=1))
        expect_bot = sample.get('expect_bot_message', False)
        if type(expect_bot) is not bool:
            raise LinkageError('expect_bot_message_requires_boolean')
        if not latest:
            if pending is not None:
                pending.append(label + '_bot_message_not_yet_observed')
            if expect_bot:
                failures.append(label + "_bot_message_missing")
        elif latest:
            if own_message is None:
                failures.append(label + '_source_message_sample_required')
            message = api.get("Raven Message", latest[0]["name"])
            metadata, reason = creation_policy(message, source=own_message, metadata_keys=metadata_keys,
                sealed_metadata=(creation_snapshots or {}).get(message.get('name')))
            if reason:
                failures.append(label + '_' + reason)
            if (message.get("bot") != bot["raven_user"] or message.get("is_bot_message") != 1
                    or message.get('name') != latest[0]['name']
                    or message.get("channel_id") != sample["channel"] or not terminal_card_valid(message, metadata, own_message)):
                failures.append(label + "_plaintext_or_invalid_reference_card")
        # The positive owner read above proves this negative control exists.
        if own_message is not None and own_message.get("name") != sample["message"]:
            failures.append(label + "_message_sample_binding")
    return sorted(set(failures))
