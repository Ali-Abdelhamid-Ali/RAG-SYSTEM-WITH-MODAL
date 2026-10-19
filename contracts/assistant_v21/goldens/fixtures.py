"""Synthetic public fixtures; no real users, channels, files, keys or content."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

D = "0" * 64
E = "1" * 64
U = "10000000-0000-4000-8000-000000000001"
V = "20000000-0000-4000-8000-000000000002"
W = "30000000-0000-4000-8000-000000000003"
NOW = 10_000
F = {"contract": "assistant-v2.1", "profile": "full-r1"}
ROOT = Path(__file__).resolve().parents[3]


def owner():
    return json.loads((ROOT / "contracts/assistant_v21/goldens/owner.json").read_text())


def conversation():
    return {"owner": owner(), "conversation_id": V, "conversation_version": 1,
            "root_message_id": "synthetic-root", "channel_id": "synthetic-thread",
            "native_kind": "ordinary-private-dm-thread", "is_ai_thread": False, "thread_bot": None}


def binding():
    return {"limits": limits(), "conversation": conversation(), "job_id": W, "source_id": "synthetic-question", "source_revision": 1,
            "selection_id": U, "selection_version": 1, "submission_session_epoch": 1,
            "native_turn_authority_id": "synthetic-turn"}


def session(epoch=1):
    return {"owner": owner(), "session_epoch": epoch, "family_id": V, "authority_id": "synthetic-session",
            "issued_at_ms": NOW - 1, "expires_at_ms": NOW + 60_000}


def academic():
    return {"kind": "academic", "source_kind": "native-pdf", "public_field": None, "canonicalizer_digest": None, "text_codepoint_count": None, "site": owner()["site"], "resource_id": "synthetic-pdf", "resource_version": 1,
            "course_id": "synthetic-course", "chapter_id": "synthetic-chapter", "lesson_id": "synthetic-lesson",
            "placement_id": "synthetic-placement", "native_file_id": "synthetic-file",
            "original_sha256": D, "media_type": "application/pdf", "byte_length": 100, "page_count": 3,
            "catalog_generation": 1}


def private():
    return {"kind": "private", "site": owner()["site"], "owner_pseudonym": owner()["owner_pseudonym"],
            "ownership_version": 1, "resource_id": U, "resource_version": 1, "original_sha256": D,
            "media_type": "application/pdf", "byte_length": 100, "page_count": 3,
            "storage_receipt_id": "synthetic-storage", "original_authority": "own-rag-encrypted-original",
            "native_ownership_ack_id": "synthetic-native-ack"}


def image():
    return {"kind": "question-image", "site": owner()["site"], "owner_pseudonym": owner()["owner_pseudonym"],
            "ownership_version": 1, "resource_id": "synthetic-image", "resource_version": 1,
            "native_file_id": "synthetic-image-file", "source_id": "synthetic-question", "source_revision": 1,
            "original_sha256": hashlib.sha256(b"synthetic-image").hexdigest(), "media_type": "image/png",
            "byte_length": len(b"synthetic-image"), "width": 10, "height": 10, "frame_count": 1,
            "original_authority": "native-private-file"}


def selection(resource=None):
    return {"owner": owner(), "selection_id": U, "selection_version": 1,
            "resources": [resource or academic()], "native_acl_checked_at_ms": NOW - 1,
            "native_authority_id": "synthetic-selection"}


def deployment(role="text-generation"):
    return {"role": role, "modalities": ["image"] if role == "vision" else ["text"], "model_id": "synthetic-model", "model_digest": D, "tokenizer_digest": D,
            "processor_digest": D, "image_digest": D, "deployment_id": "synthetic-" + role,
            "workspace_id": "synthetic-workspace", "region": "synthetic-region", "compute_class": "synthetic-gpu",
            "approval_version": "synthetic-approval", "min_containers": 0, "max_containers": 1,
            "buffer_containers": 0, "max_concurrency": 1, "target_concurrency": 1,
            "load_policy": "on_required_invocation", "prewarm": False, "idle_shutdown_seconds": 60}


def deployments():
    return {**F, "limits": limits(), "deployment_manifest_id": "synthetic-deployments", "roles": [deployment()], "sdk_mapping_digest": D}


def span():
    return {"kind": "pdf-span", "page_start": 1, "page_end": 2, "text_start": 0, "text_end": 5,
            "extracted_text_sha256": D, "parser_digest": D}


def dependency():
    return {"dependency_id": "synthetic-chunk", "kind": "chunk", "digest": D, "version": 1,
            "resource": academic(), "derived_from": [], "span": span()}


def manifest():
    return {**F, "binding": binding(), "intent": "text-answer", "selection": selection(),
            "dependencies": [
                {"dependency_id": "synthetic-question", "kind": "question", "digest": D, "version": 1,
                 "resource": None, "derived_from": [], "span": None}, dependency()],
            "citations": [], "deployments": deployments(), "required_roles": ["text-generation"],
            "template_digest": D, "policy_digest": D, "assembled_prompt_digest": D,
            "consent_version": 1, "forget_revision": 1, "certificate_bundle_digest": hashlib.sha256(json.dumps(bundle(),ensure_ascii=False,sort_keys=True,separators=(",", ":")).encode()).hexdigest()}


def turn():
    return {**F, "domain": "native.turn-authority", "authority_id": "synthetic-turn", "binding": binding(),
            "session": session(), "selection": selection(), "question_sha256": D, "question_byte_length": 5,
            "image_resource_ids": [], "issued_at_ms": NOW - 1, "expires_at_ms": NOW + 20_000, "single_use": True}


def submit():
    return {**F, "domain": "browser.job-submit", "authority_id": "synthetic-turn", "job_id": W,
            "conversation_id": V, "source_id": "synthetic-question", "source_revision": 1,
            "selection_id": U, "selection_version": 1, "request_id": V}


def limits():
    return {"limits_id": "full-r1-limits-1", "pdf_max_bytes": 26_214_400, "pdf_max_pages": 200,
            "image_max_count": 4, "image_max_bytes": 8_388_608, "image_total_bytes": 16_777_216,
            "image_max_pixels": 20_000_000, "control_bytes": 1_048_576, "part_bytes": 1_048_576,
            "part_body_bytes": 2_097_152, "native_part_bytes": 524_288, "native_part_body_bytes": 1_048_576,
            "gateway_part_bytes": 65_536, "gateway_http_body_bytes": 98_304, "staging_max_parts": 400,
            "staging_ttl_ms": 300_000, "staging_upload_window_ms": 30_000, "prompt_max_bytes": 512_000, "inference_body_bytes": 26_214_400,
            "activation": "requires-explicit-full-profile-activation"}


def bundle():
    return {**F, "domain": "prompt.certificates", "binding": binding(), "history": [], "derivations": []}


def staging_receipt(payload_digest="0" * 64):
    return {**F, "domain": "inference.staged-ready", "lease_id": "synthetic-lease", "transfer_id": "synthetic-transfer",
            "binding": binding(), "session_epoch": 1, "fencing_token": 1, "payload_digest": payload_digest,
            "total_bytes": 1, "part_count": 1, "image_verifications": [],
            "validation": "complete-hash-canonical-json-image-decoder-source-binding", "validated_at_ms": NOW - 1,
            "expires_at_ms": NOW + 29999, "no_gpu_started": True}
