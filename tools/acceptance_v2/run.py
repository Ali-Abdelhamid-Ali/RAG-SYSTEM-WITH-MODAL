"""python tools/acceptance_v2/run.py --dry-run --output /tmp/acceptance-unique"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scr.gpu_modal.manifest import load_manifest  # noqa: E402
from tools.acceptance_v2.harness import Harness, Journal, canonical, digest, is_digest, make_context, plan_questions, private_capture_directory  # noqa: E402
from tools.acceptance_v2.transport import TRANSPORT_ERRORS, Live, Refused, Replay  # noqa: E402

FIXTURE = Path(__file__).with_name("fixtures") / "happy.json"
OPERATIONS = {
    "linkage", "settings", "gateway_ready", "retrieval_ready", "api_ready", "capabilities", "identity_a", "identity_b",
    "canary_state", "index", "post_a", "chain", "native_chain", "modal_execution", "view_a", "post_b", "negative_b", "view_b",
    "post_revoke", "revocation_barrier", "revocation_state", "view_revoked_a", "post_failure", "failure", "hygiene", "purge",
    "card_a", "edit_a", "lifecycle",
}
RESOURCES = {"LMS Course", "Course Chapter", "Course Lesson", "File", "LMS Enrollment", "Student", "User"}
NATIVE_OPERATIONS = {"linkage", "settings", "identity_a", "identity_b", "view_a", "view_b", "view_revoked_a", "native_chain", "canary_state", "revocation_state", "card_a", "edit_a"}


def validate_plan(plan):
    if "private_capture_dir" in plan and (not isinstance(plan["private_capture_dir"], str) or not plan["private_capture_dir"].strip()):
        raise Refused("invalid_private_capture_dir")
    if (not isinstance(plan.get("questions", {}), dict)
            or set(plan.get("questions", {})) - {"grounded", "general", "negative", "negative_custom"}):
        raise Refused("invalid_question_lists")
    for mode in ("grounded", "general", "negative", "negative_custom"):
        questions = plan_questions(plan, mode)
        if (mode in plan.get("questions", {}) and not isinstance(plan["questions"][mode], list)
                or not isinstance(questions, list) or len(questions) > 20
                or any(not isinstance(q, str) or not q.strip() or len(q) > 8000 for q in questions)
                or mode in plan.get("questions", {}) and not questions):
            raise Refused("invalid_question_lists")
    custom = bool(plan_questions(plan, "negative_custom"))
    optional = {"post_negative_custom", "negative_custom"} if custom else set()
    if custom:
        request = plan["operations"].get("negative_custom", {})
        baseline = plan["operations"].get("negative_b", {})
        if (request.get("target") != baseline.get("target") or request.get("path") != baseline.get("path")
                or request.get("params") != {"source_id": "${source_negative_custom}",
                    "source_revision": "${source_negative_custom_revision}"}
                or request.get("claims") != {"owner_pseudonym": "${owner_a}", "channel_id": "${channel_a}"}):
            raise Refused("custom_negative_contract_invalid")
    if (plan.get("schema") != "acceptance-v2-plan" or type(plan.get("schema_version")) is not int
            or plan["schema_version"] != 2 or set(plan["operations"]) != OPERATIONS | optional
            or not re.fullmatch(r"[0-9a-f]{40}", plan["context"]["release_commit"])
            or not is_digest(plan.get("owner_approval_sha256")) or not is_digest(plan["context"]["retrieval_manifest_sha256"])):
        raise Refused("invalid_reviewed_plan")
    if not all(plan.get(k) for k in ("canary", "revoke", "restore_enrollment", "cleanup")):
        raise Refused("lifecycle_actions_required")
    for name, request in plan["operations"].items():
        if name.startswith("post_"):
            role = "student_b" if name == "post_b" else "student_a"
            if (request["target"] != role or request["method"] != "POST" or request["path"] != "/api/resource/Raven%20Message"
                    or request["data"].get("text") != "${question}"
                    or request["data"].get("channel_id") != ("${channel_b}" if role == "student_b" else "${channel_a}")):
                raise Refused("student_post_contract_invalid")
        elif name in {'view_a', 'view_b', 'view_revoked_a'}:
            if request['method'] != 'POST':
                raise Refused('native_view_requires_post')
        elif name == "edit_a":
            if (request["target"] != "student_a" or request["method"] != "PUT"
                    or request["path"] != "/api/resource/Raven%20Message/${source_a}"
                    or request.get("data") != {"text": "${edited_question}"}):
                raise Refused("native_edit_contract_invalid")
        elif request["method"] != "GET":
            raise Refused("evidence_must_be_read_only")
        if name not in NATIVE_OPERATIONS and not name.startswith("post_"):
            if request["target"] not in {"api", "gateway", "retrieval", "evidence", "modal_audit"}:
                raise Refused("invalid_evidence_target")
    fixed = {
        "linkage": ("admin", "/api/method/raven_chat_bridge.commissioning.linkage_status"),
        "settings": ("admin", "/api/resource/Raven%20Settings/Raven%20Settings"),
        "identity_a": ("student_a", "/api/method/frappe.auth.get_logged_user"),
        "identity_b": ("student_b", "/api/method/frappe.auth.get_logged_user"),
        "view_a": ("student_a", "/api/method/raven_chat_bridge.vault.view_answer"),
        "view_b": ("student_b", "/api/method/raven_chat_bridge.vault.view_answer"),
        "view_revoked_a": ("student_a", "/api/method/raven_chat_bridge.vault.view_answer"),
        "card_a": ("student_a", "/api/resource/Raven%20Message/${card_id}"),
    }
    for key, (target, path) in fixed.items():
        if plan["operations"][key]["target"] != target or plan["operations"][key]["path"] != path:
            raise Refused("native_operation_contract_invalid")
    if any(plan["operations"][key]["target"] != "admin" for key in ("native_chain", "canary_state", "revocation_state")):
        raise Refused("native_evidence_must_be_read_by_operator")
    for key in ("canary", "revoke", "restore_enrollment", "cleanup"):
        for action in plan[key]:
            request = action["request"]
            parts = unquote(request["path"]).split("/")
            if (request["target"] != "admin" or len(parts) not in (4, 5) or parts[1:3] != ["api", "resource"]
                    or parts[3] not in RESOURCES or request["method"] not in {"GET", "POST", "PUT", "DELETE"}):
                raise Refused("unsafe_lifecycle_request")
            if request["method"] == "DELETE" and action.get("capture"):
                raise Refused("delete_has_no_document_capture")
            proof = action.get("delete_evidence")
            if proof is not None:
                evidence = proof.get("request", {})
                if (request["method"] != "DELETE" or evidence.get("method") != "GET"
                        or evidence.get("target") != "evidence" or not proof.get("resource")
                        or not evidence.get("path", "").startswith("/v2/")
                        or any(c in evidence["path"] for c in ("?", "#", ".."))):
                    raise Refused("unsafe_delete_evidence")
            readback = action.get("reconcile")
            if readback is not None:
                probe = readback.get("request", {})
                if (request["method"] not in {"POST", "PUT"} or probe.get("method") != "GET"
                        or probe.get("target") != "admin" or not readback.get("expected")
                        or probe.get("path") != request["path"]):
                    raise Refused("unsafe_canary_reconciliation")
            # Existing students are reused; the harness never creates credentials,
            # sends welcome mail, changes roles or deletes a native user.
            if parts[3] in {"Student", "User"} and request["method"] != "GET":
                raise Refused("students_must_be_preprovisioned")


def validate_live_recovery(plan):
    """Before any network/write, require evidence and recovery for live actions."""
    for group in ("canary", "revoke", "restore_enrollment", "cleanup"):
        for action in plan[group]:
            method = action["request"]["method"]
            if method == "DELETE" and not action.get("delete_evidence"):
                raise Refused("delete_evidence_required")
            if method in {"POST", "PUT"} and not action.get("reconcile"):
                raise Refused("canary_reconciliation_required")


def deployment_projection(manifest):
    return {key: manifest.runtime_image_digest if key == "image_digest" else getattr(manifest, key) for key in (
        "app_name", "deployment_id", "workspace", "model_id", "content_manifest_sha256", "tokenizer_sha256",
        "image_digest", "template_digest", "policy_version", "policy_digest", "compute_region", "routing_region",
        "approval_version", "cold_start_policy", "cold_start_approval_version",
        "gpu", "min_containers", "max_containers", "buffer_containers", "target_concurrency", "max_concurrency")}


def main(argv=None):
    parser = argparse.ArgumentParser(description="A0 acceptance; fixtures never prove production acceptance")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True, help="new private directory, never reused")
    parser.add_argument("--private-capture-dir", type=Path, help="external directory for private Vault-view diagnostics")
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args(argv)
    journal = None
    try:
        manifest_path = args.manifest or (FIXTURE.with_name("manifest.toml") if args.dry_run else Path("infrastructure/modal/manifest.toml"))
        if not 0 < args.timeout <= 900:
            raise Refused("invalid_timeout")
        if args.dry_run:
            fixture = json.loads(args.fixture.read_bytes())
            plan = json.loads(args.plan.read_bytes()) if args.plan else fixture["plan"]
            transport = Replay(fixture["records"])
            manifest_sha = digest(canonical(plan["context"]["deployment"]))
        else:
            if not args.plan:
                raise Refused("live_requires_reviewed_plan")
            plan = json.loads(args.plan.read_bytes())
            transport = Live(plan["targets"])
            manifest_sha = digest(manifest_path.read_bytes())
        validate_plan(plan)
        context = make_context(plan)
        capture_value = args.private_capture_dir or plan.get("private_capture_dir") or os.environ.get("ACCEPTANCE_PRIVATE_CAPTURE_DIR")
        capture_dir = private_capture_directory(capture_value)
        journal = Journal(args.output, mode="fixture" if args.dry_run else "live", run_id=context["run_id"],
            site=context["site"], commit=context["release_commit"], manifest_sha256=manifest_sha, plan_sha256=digest(canonical(plan)))
        if not args.dry_run:
            if plan.get("synthetic") is not False:
                raise Refused("synthetic_plan_forbidden_live")
            manifest = load_manifest(manifest_path)
            manifest.require_ready()
            if manifest.target_concurrency != 1 or manifest.max_concurrency != 1 or manifest.profile != "production":
                raise Refused("pilot_concurrency_must_be_one")
            if context["deployment"] != deployment_projection(manifest):
                raise Refused("plan_manifest_mismatch")
            if any(plan["targets"][role]["origin"] != "https://motc.albasarcamp.org" for role in ("admin", "student_a", "student_b")):
                raise Refused("live_site_mismatch")
            if not all(plan["targets"][role].get("keyring_file") for role in ("evidence", "modal_audit")):
                raise Refused("live_evidence_requires_hmac")
            if any(config.get("keyring_file") and not config.get("response_keyring_file") for config in plan["targets"].values()):
                raise Refused("response_keyring_required")
            validate_live_recovery(plan)
        report = Harness(plan, transport, journal, context, manifest_path=manifest_path, timeout=args.timeout,
            private_capture_dir=capture_dir).run()
    except TRANSPORT_ERRORS as exc:
        if journal:
            journal.probe_detail("configuration", exc=exc)
            journal.check("configuration", False, "configuration_refused")
            report = journal.finish()
        else:
            print("FAIL — تعذر بدء التشغيل: ملف إعداد غير صالح أو مجلد إخراج موجود.", file=sys.stderr)
            return 2
    print(f"{report['status']} — نجح {report['passed']}، فشل {report['failed']}؛ قبول الإنتاج: "
          + ("نعم" if report["production_accepted"] else "لم يُثبت")
          + f"؛ تفاصيل v2: نجح {report['detail_counts']['passed']}، فشل {report['detail_counts']['failed']}")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
