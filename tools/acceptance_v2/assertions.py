"""Content-free v2 evidence validators. No collector assertion is trusted as PASS."""
from __future__ import annotations

import json
import re

from contracts.assistant_v2.models import GENERAL_TEMPLATE_DIGEST, GENERAL_TEMPLATE_VERSION, PromptManifest
from contracts.assistant_v2.rules import dependency_hash
from tools.acceptance_v2.transport import unique_object

WARNING = "إجابة عامة غير مستندة إلى مواد الجامعة"
FLOW_CHECKS = ("source_binding", "chain_binding", "fresh_checkpoints", "authorised_retrieval",
    "gateway_binding", "modal_execution", "sealed_result", "receipt_card", "student_a_view")
RELEASES = {"grounded": ("scope", "text-rerank", "generation", "delivery", "view"),
    "general": ("scope", "generation", "delivery", "view")}
DETAILS = (tuple("general." + name for name in FLOW_CHECKS)
    + tuple(f"{mode}.{name}" for mode in RELEASES for name in ("manifest", "status", "card"))
    + tuple(f"revoke.{mode}.{stage}" for mode, stages in RELEASES.items() for stage in stages)
    + ("negative.status", "failure.status", "lifecycle.duplicate", "lifecycle.edit", "lifecycle.restart", "error_log"))
STATUS_KEYS = {"job_id", "channel_id", "source_id", "source_revision", "sequence", "status", "card_id", "answer_id", "answer_mode"}


def status_sequence(evidence, binding, *, terminal, mode="grounded", card_id=None, answer_id=None, started_ms=0, search_cause="retrieval-start"):
    """Check actual published payloads, their durable causes and reconnect snapshot."""
    rows = evidence["events"]
    states = [row["payload"]["status"] for row in rows]
    progress = ["received", "searching", "generating"]
    if terminal == "ready":
        if states != [*progress, "ready"]:
            return False
    elif terminal == "refused":
        if not states or states[-1] != terminal or states[:-1] != progress[:len(states) - 1]:
            return False
    elif terminal == "deferred":
        if states != [*progress, terminal]:
            return False
    else:
        return False
    previous_sequence, previous_time, observed_card = 0, -1, card_id
    causes = {"received": "native-commit", "searching": search_cause, "generating": "gateway-dispatch",
        "ready": "vault-commit", "refused": "native-refusal", "deferred": "upstream-unavailable"}
    for row in rows:
        event = row["payload"]
        if set(event) != STATUS_KEYS or any(event[k] != binding[k] for k in ("job_id", "channel_id", "source_id", "source_revision")):
            return False
        if (type(event["sequence"]) is not int or event["sequence"] <= previous_sequence
                or type(row["committed_at_ms"]) is not int or row["committed_at_ms"] < max(previous_time, started_ms)
                or row["cause"] != causes[event["status"]] or not event["card_id"]):
            return False
        observed_card = observed_card or event["card_id"]
        if event["card_id"] != observed_card or event["answer_mode"] not in {"grounded", mode}:
            return False
        if event["status"] != "ready" and event["answer_id"] is not None:
            return False
        previous_sequence, previous_time = event["sequence"], row["committed_at_ms"]
    last = rows[-1]["payload"]
    if last["answer_mode"] != mode or evidence["reconnect"] != last:
        return False
    if terminal == "ready":
        committed = evidence["vault_committed_at_ms"]
        return (bool(answer_id) and last["answer_id"] == answer_id and type(committed) is int
            and 0 <= committed <= rows[-1]["committed_at_ms"])
    return last["answer_id"] is None


