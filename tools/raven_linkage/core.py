"""Desired state and safe projections. Live attestation is a WP2 integration port."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from uuid import UUID
from pathlib import Path

from tools.raven_linkage.client import LinkageError, RestError

STATUS_METHOD = "raven_chat_bridge.commissioning.linkage_status"
SETTINGS_FLAGS = ("enable_ai_integration", "enable_openai_services", "enable_local_llm")
BOT_OFF = ("is_ai_bot", "enable_file_search", "enable_code_interpreter", "allow_bot_to_write_documents", "use_google_document_parser")
BOT_FIELDS = {**dict.fromkeys(BOT_OFF, 0), "model_provider": "Local LLM", "model": "medmo-8b-fp8", "bot_functions": []}
# Password field spelling is discovered from the installed DocType, never guessed.
OPENAI_KEYS = {"api_key", "openai_api_key"}
STAFF_ROLES = {"System Manager", "Instructor", "Moderator", "Course Creator", "Batch Evaluator", "Academics User", "Education Manager", "Raven Admin"}
_PERSONAL_REGISTRY=json.loads((Path(__file__).resolve().parents[2]/'bridge/endpoint_contracts.json').read_text())
PERSONAL_METHODS={row['route']:row['target'] for row in _PERSONAL_REGISTRY['native_aliases']}
PERSONAL_EXTENSIONS=_PERSONAL_REGISTRY['native_extensions']
PERSONAL_AFTER=_PERSONAL_REGISTRY['native_after_request']
PERSONAL_AUTH=_PERSONAL_REGISTRY['native_auth_hooks']
SPA_LOADER_HOOK = "raven_chat_bridge.ui_bootstrap.after_request"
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
            if any(item.startswith(prefixes) and not (hook == "after_request" and item in PERSONAL_AFTER)
                   for item in flatten_strings(hooks[hook])):
                failures.append("legacy_hook_" + hook)
        loader_hooks = hooks["after_request"]
        if not isinstance(loader_hooks, list) or loader_hooks.count(SPA_LOADER_HOOK) != 1:
            failures.append("runtime_spa_loader_hook")
        methods = hooks["override_whitelisted_methods"]
        classes = [hooks[key] for key in ("override_doctype_class", "extend_doctype_class")]
        if (not isinstance(methods, dict) or any(not isinstance(value, dict) for value in classes)
                or not isinstance(hooks["after_request"], list) or not hook_tree_valid(hooks)):
            failures.append("effective_hooks_evidence_invalid")
        else:
            personal_methods=PERSONAL_METHODS
            for method,target in methods.items():
                values=[target] if isinstance(target,str) else target
                if method in personal_methods:
                    if values!=[personal_methods[method]]:failures.append('legacy_channel_override')
                elif any(str(item).startswith('raven_chat_bridge.personal_') for item in (values if isinstance(values,list) else [])):
                    failures.append('unreviewed_personal_override')
            for method,target in personal_methods.items():
                if methods.get(method) not in (target,[target]):failures.append('runtime_personal_override_missing')
            for doctype,targets in PERSONAL_EXTENSIONS.items():
                actual=hooks['extend_doctype_class'].get(doctype)
                if actual not in (targets,targets[0]):failures.append('unreviewed_personal_class_extension')
            for group in ('override_doctype_class','extend_doctype_class'):
                for doctype,targets in hooks[group].items():
                    for target in flatten_strings(targets):
                        if target.startswith('raven_chat_bridge.personal_') and not (
                            group=='extend_doctype_class' and target in PERSONAL_EXTENSIONS.get(doctype,[])):
                            failures.append('unreviewed_personal_class_extension')
            for value in classes:
                actual=value.get('Raven Message')
                if actual and actual not in (PERSONAL_EXTENSIONS['Raven Message'],PERSONAL_EXTENSIONS['Raven Message'][0]):
                    failures.append('legacy_message_class_wrapper')
            for target in PERSONAL_AFTER:
                if hooks['after_request'].count(target)!=1:failures.append('runtime_personal_after_request')
            auth=hooks.get('auth_hooks')
            if not isinstance(auth,list) or any(auth.count(target)!=1 for target in PERSONAL_AUTH) or any(
                    target.startswith('raven_chat_bridge.') and target not in PERSONAL_AUTH for target in (auth or []) if isinstance(target,str)):
                failures.append('runtime_personal_auth_fence')
    evidence=status.get('personal_hook_evidence')
    expected_event='raven_chat_bridge.personal_native_adapters.doc_event'
    expected_permission='raven_chat_bridge.personal_native_adapters.permission'
    if not isinstance(evidence,dict):
        failures.append('personal_hook_evidence_missing')
    else:
        for doctype in ('Raven Bot','Raven User','Raven Channel','Raven Channel Member','Raven Message'):
            perms=evidence.get('has_permission',{}).get(doctype)
            if not isinstance(perms,list) or perms.count(expected_permission)!=1 or perms[-1]!=expected_permission:
                failures.append('personal_permission_order')
            for event in ('before_validate','before_insert','before_save','on_trash'):
                targets=evidence.get('doc_events',{}).get(doctype,{}).get(event)
                targets=[targets] if isinstance(targets,str) else targets
                if not isinstance(targets,list) or targets.count(expected_event)!=1:
                    failures.append('personal_doc_event_missing')
    full_auth = status.get('full_auth')
    if full_auth is not None:
        fields = {'configured','enabled','implemented_scope','full_capabilities_ready','on_session_creation','on_logout','user_events'}
        if (not isinstance(full_auth,dict) or set(full_auth)!=fields
                or type(full_auth.get('configured')) is not bool or type(full_auth.get('enabled')) is not bool
                or full_auth.get('implemented_scope')!='native-auth-only' or full_auth.get('full_capabilities_ready') is not False):
            failures.append('full_auth_scope_invalid')
        else:
            for hook,target in {'on_session_creation':'raven_chat_bridge.full_sessions.on_session_creation',
                                'on_logout':'raven_chat_bridge.full_sessions.on_logout'}.items():
                values=full_auth[hook]
                if not isinstance(values,list) or values.count(target)!=1 or any(
                    isinstance(value,str) and value.startswith('raven_chat_bridge.full_') and value!=target for value in values):
                    failures.append('full_auth_native_hook_invalid')
            if not isinstance(full_auth['user_events'],dict) or set(full_auth['user_events'])!={'on_update','on_trash'}:
                failures.append('full_auth_user_hook_invalid')
            else:
                for values in full_auth['user_events'].values():
                    values=[values] if isinstance(values,str) else values
                    target='raven_chat_bridge.full_sessions.revoke_user'
                    if not isinstance(values,list) or values.count(target)!=1:
                        failures.append('full_auth_user_hook_invalid')
    return sorted(set(failures))


def is_reference_card(message: dict) -> bool:
    if any(message.get(key) for key in ("file", "content", "image", "link_preview")):
        return False
    try:
        card = json.loads(message.get("text", ""))
        if not isinstance(card, dict) or set(card) != {"type", "answer_id", "job_id", "status"}:
            return False
        if card["type"] != "assistant_answer_reference" or card["status"] != "ready":
            return False
        return all(str(UUID(card[key])) == card[key] for key in ("answer_id", "job_id"))
    except (TypeError, ValueError, AttributeError):
        return False


def verify_students(admin, students: list, samples: list[dict], bot: dict, allowed_roles: list[str], *, generation_enabled=True) -> list[str]:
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
        if not own:
            failures.append(label + "_own_history_missing")
        own_message = api.get("Raven Message", sample["message"])
        if own_message.get("channel_id") != sample["channel"]:
            failures.append(label + "_own_message_binding")
        other = samples[1 - index]
        for doctype, name in (("Raven Channel", other["channel"]), ("Raven Message", other["message"])):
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
        # An explicitly identified negative student may be silent when native
        # authorization refuses submission before any backend job is created.
        expect_bot = not (generation_enabled is False and sample.get("expect_bot_message") is False)
        if not latest and expect_bot:
            failures.append(label + "_bot_message_missing")
        elif latest:
            message = api.get("Raven Message", latest[0]["name"])
            unavailable = (generation_enabled is False and message.get('text') == 'المساعد غير متاح حاليًا'
                and message.get('content') in (None, '', 'المساعد غير متاح حاليًا')
                and not any(message.get(key) for key in ('file', 'image', 'link_preview')))
            if (message.get("bot") != bot["raven_user"] or message.get("is_bot_message") != 1
                    or message.get("channel_id") != sample["channel"] or not (is_reference_card(message) or unavailable)):
                failures.append(label + "_plaintext_or_invalid_reference_card")
        # The positive owner read above proves this negative control exists.
        if own_message.get("name") != sample["message"]:
            failures.append(label + "_message_sample_binding")
    return sorted(set(failures))
