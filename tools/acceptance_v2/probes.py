"""Named, content-free preflight clauses and the transport-only retry boundary."""
from __future__ import annotations

from http.client import HTTPException

from tools.acceptance_v2.transport import Refused, delete_capability
from tools.raven_linkage.client import RestError

LINKAGE_EXPECTED = {"profile": "a0", "raven_version": "3.0.0", "bot_ready": True, "native_dispatch_blocked": True,
    "native_ai_dispatch_disabled": True, "control_queue": "ai_chat", "files_queue": "assistant_files",
    "vault_mode": True, "fallback_enabled": False, "stream_enabled": False, "shared_cache_enabled": False,
    "facade_enabled": False, "public_entry_enabled": False, "tracing_enabled": False,
    "reference_card_format": "assistant-reference-v1"}
LINKAGE_FLAGS = ("assistant_generation_enabled", "assistant_general_answer_enabled", "assistant_view_enabled", "assistant_library_push_enabled")


def transport_failure(exc):
    """Retry network/HTTP failures, never parsing, validation or policy refusals."""
    return (isinstance(exc, (OSError, HTTPException, RestError))
        or isinstance(exc, Refused) and str(exc) in {"transport_unavailable", "required_hook_or_request_unavailable"})


def linkage(body):
    status = body.get("message")
    if not isinstance(status, dict):
        return {"message_object": False}
    flags = status.get("flags", {})
    if not isinstance(flags, dict):
        return {"flags_object": False}
    mode = status.get("authorization_mode")
    coverage = flags.get("assistant_policy_lock_coverage")
    return {**{k: type(status.get(k)) is type(v) and status[k] == v for k, v in LINKAGE_EXPECTED.items()},
        "service_bot_names": status.get("service_bot_names") == [status.get("service_bot")],
        "service_bot_present": bool(status.get("service_bot")),
        "authorization_mode_coverage": (mode == "fresh_reads" and coverage is False) or (mode == "policy_locks" and coverage is True),
        **{k: flags.get(k) is True for k in LINKAGE_FLAGS}}


def settings(body):
    data = body.get("data")
    if not isinstance(data, dict):
        return {"data_object": False}
    return {**{k: data.get(k) in (0, False, "0") for k in ("enable_openai_services", "enable_ai_integration", "enable_local_llm")},
        "local_llm_api_url_empty": not data.get("local_llm_api_url")}


def gateway(body, context):
    pools = body.get("pools")
    return {"status_ready": body.get("status") == "ready", "verified": body.get("verified") is True,
        "deployment": body.get("deployment") == context["deployment"],
        "pools_present": isinstance(pools, dict) and bool(pools),
        "pool_health": isinstance(pools, dict) and all(isinstance(p, dict) and p.get("upstream") == "ready"
            and p.get("circuit") == "closed" for p in pools.values())}


def capabilities(body, context, *, live_delete, hooks):
    observed_hooks = body.get("hooks", [])
    return {"schema": body.get("schema") == "acceptance-v2-evidence",
        "schema_version": type(body.get("schema_version")) is int and body["schema_version"] == 2,
        "hooks": isinstance(observed_hooks, list) and all(h in observed_hooks for h in hooks),
        "release_commit": body.get("release_commit") == context["release_commit"],
        "content_free": body.get("content_free") is True,
        "delete_capability": not live_delete or delete_capability(body, context)}


def preflight_validators(context, *, live_delete, hooks):
    return [
        ("linkage", "linkage", linkage), ("raven_openai_off", "settings", settings),
        ("gateway_ready", "gateway_ready", lambda r: gateway(r, context)),
        ("retrieval_ready", "retrieval_ready", lambda r: {"status_ready": r.get("status") == "ready",
            "manifest_sha256": r.get("manifest_sha256") == context["retrieval_manifest_sha256"]}),
        ("api_ready", "api_ready", lambda r: {"status_ready": r.get("status") == "ready"}),
        ("evidence_hooks", "capabilities", lambda r: capabilities(r, context, live_delete=live_delete, hooks=hooks)),
    ]
