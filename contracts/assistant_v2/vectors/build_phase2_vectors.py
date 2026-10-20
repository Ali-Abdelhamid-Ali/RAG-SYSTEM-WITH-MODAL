"""Reproducible TEST-only Phase-2 metadata; no payloads, keys or network."""
from __future__ import annotations

import json
from pathlib import Path

from contracts.assistant_v2.phase2 import (
    PHASE2_REVISION,
    PHASE2_SCHEMA_MODELS,
    REFUSAL_REASONS,
    Phase2PromptManifest,
    phase2_dependency_hash,
)
from contracts.assistant_v2.rules import sha256

DEST = Path(__file__).parent
NOW = 1_792_361_600_000


def records() -> dict:
    legacy = json.loads((DEST / "valid.json").read_text())
    base = next(v["value"] for v in legacy if v["schema"] == "prompt_manifest")
    binding = base["binding"]
    scope = {"site": binding["site"], "owner_pseudonym": binding["owner_pseudonym"],
             "channel_id": binding["channel_id"], "thread_id": "TEST-thread-a"}
    resource = {"kind": "private", "site": scope["site"], "owner_pseudonym": scope["owner_pseudonym"],
                "resource_id": "TEST-private-a", "resource_version": 1}
    retained = {"created_at_ms": NOW, "expires_at_ms": NOW + 86_400_000}
    private = {**retained, "resource": resource, "visibility": "owner-only", "source_digest": sha256(b"TEST-private-pdf"),
               "byte_length": 1024, "page_count": 1, "media_type": "application/pdf", "generation": 1}
    image = {**retained, "dependency_id": "TEST-image-a", "resource": {**resource, "resource_id": "TEST-image-resource-a"},
             "file_id": "TEST-native-file-a", "file_revision": 1, "source_digest": sha256(b"TEST-original-image"),
             "digest": sha256(b"TEST-reencoded-image"), "source_byte_length": 1024, "byte_length": 768,
             "source_width": 4000, "source_height": 3000, "width": 2000, "height": 1500,
             "media_type": "image/jpeg", "reencoded": True, "exif_stripped": True, "animated": False}
    entry = {**retained, "dependency_id": "TEST-history-a", "source_id": "TEST-prior-source-a", "source_revision": 1,
             "role": "assistant", "digest": sha256(b"TEST-history"), "token_count": 200, "byte_length": 800,
             "derived_from": ["TEST-private-chunk-a"]}
    summary = {**entry, "dependency_id": "TEST-summary-a", "source_id": "TEST-summary-source-a", "role": "summary",
               "digest": sha256(b"TEST-summary"), "derived_from": [entry["dependency_id"]]}
    history = {"scope": scope, "entries": [entry, summary]}
    fact = {**retained, "fact_id": "TEST-fact-a", "version": 1, "scope": scope, "digest": sha256(b"TEST-fact"),
            "derived_from": [summary["dependency_id"]], "approved": True, "revocation_revision": 1, "revoked_at_ms": None}
    choice = {"course_id": "course-a", "chapter_id": "TEST-chapter-a", "lesson_id": "lesson-a",
              "private_resource_ids": [resource["resource_id"]]}
    selection = {"scope": scope, "revision": 1, "choice": choice, "private_resources": [resource]}
    inputs = {"contract": PHASE2_REVISION, "binding": binding, "thread_id": scope["thread_id"], "course_id": "course-a", "profile": "extended",
              "capabilities": dict.fromkeys(REFUSAL_REASONS, True), "private_resources": [private], "images": [image],
              "history": history, "memory_facts": [fact], "selection": selection}
    dependencies = [{**base["dependencies"][0], "dependency_id": binding["source_id"]}, base["dependencies"][1],
                    {"dependency_id": "TEST-private-chunk-a", "kind": "chunk", "digest": sha256(b"TEST-private-chunk"),
                     "version": 1, "resource": resource},
                    {"dependency_id": image["dependency_id"], "kind": "image", "digest": image["digest"],
                     "version": 1, "resource": image["resource"]},
                    *[{"dependency_id": e["dependency_id"], "kind": "summary" if e["role"] == "summary" else "history",
                       "digest": e["digest"], "version": e["source_revision"], "derived_from": e["derived_from"]}
                      for e in history["entries"]],
                    {"dependency_id": fact["fact_id"], "kind": "memory", "digest": fact["digest"], "version": fact["version"],
                     "derived_from": fact["derived_from"]}]
    manifest = {"contract": PHASE2_REVISION, "inputs": inputs, "dependencies": dependencies,
                # Explicit synthetic pin; never a real deployed tokenizer or credential.
                "pins": {**base["pins"], "tokenizer_digest": "0" * 64}, "deployment": base["deployment"], "assembled_prompt_digest": sha256(b"TEST-phase2-prompt")}
    values = {
        "phase2_inputs": inputs, "phase2_prompt_manifest": manifest,
        "phase2_client_submission": {"question": "Synthetic TEST question", "selection": choice, "expected_selection_revision": 1},
        "phase2_private_resource": private, "phase2_image": image, "phase2_history_window": history,
        "phase2_memory_fact": fact,
        "phase2_memory_revocation": {"scope": scope, "fact_id": fact["fact_id"], "revocation_revision": 2,
                                     "generation": 2, "reason": "forgotten", "occurred_at_ms": NOW + 1000},
        "phase2_selection_revision": selection,
        "phase2_refusal": {"contract": PHASE2_REVISION, "feature": "selection", "code": "stale_revision",
                           "request_id": "TEST-request-a", "retryable": False},
    }
    valid = [{"name": name, "schema": name, "value": PHASE2_SCHEMA_MODELS[name].model_validate(value).model_dump(mode="json")}
             for name, value in values.items()]
    valid.append({"name": "extended-defaults-off", "schema": "phase2_inputs", "value": {
        "contract": PHASE2_REVISION, "binding": binding, "thread_id": scope["thread_id"], "course_id": "course-a"}})
    negative = []

    def deny(name, schema, path, value, code="invalid_contract", structural=True, op="set"):
        negative.append({"name": name, "base": schema, "schema": schema, "changes": [
            {"op": op, "path": path, "value": value}], "code": code, "structural": structural})

    for key in ("owner", "owner_user_id", "owner_pseudonym"):
        deny("client-" + key, "phase2_client_submission", [key], scope["owner_pseudonym"], "client_owner_forbidden")
        deny("picker-" + key, "phase2_client_submission", ["selection", key], scope["owner_pseudonym"], "client_owner_forbidden")
    for key, value in (("byte_length", 26_214_401), ("page_count", 201), ("visibility", "public")):
        deny("private-" + key, "phase2_private_resource", [key], value)
    for key, value in (("byte_length", 5_242_881), ("source_byte_length", 5_242_881), ("reencoded", False),
                       ("exif_stripped", False), ("animated", True), ("digest", "bad"), ("file_url", "https://forbidden.invalid")):
        deny("image-" + key, "phase2_image", [key], value)
    deny("image-decoded-bomb", "phase2_image", ["source_height"], 3001, "size_limit", False)
    deny("image-output-pixels", "phase2_image", ["height"], 6001, "size_limit", False)
    deny("image-wrong-file-revision", "phase2_image", ["file_revision"], 2, "dependency_mismatch", False)
    for feature in REFUSAL_REASONS:
        deny("disabled-" + feature, "phase2_inputs", ["capabilities", feature], False, "profile_disabled", False)
    deny("omitted-capabilities", "phase2_inputs", ["capabilities"], None, "profile_disabled", False, "delete")
    deny("coerced-capability", "phase2_inputs", ["capabilities", "history"], "true")
    deny("cross-owner-private", "phase2_inputs", ["private_resources", 0, "resource", "owner_pseudonym"], "TEST-foreign", "not_authorized", False)
    deny("cross-thread-memory", "phase2_inputs", ["memory_facts", 0, "scope", "thread_id"], "TEST-foreign", "not_authorized", False)
    deny("cross-channel-history", "phase2_inputs", ["history", "scope", "channel_id"], "TEST-foreign", "not_authorized", False)
    deny("cross-site-image", "phase2_inputs", ["images", 0, "resource", "site"], "foreign.invalid", "not_authorized", False)
    deny("cross-thread-selection", "phase2_inputs", ["selection", "scope", "thread_id"], "TEST-foreign", "not_authorized", False)
    deny("revoked-fact", "phase2_inputs", ["memory_facts", 0, "revoked_at_ms"], NOW, "memory_revoked", False)
    deny("memory-ttl", "phase2_memory_fact", ["expires_at_ms"], NOW + 30 * 86400 * 1000 + 1, "deadline_exceeded", False)
    deny("memory-unapproved", "phase2_memory_fact", ["approved"], False)
    deny("memory-untracked", "phase2_memory_fact", ["derived_from"], [])
    deny("history-token-window", "phase2_history_window", ["entries", 0, "token_count"], 2048, "history_window_limit", False)
    deny("history-byte-window", "phase2_history_window", ["entries", 0, "byte_length"], 32768, "history_window_limit", False)
    deny("history-message-window", "phase2_history_window", ["entries"], [entry] * 9)
    deny("history-untracked-answer", "phase2_history_window", ["entries", 0, "derived_from"], [], "dependency_mismatch", False)
    deny("lesson-without-chapter", "phase2_client_submission", ["selection", "chapter_id"], None, "invalid_contract", False)
    deny("picker-owner-tuple", "phase2_client_submission", ["selection", "private_resources"], [resource], "client_owner_forbidden")
    deny("selection-unresolved-private", "phase2_selection_revision", ["private_resources"], [], "dependency_mismatch", False)
    deny("missing-ancestor", "phase2_prompt_manifest", ["dependencies", 6, "derived_from"], ["TEST-missing"], "dependency_mismatch", False)
    deny("summary-cycle", "phase2_prompt_manifest", ["dependencies", 5, "derived_from"], ["TEST-fact-a"], "dependency_mismatch", False)
    deny("image-substitution", "phase2_prompt_manifest", ["dependencies", 3, "digest"], sha256(b"wrong-image"), "dependency_mismatch", False)
    deny("dropped-history", "phase2_prompt_manifest", ["dependencies", 4], None, "dependency_mismatch", False, "delete")
    deny("untracked-summary", "phase2_prompt_manifest", ["dependencies", 5, "dependency_id"], "TEST-foreign-summary", "dependency_mismatch", False)
    deny("selection-course-swap", "phase2_prompt_manifest", ["inputs", "selection", "choice", "course_id"], "TEST-other-course", "not_authorized", False)
    deny("private-version-swap", "phase2_prompt_manifest", ["dependencies", 2, "resource", "resource_version"], 2, "dependency_mismatch", False)
    deny("derived-ttl-extension", "phase2_prompt_manifest", ["inputs", "memory_facts", 0, "expires_at_ms"], NOW + 86_400_001, "deadline_exceeded", False)
    deny("colliding-input-ids", "phase2_inputs", ["memory_facts", 0, "fact_id"], image["dependency_id"], "dependency_mismatch", False)
    deny("unknown-revision", "phase2_inputs", ["contract"], "assistant-v2-phase2-unknown")
    deny("unknown-refusal", "phase2_refusal", ["code"], "free-form-exception")
    deny("wrong-feature-refusal", "phase2_refusal", ["code"], "image_not_sanitized", "invalid_contract", False)
    return {"revision": PHASE2_REVISION, "valid": valid, "negative": negative,
            "manifest_hash": phase2_dependency_hash(Phase2PromptManifest.model_validate(manifest))}


def main() -> None:
    (DEST / "phase2.json").write_text(json.dumps(records(), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
