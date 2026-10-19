"""Acceptance state machine. Remote text stays in memory and is never journaled.

The evidence port described in README is deliberately required. Current A0
does not expose it; a live run must fail preflight before writing canary data.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path

from contracts.assistant_v2.models import AcademicTuple, Binding
from tools.acceptance_v2.policy import egress_dry_run
from tools.acceptance_v2.transport import TRANSPORT_ERRORS, Refused

REQUIRED_HOOKS = ["chain", "index", "modal_execution", "negative", "revocation_barrier", "failure", "hygiene", "purge"]
BINDING = ("site", "job_id", "source_id", "source_revision", "owner_pseudonym", "channel_id")
STAGES = ("scope", "text-rerank", "generation")
CHECKS = (
    "linkage", "raven_openai_off", "gateway_ready", "retrieval_ready", "api_ready", "evidence_hooks",
    "student_identities", "canary", "index_ready", "source_binding", "chain_binding", "fresh_checkpoints",
    "authorised_retrieval", "gateway_binding", "modal_execution", "sealed_result", "receipt_card", "student_a_view",
    "student_b_retrieval", "student_b_view", "revocation_barrier", "revoked_a_view", "egress_dry_run",
    "modal_unreachable", "no_plaintext", "tombstone_purge",
)


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode()).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def opaque(value):
    """Keep UUID/hash/platform IDs; pseudonymize native names, emails and labels."""
    if type(value) is int:
        return value
    value = str(value)
    if re.fullmatch(r"[0-9a-f]{32,64}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|(?:fc|ta|ap|co)-[A-Za-z0-9]{12,64}", value):
        return value
    return "ref:" + digest(value)


def pdf_bytes(phrase):
    """One-page ASCII canary PDF, including xref offsets (no external library)."""
    # Escape PDF string delimiters; canary identifiers are approved ASCII labels.
    lines = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in phrase.splitlines()]
    stream = ("BT /F1 12 Tf 14 TL 50 750 Td " + " ".join("(" + line + ") Tj T*" for line in lines) + " ET").encode("ascii")
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>", b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"]
    raw, offsets = b"%PDF-1.4\n", [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(raw))
        raw += str(index).encode() + b" 0 obj\n" + obj + b"\nendobj\n"
    start = len(raw)
    raw += b"xref\n0 6\n0000000000 65535 f \n"
    raw += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    return raw + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()


def at(value, path):
    for key in path.split("."):
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


class Stop(Exception):
    pass


class Journal:
    def __init__(self, output: Path, *, mode, run_id, site, commit, manifest_sha256, plan_sha256):
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.output = output
        self.report = {"schema": "acceptance-v2", "mode": mode, "production_accepted": False,
            "run_id": run_id, "site_ref": opaque(site), "release_commit": commit,
            "manifest_sha256": manifest_sha256, "plan_sha256": plan_sha256,
            "started_at": datetime.now(UTC).isoformat(), "assertions": [], "identifiers": {}}
        self.report["required_engine"] = {"processor": "university-modal", "model_id": "medmo-8b-fp8",
            "app_name": "university-assistant-generation-prod", "gpu": "L4", "min_containers": 1,
            "max_containers": 4, "buffer_containers": 0, "max_concurrency": 1}
        self._stream = os.fdopen(os.open(output / "evidence-journal.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")

    def check(self, name, passed, code="verified"):
        entry = {"assertion": name, "status": "PASS" if passed else "FAIL", "code": code,
            "at": datetime.now(UTC).isoformat()}
        self.report["assertions"].append(entry)
        self._stream.write(json.dumps(entry) + "\n")
        self._stream.flush()
        os.fsync(self._stream.fileno())
        return passed

    def ids(self, group, values):
        safe = {key: opaque(value) for key, value in values.items()}
        self.report["identifiers"][group] = safe
        self._stream.write(json.dumps({"type": "identifiers", "group": group, "values": safe, "at": datetime.now(UTC).isoformat()}) + "\n")
        self._stream.flush()
        os.fsync(self._stream.fileno())

    def finish(self):
        seen = {entry["assertion"] for entry in self.report["assertions"]}
        for name in CHECKS:
            if name not in seen:
                self.check(name, False, "not_executed")
        failures = sum(item["status"] == "FAIL" for item in self.report["assertions"])
        self.report.update(finished_at=datetime.now(UTC).isoformat(), failed=failures,
            passed=len(self.report["assertions"]) - failures, status="FAIL" if failures else "PASS",
            production_accepted=self.report["mode"] == "live" and not failures)
        self._stream.close()
        raw = json.dumps(self.report, ensure_ascii=False, indent=2) + "\n"
        write_private(self.output / "acceptance-report.json", raw)
        lines = ["تقرير قبول محرك الجامعة", "الوضع: " + self.report["mode"],
            "قبول الإنتاج: " + ("نعم" if self.report["production_accepted"] else "لم يُثبت"),
            "النتيجة: " + self.report["status"]]
        lines += [item["status"] + " — " + item["assertion"] + " (" + item["code"] + ")" for item in self.report["assertions"]]
        lines += ["المعرّفات والبصمات: " + json.dumps(self.report["identifiers"], ensure_ascii=False),
            "Manifest SHA256: " + self.report["manifest_sha256"], "Release commit: " + self.report["release_commit"]]
        write_private(self.output / "summary-ar.txt", "\n".join(lines) + "\n")
        return self.report


def write_private(path, text):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


class Harness:
    def __init__(self, plan, transport, journal, context, *, manifest_path, timeout=120, interval=1, sleep=time.sleep, clock=time.monotonic):
        self.plan, self.transport, self.journal, self.context = plan, transport, journal, context
        self.timeout, self.interval, self.sleep, self.clock = timeout, interval, sleep, clock
        self.touched = False
        self.started_ms = context["started_ms"]
        self.manifest_path = manifest_path

    def require(self, name, condition, code="evidence_mismatch"):
        if not self.journal.check(name, bool(condition), "verified" if condition else code):
            raise Stop()

    def call(self, name, *, poll=False, allow_denial=False):
        spec = self.plan["operations"][name]
        deadline = self.clock() + self.timeout
        while True:
            reply = self.transport.send(spec, self.context)
            if allow_denial:
                return reply
            if reply.status == 202 and poll:
                if self.clock() >= deadline:
                    raise Refused("poll_timeout")
                self.sleep(self.interval)
                continue
            if reply.status not in (200, 201):
                raise Refused("required_hook_or_request_unavailable")
            if name in {"native_chain", "canary_state", "revocation_state"}:
                body = reply.body.get("message", reply.body)
                if not isinstance(body, dict):
                    raise Refused("native_evidence_envelope_invalid")
                return body
            return reply.body

    def action(self, spec):
        """Version-specific LMS writes are an explicit, reviewed REST plan."""
        if any(key not in self.context for key in spec.get("if_bound", [])) or any(self.context.get(key) for key in spec.get("unless", [])):
            return {}
        request = spec["request"]
        if request["target"] != "admin" or not request["path"].startswith("/api/resource/"):
            raise Refused("canary_action_not_native_resource")
        if request["method"] not in {"GET", "POST", "PUT", "DELETE"}:
            raise Refused("canary_method_refused")
        # Mark before the send: a network timeout can still have committed.
        self.touched = self.touched or request["method"] != "GET"
        reply = self.transport.send(request, self.context)
        if reply.status not in (200, 201):
            raise Refused("canary_action_failed")
        for key, path in spec.get("capture", {}).items():
            if key in self.context:
                raise Refused("binding_overwrite")
            self.context[key] = at(reply.body, path)
        return reply.body

    def preflight_probe(self, assertion, operation, validate):
        try:
            passed = bool(validate(self.call(operation)))
        except TRANSPORT_ERRORS:
            passed = False
        return self.journal.check(assertion, passed, "verified" if passed else "missing_or_invalid_evidence")

    def preflight(self):
        expected = {"profile": "a0", "raven_version": "3.0.0", "bot_ready": True, "native_dispatch_blocked": True,
            "native_ai_dispatch_disabled": True, "control_queue": "ai_chat", "files_queue": "assistant_files",
            "vault_mode": True, "fallback_enabled": False, "stream_enabled": False, "shared_cache_enabled": False,
            "facade_enabled": False, "public_entry_enabled": False, "tracing_enabled": False,
            "reference_card_format": "assistant-reference-v1"}
        def linkage(body):
            status = body["message"]
            return (all(type(status.get(k)) is type(v) and status[k] == v for k, v in expected.items())
                and status.get("service_bot_names") == [status.get("service_bot")] and bool(status.get("service_bot"))
                and all(status.get("flags", {}).get(k) is True for k in ("assistant_generation_enabled", "assistant_view_enabled", "assistant_library_push_enabled", "assistant_policy_lock_coverage")))

        def settings(body):
            data = body["data"]
            return all(data.get(k) in (0, False, "0") for k in ("enable_openai_services", "enable_ai_integration", "enable_local_llm")) and not data.get("local_llm_api_url")

        outcomes = [self.preflight_probe("linkage", "linkage", linkage), self.preflight_probe("raven_openai_off", "settings", settings),
            self.preflight_probe("gateway_ready", "gateway_ready", lambda r: r.get("status") == "ready" and r.get("verified") is True
                and r.get("deployment") == self.context["deployment"] and bool(r.get("pools"))
                and all(p.get("upstream") == "ready" and p.get("circuit") == "closed" for p in r["pools"].values())),
            self.preflight_probe("retrieval_ready", "retrieval_ready", lambda r: r.get("status") == "ready" and r.get("manifest_sha256") == self.context["retrieval_manifest_sha256"]),
            self.preflight_probe("api_ready", "api_ready", lambda r: r.get("status") == "ready"),
            self.preflight_probe("evidence_hooks", "capabilities", lambda r: r.get("schema") == "acceptance-v2-evidence" and all(h in r.get("hooks", []) for h in REQUIRED_HOOKS)
                and r.get("release_commit") == self.context["release_commit"] and r.get("content_free") is True)]
        try:
            a, b = self.call("identity_a")["message"], self.call("identity_b")["message"]
            identities = a == self.context["user_a"] and b == self.context["user_b"] and a != b
        except TRANSPORT_ERRORS:
            identities = False
        outcomes.append(self.journal.check("student_identities", identities, "verified" if identities else "credential_identity_mismatch"))
        if not all(outcomes):
            raise Stop()

    def canary(self):
        for spec in self.plan["canary"]:
            self.action(spec)
        data = self.call("canary_state")
        self.require("canary", data.get("run_id") == self.context["run_id"] and data.get("approved") is True
            and data.get("student_a_enrolled") is True and data.get("student_b_enrolled") is False
            and data.get("pdf_sha256") == digest(base64.b64decode(self.context["pdf_b64"]))
            and all(data.get(k) == self.context[k] for k in ("course_id", "chapter_id", "lesson_id")))
        # Native document notices trigger assistant_files; never call a worker RPC.
        data = self.call("index", poll=True)
        self.require("index_ready", data.get("state") == "index-ready" and bool(data.get("job_id")) and bool(data.get("version_id"))
            and data.get("resource", {}).get("lesson_id") and data.get("pdf_sha256") == digest(base64.b64decode(self.context["pdf_b64"]))
            and data.get("readback_verified") is True)
        AcademicTuple.model_validate(data["resource"])
        if data["resource"]["site"] != self.context["site"]:
            raise Refused("index_site_mismatch")
        self.context["resource"] = data["resource"]
        self.journal.ids("index", {"job_id": data["job_id"], "version_id": data["version_id"], **data["resource"]})

    def post(self, name):
        response = self.call(name)["data"]
        if not response.get("name") or not response.get("modified"):
            raise Refused("source_response_missing")
        key = {"post_a": "source_a", "post_b": "source_b", "post_failure": "source_failure", "post_revoke": "source_revoke"}[name]
        self.context[key] = response["name"]
        stamp = datetime.fromisoformat(response["modified"]).replace(tzinfo=UTC)
        delta = stamp - datetime(1970, 1, 1, tzinfo=UTC)
        self.context[key + "_revision"] = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds

    def positive(self):
        self.post("post_a")
        chain = self.call("chain", poll=True)
        native = self.call("native_chain", poll=True)
        binding = chain["binding"]
        Binding.model_validate(binding)
        self.require("source_binding", chain.get("source_id") == self.context["source_a"]
            and binding.get("source_id") == self.context["source_a"]
            and binding.get("source_revision") == self.context["source_a_revision"] and binding.get("site") == self.context["site"]
            and binding.get("channel_id") == self.context["channel_a"] and bool(binding.get("owner_pseudonym")))
        if native.get("binding") != binding:
            self.require("chain_binding", False)
        chain.update({key: native[key] for key in ("outbox", "receipt", "delivery_gate")})
        nodes = [chain[k] for k in ("outbox", "control", "retrieval", "gateway", "result", "receipt", "delivery_gate")]
        self.require("chain_binding", all(all(node.get(k) == binding.get(k) for k in BINDING) for node in nodes)
            and all(binding.get(k) is not None for k in BINDING) and bool(chain["outbox"].get("event_id"))
            and chain["control"].get("event_id") == chain["outbox"]["event_id"] and bool(chain["control"].get("attempt_id"))
            and chain["outbox"].get("payload_digest") == self.context["question_sha256"]
            and chain["control"].get("payload_digest") == self.context["question_sha256"])
        self.journal.ids("binding", binding)
        self.journal.ids("outbox", {"event_id": chain["outbox"]["event_id"]})
        self.journal.ids("control", {"event_id": chain["control"]["event_id"], "attempt_id": chain["control"]["attempt_id"]})
        points = chain["checkpoints"]
        self.require("fresh_checkpoints", len(points) == 3 and {p.get("stage") for p in points} == set(STAGES)
            and len({p.get("permit_id") for p in points}) == 3 and all(self.valid_checkpoint(p, binding) for p in points))
        for point in points:
            self.journal.ids("checkpoint_" + point["stage"], {k: point[k] for k in ("checkpoint_id", "permit_id", "dependency_hash", "issued_at_ms", "start_before_ms", "consumed_at_ms")})
        retrieval = chain["retrieval"]
        self.require("authorised_retrieval", retrieval.get("tuple_filter") == [self.context["resource"]]
            and retrieval.get("dependencies") and all(d.get("resource") == self.context["resource"] and d.get("chunk_id") for d in retrieval["dependencies"])
            and retrieval.get("manifest_sha256") == self.context["retrieval_manifest_sha256"])
        generation = next(p for p in points if p["stage"] == "generation")
        gateway, result = chain["gateway"], chain["result"]
        self.require("gateway_binding", gateway.get("permit_id") == generation["permit_id"]
            and gateway.get("dependency_hash") == generation["dependency_hash"] and gateway.get("request_id")
            and gateway.get("manifest_digest") == generation["dependency_hash"]
            and gateway.get("http_request_id") and gateway.get("fallback_used") is False and gateway.get("processor") == "university-modal")
        self.journal.ids("gateway", {k: gateway[k] for k in ("request_id", "http_request_id", "permit_id", "dependency_hash", "manifest_digest")})
        self.context["gateway_request_id"] = gateway["request_id"]
        modal = self.call("modal_execution", poll=True)
        self.require("modal_execution", modal.get("request_id") == gateway["request_id"] and bool(modal.get("execution_id"))
            and modal.get("http_request_id") == gateway["http_request_id"]
            and modal.get("deployment") == self.context["deployment"] and modal.get("account_verified") is True
            and modal.get("run_id") == self.context["run_id"] and modal.get("started_at_ms", 0) >= self.started_ms
            and modal.get("completed_at_ms", 0) >= modal["started_at_ms"] and modal.get("network_destination_verified") is True)
        self.journal.ids("modal", {"execution_id": modal["execution_id"], **modal["deployment"]})
        native_seal = native.get('sealed_result') or {}
        native_aad_bound = (result.get('digests_verified') is True and result.get('provenance_in_aad') is True
            and all(is_digest(result.get(key)) and result[key] == native_seal.get(key) for key in ('aad_digest', 'ciphertext_digest'))
            and native_seal.get('result_id') == result.get('result_id')
            and native_seal.get('dependency_hash') == result.get('dependency_hash')
            and (native_seal.get('provenance') or {}).get('gateway_request_id') == gateway.get('http_request_id')
            and (native_seal.get('provenance') or {}).get('permit_id') == generation.get('permit_id'))
        self.require("sealed_result", result.get("request_id") == gateway["request_id"] and result.get("permit_id") == generation["permit_id"]
            and result.get("result_id") == gateway["request_id"]
            and result.get("dependency_hash") == generation["dependency_hash"] and result.get("deployment") == modal["deployment"]
            and result.get("execution_id") == modal["execution_id"]
            # AAD/digest validation alone cannot verify an AEAD tag. For the
            # native evidence hook, the mandatory real Vault view below proves
            # decryption with that AAD; do not fabricate a seal_verified flag.
            and native_aad_bound
            and result.get("manifest_digest") == gateway.get("manifest_digest") and is_digest(result.get("manifest_digest")))
        receipt = chain["receipt"]
        self.require("receipt_card", receipt.get("result_id") == result.get("result_id") and bool(result.get("result_id"))
            and receipt.get("dependency_hash") == generation["dependency_hash"]
            and receipt.get("receipt_id") and receipt.get("vault_id") and receipt.get("card_id") and receipt.get("card_count") == 1
            and receipt.get("receipt_count") == 1 and receipt.get("reference_only") is True and receipt.get("current_gate") == "allow"
            and chain["delivery_gate"].get("dependency_hash") == generation["dependency_hash"])
        self.context.update(vault_id=receipt["vault_id"], card_id=receipt["card_id"], job_a=binding["job_id"])
        self.journal.ids("delivery", {k: receipt[k] for k in ("result_id", "receipt_id", "vault_id", "card_id")})
        answer = self.call("view_a")["message"]
        text = answer.get("answer", "")
        self.require("student_a_view", answer.get("vault_id") == receipt["vault_id"] and answer.get("status") == "ready"
            and isinstance(text, str) and self.context["nonce"] in text
            and all(self.context[k] in text for k in ("course_id", "chapter_id", "lesson_id")))

    def valid_checkpoint(self, point, binding):
        return (all(point.get(k) == binding[k] for k in BINDING) and point.get("decision") == "allow"
            and point.get("checkpoint_id") and point.get("permit_id") and is_digest(point.get("dependency_hash"))
            and point.get("policy_version") == self.context["deployment"]["policy_version"]
            and all(type(point.get(k)) is int for k in ("issued_at_ms", "start_before_ms", "consumed_at_ms"))
            and 0 < point["start_before_ms"] - point["issued_at_ms"] <= 1000
            and point["issued_at_ms"] >= self.started_ms
            and point["issued_at_ms"] <= point["consumed_at_ms"] < point["start_before_ms"])

    def negatives(self):
        self.post("post_b")
        denied = self.call("negative_b", poll=True)
        self.require("student_b_retrieval", denied.get("source_id") == self.context["source_b"]
            and denied.get("source_revision") == self.context["source_b_revision"] and denied.get("channel_id") == self.context["channel_b"]
            and denied.get("terminal") is True and denied.get("outcome") in {"refused", "no-citation"}
            and denied.get("retrieved_resources") == [] and denied.get("cited_resources") == [] and denied.get("fallback_used") is False)
        self.journal.ids("student_b", {"source_id": self.context["source_b"], "source_revision": self.context["source_b_revision"]})
        self.require("student_b_view", self.call("view_b", allow_denial=True).status in (403, 404))
        # A distinct second A question supplies a real mid-flow barrier. The
        # first answer has already been viewed successfully; it is not the race.
        self.post("post_revoke")
        barrier = self.call("revocation_barrier", poll=True)
        self.require("revocation_barrier", barrier.get("source_id") == self.context["source_revoke"]
            and barrier.get("stage") == "generation" and barrier.get("decision") == "allow"
            and barrier.get("held_before_view") is True and barrier.get("permit_id") and barrier.get("checkpoint_id"))
        self.journal.ids("revocation", {"source_id": self.context["source_revoke"], "source_revision": self.context["source_revoke_revision"],
            "permit_id": barrier["permit_id"], "checkpoint_id": barrier["checkpoint_id"]})
        for spec in self.plan["revoke"]:
            self.action(spec)
        self.context["enrollment_revoked"] = True
        revoked = self.call("revocation_state", poll=True)
        self.require("revoked_a_view", revoked.get("enrolled") is False and revoked.get("source_id") == self.context["source_revoke"]
            and revoked.get("revoked_at_ms", 0) >= barrier.get("issued_at_ms", float("inf"))
            and revoked.get("next_release") == "refused" and self.call("view_revoked_a", allow_denial=True).status in (403, 404))
        self.require("egress_dry_run", egress_dry_run(self.manifest_path))
        # The plan must re-enrol A before the isolated, job-bound failure drill;
        # otherwise authorization failure would be a vacuous no-fallback test.
        for spec in self.plan["restore_enrollment"]:
            self.action(spec)
        self.post("post_failure")
        failure = self.call("failure", poll=True)
        self.require("modal_unreachable", failure.get("source_id") == self.context["source_failure"]
            and failure.get("source_revision") == self.context["source_failure_revision"] and failure.get("authorised") is True
            and failure.get("fault") == "modal-unreachable" and failure.get("fault_scope") == "canary-job"
            and failure.get("upstream_attempted") is True and failure.get("status") in {"failed", "deferred", "uncertain"}
            and failure.get("fallback_requests") == 0 and failure.get("plaintext_logged") is False
            and failure.get("card_plaintext") is False and failure.get("fault_restored") is True)
        self.journal.ids("failure", {"source_id": self.context["source_failure"], "source_revision": self.context["source_failure_revision"]})

    def hygiene(self):
        evidence = self.call("hygiene", poll=True)
        coverage = {"api", "bridge", "gateway", "retrieval", "modal", "metrics", "raven-card", "realtime", "generic-read"}
        samples = evidence.get("samples", [])
        self.require("no_plaintext", evidence.get("run_id") == self.context["run_id"] and evidence.get("complete") is True
            and {s.get("component") for s in samples} == coverage and all(s.get("collected") is True and s.get("records", 0) > 0
                and isinstance(s.get("content"), str) and self.context["nonce"] not in s["content"] for s in samples)
            and evidence.get("backend_to_frappe_connections") == 0)
        self.journal.ids("hygiene", {s["component"]: digest(s["content"]) for s in samples})

    def cleanup(self):
        for spec in self.plan["cleanup"]:
            self.action(spec)
        purge = self.call("purge", poll=True)
        self.require("tombstone_purge", purge.get("run_id") == self.context["run_id"] and bool(self.context.get("resource")) and purge.get("resource") == self.context["resource"]
            and purge.get("tombstone_id") and purge.get("writer_fenced") is True and purge.get("producers_drained") is True
            and purge.get("state") == "purged" and purge.get("vector_count") == 0 and purge.get("text_count") == 0
            and purge.get("vault_count") == 0 and purge.get("readback_verified") is True)
        self.journal.ids("cleanup", {"tombstone_id": purge["tombstone_id"], "writer_receipt_id": purge["writer_receipt_id"]})

    def run(self):
        try:
            self.preflight()
            self.canary()
            self.positive()
            self.negatives()
            self.hygiene()
        except Stop:
            pass
        except TRANSPORT_ERRORS:
            self.journal.check("execution", False, "missing_or_invalid_evidence")
        finally:
            if self.touched:
                try:
                    self.cleanup()
                except Stop:
                    pass
                except TRANSPORT_ERRORS:
                    self.journal.check("tombstone_purge", False, "cleanup_unverified")
        try:
            self.transport.finish()
        except TRANSPORT_ERRORS:
            self.journal.check("fixture_integrity", False, "unconsumed_recordings")
        return self.journal.finish()


def is_digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def make_context(plan):
    context = dict(plan["context"])
    context["run_id"] = secrets.token_hex(16)
    context["started_ms"] = time.time_ns() // 1_000_000
    context["execution_start_ms"] = context["started_ms"] + 1
    context["execution_end_ms"] = context["started_ms"] + 2
    context["permit_deadline_ms"] = context["started_ms"] + 1000
    context["nonce"] = "UNI_CANARY_" + secrets.token_hex(24)
    context["question"] = "Cite the course, chapter and lesson for " + context["nonce"]
    context["question_sha256"] = digest(context["question"])
    citation = "\n".join(label + ": " + context[key] for label, key in (("Course", "course_id"), ("Chapter", "chapter_id"), ("Lesson", "lesson_id")))
    context["pdf_b64"] = base64.b64encode(pdf_bytes(context["nonce"] + "\n" + citation)).decode()
    context["pdf_sha256"] = digest(base64.b64decode(context["pdf_b64"]))
    return context