def manifest_evidence(chain, native, context, mode):
    manifest = PromptManifest.model_validate(chain["manifest"])
    question = [d for d in manifest.dependencies if d.kind == "question"]
    deployment, pins = manifest.deployment, manifest.pins
    expected = context["deployment"]
    if (manifest.binding.model_dump(mode="json") != chain["binding"] or manifest.answer_mode != mode
            or len(question) != 1 or question[0].digest != context["question_sha256"]
            or question[0].dependency_id != manifest.binding.source_id or question[0].version != manifest.binding.source_revision
            or question[0].resource is not None or question[0].derived_from
            or dependency_hash(manifest) != chain["gateway"]["dependency_hash"]):
        return False
    for field, value in {"model_id": pins.model_id, "content_manifest_sha256": pins.model_digest,
            "tokenizer_sha256": pins.tokenizer_digest, "image_digest": pins.image_digest,
            "policy_version": pins.policy_version,
            "policy_digest": pins.policy_digest, "workspace": deployment.workspace_id,
            "app_name": deployment.app_id, "deployment_id": deployment.deployment_id,
            "compute_region": deployment.compute_region, "routing_region": deployment.routing_region}.items():
        if value != expected[field]:
            return False
    expected_template = GENERAL_TEMPLATE_DIGEST if mode == "general" else expected["template_digest"]
    if pins.template_digest != expected_template:
        return False
    if mode == "general":
        seal = native["sealed_result"]
        return (len(manifest.dependencies) == 1 and manifest.decision_policy_version == "general-v1"
            and manifest.no_evidence_reason in {"search_no_evidence", "course_no_resources"}
            and manifest.course_id == context["resource"]["course_id"]
            and pins.template_version == GENERAL_TEMPLATE_VERSION and pins.template_digest == GENERAL_TEMPLATE_DIGEST
            and all(node.get(k) == getattr(manifest, k) for node in (seal, chain["result"])
                for k in ("answer_mode", "no_evidence_reason", "decision_policy_version"))
            and chain["result"].get("citations") == [])
    return (any(d.resource is not None for d in manifest.dependencies)
        and all(d.kind in {"question", "chunk", "neighbor"} and (d.resource is None
            or d.resource.model_dump(mode="json") == context["resource"]) for d in manifest.dependencies))


def general_retrieval(chain, context):
    retrieval = chain["retrieval"]
    common = (retrieval.get("dependencies") == [] and retrieval.get("text_reads") == 0
        and retrieval.get("rerank_requests") == 0 and retrieval.get("manifest_sha256") == context["retrieval_manifest_sha256"])
    reason = chain["manifest"]["no_evidence_reason"]
    if reason == "search_no_evidence":
        return common and retrieval.get("search_completed") is True and retrieval.get("tuple_filter") == [context["resource"]]
    if reason == "course_no_resources":
        return (common and retrieval.get("search_completed") is False and retrieval.get("tuple_filter") == []
            and retrieval.get("catalog_complete") is True and retrieval.get("course_authorized") is True)
    return False


def reference_card(data, binding, receipt, mode):
    if data.get("name") != receipt["card_id"] or data.get("channel_id") != binding["channel_id"] or data.get("is_bot_message") != 1:
        return False
    if (data.get("content") not in (None, "", data.get("text"))
            or any(data.get(k) for k in ("file", "image", "attachments", "message_link", "poll_id"))):
        return False
    card = json.loads(data["text"], object_pairs_hook=unique_object)
    base = {"type": "assistant_answer_reference", "answer_id": receipt["vault_id"], "job_id": binding["job_id"], "status": "ready"}
    if mode == "grounded" and card == base:
        return True
    keys = {"type", *STATUS_KEYS} | ({"warning"} if mode == "general" else set())
    return (set(card) == keys and card["type"] == "assistant_question_reference"
        and all(card.get(k) == binding[k] for k in ("job_id", "channel_id", "source_id", "source_revision"))
        and card["answer_id"] == receipt["vault_id"] and card["card_id"] == receipt["card_id"]
        and card["status"] == "ready" and card["answer_mode"] == mode
        and type(card["sequence"]) is int and card["sequence"] > 0
        and (mode != "general" or card["warning"] == WARNING))


def general_view(answer, context):
    text = answer["answer"]
    return (answer.get("answer_mode") == "general" and answer.get("warning") == WARNING
        and answer.get("citations", []) == []
        and not any(context[k] in text for k in ("course_id", "chapter_id", "lesson_id"))
        and re.search(r"https?://|\[[0-9]+\]|(?:Course|Chapter|Lesson):", text, re.IGNORECASE) is None)
