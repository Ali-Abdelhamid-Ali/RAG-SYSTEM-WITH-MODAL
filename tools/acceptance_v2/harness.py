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
from tools.acceptance_v2.assertions import DETAILS, RELEASES, general_retrieval, general_view, manifest_evidence, reference_card, status_sequence
from tools.acceptance_v2.checkpoints import checkpoint_outcome
from tools.acceptance_v2.deploy.install import REASONS as INSTALL_REASONS
from tools.acceptance_v2.error_log import classify_error_logs
from tools.acceptance_v2.policy import egress_dry_run
from tools.acceptance_v2.probes import preflight_validators, transport_failure
from tools.acceptance_v2.transport import TRANSPORT_ERRORS, Refused, expand, validate_cleanup_proof, validate_delete_plan

REQUIRED_HOOKS = ["chain", "index", "modal_execution", "negative", "revocation_barrier", "failure", "hygiene", "purge",
    "general", "status", "lifecycle", "error_log"]
BINDING = ("site", "job_id", "source_id", "source_revision", "owner_pseudonym", "channel_id")
STAGES = ("scope", "text-rerank", "generation")
CHECKS = (
    "linkage", "raven_openai_off", "gateway_ready", "retrieval_ready", "api_ready", "evidence_hooks",
    "student_identities", "canary", "index_ready", "source_binding", "chain_binding", "fresh_checkpoints",
    "authorised_retrieval", "gateway_binding", "modal_execution", "sealed_result", "receipt_card", "student_a_view",
    "student_b_retrieval", "student_b_view", "revocation_barrier", "revoked_a_view", "egress_dry_run",
    "modal_unreachable", "no_plaintext", "tombstone_purge",
)


# Authorization refusals only; transport/model failures cannot prove this scenario.
CUSTOM_REFUSAL_REASONS = frozenset({"not_authorized", "cloud_class_denied", "tombstoned"})


def plan_questions(plan, mode):
    """Explicit lists override legacy context strings; metadata stays inert."""
    context = plan["context"]
    value = plan.get("questions", {}).get(mode)
    if value is None:
        value = context.get(mode + "_questions", context.get(mode + "_question"))
    if value is None and mode == "grounded":
        value = context.get("question")
    if value is None:
        return []
    return [value] if isinstance(value, str) else value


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
        self.report = {"schema": "acceptance-v2", "schema_version": 2, "mode": mode, "production_accepted": False,
            "run_id": run_id, "site_ref": opaque(site), "release_commit": commit,
            "manifest_sha256": manifest_sha256, "plan_sha256": plan_sha256,
            "started_at": datetime.now(UTC).isoformat(), "assertions": [], "details": [], "identifiers": {}, 'checkpoint_audit': []}
        self.report["required_engine"] = {"processor": "university-modal", "model_id": "medmo-8b-fp8",
            "app_name": "university-assistant-generation-prod", "gpu": "L4", "min_containers": 1,
            "max_containers": 4, "buffer_containers": 0, "max_concurrency": 1}
        self.required_details = list(DETAILS)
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

    def probe_detail(self, name, *, exc=None, http_status=None, clauses=(), passed=False):
        # Refused messages are fixed local codes. Never stringify other errors,
        # which can contain response bodies, URLs or credentials.
        code = str(exc) if isinstance(exc, Refused) else None
        if code is not None and not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code):
            code = "unclassified_refusal"
        if http_status is None and exc is not None:
            http_status = getattr(exc, 'http_status', None)
            if http_status is None:
                http_status = getattr(exc, 'status', getattr(exc, 'code', None))
        if type(http_status) is not int or not 100 <= http_status <= 599:
            http_status = None
        entry = {"type": "probe_detail", "assertion": name,
            "cause": {"exception": type(exc).__name__ if exc is not None else None,
                "code": code if exc is not None else ("verified" if passed else "validator_false")},
            "http_status": http_status, "clauses": list(clauses), "at": datetime.now(UTC).isoformat()}
        self.report.setdefault("probe_details", []).append(entry)
        self._stream.write(json.dumps(entry) + "\n")
        self._stream.flush()
        os.fsync(self._stream.fileno())

    def checkpoint(self, point, outcome):
        entry = {'checkpoint_id': opaque(point['checkpoint_id']), 'stage': point['stage'],
            'outcome': outcome[0], 'reason': outcome[1]}
        self.report['checkpoint_audit'].append(entry)
        self._stream.write(json.dumps({'type': 'checkpoint', **entry}) + '\n')
        self._stream.flush()
        os.fsync(self._stream.fileno())

    def detail(self, name, passed, code="evidence_mismatch"):
        entry = {"assertion": name, "status": "PASS" if passed else "FAIL", "code": "verified" if passed else code,
            "at": datetime.now(UTC).isoformat()}
        self.report["details"].append(entry)
        self._stream.write(json.dumps({"type": "detail", **entry}) + "\n")
        self._stream.flush()
        os.fsync(self._stream.fileno())
        return passed

    def finish(self):
        seen = {entry["assertion"] for entry in self.report["assertions"]}
        for name in CHECKS:
            if name not in seen:
                self.check(name, False, "not_executed")
        seen_details = {entry["assertion"] for entry in self.report["details"]}
        for name in self.required_details:
            if name not in seen_details:
                self.detail(name, False, "not_executed")
        failures = sum(item["status"] == "FAIL" for item in self.report["assertions"])
        detail_failures = sum(item["status"] == "FAIL" for item in self.report["details"])
        self.report["detail_counts"] = {"passed": len(self.report["details"]) - detail_failures, "failed": detail_failures}
        self.report.update(finished_at=datetime.now(UTC).isoformat(), failed=failures,
            passed=len(self.report["assertions"]) - failures, status="FAIL" if failures or detail_failures else "PASS",
            production_accepted=self.report["mode"] == "live" and not (failures or detail_failures))
        self._stream.close()
        raw = json.dumps(self.report, ensure_ascii=False, indent=2) + "\n"
        write_private(self.output / "acceptance-report.json", raw)
        lines = ["تقرير قبول محرك الجامعة", "الوضع: " + self.report["mode"],
            "قبول الإنتاج: " + ("نعم" if self.report["production_accepted"] else "لم يُثبت"),
            "النتيجة: " + self.report["status"]]
        lines += ["المساران المطلوبان: إجابة مستندة إلى المواد، وإجابة عامة بتحذير ثابت دون مصادر.",
            f"الفحوص الأساسية: {self.report['passed']} ناجح، {failures} فاشل؛ التفاصيل v2: {self.report['detail_counts']['passed']} ناجح، {detail_failures} فاشل."]
        lines += [item["status"] + " — " + item["assertion"] + " (" + item["code"] + ")" for item in self.report["assertions"] + self.report["details"]]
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
        self.completed_actions = set()
        self.delete_ready = False
        self.cleanup_intents = {}
        self.delete_completions = {}
        self.uncertain_actions = set()
        self.recovery_actions = {}
        self.cleanup_verified = False
        self.started_ms = context["started_ms"]
        self.manifest_path = manifest_path
        self.flow_mode = "grounded"
        self.observed_permits = set()
        self.observed_events = set()
        custom = context["negative_custom_questions"]
        if custom:
            self.journal.report["scenarios"] = {"negative_custom": len(custom)}
            self.journal.required_details += [f"negative_custom.{i}" for i in range(1, len(custom) + 1)]

    def require(self, name, condition, code="evidence_mismatch"):
        if self.flow_mode == "general":
            if not self.journal.detail("general." + name, bool(condition)):
                raise Stop()
            return
        if not self.journal.check(name, bool(condition), "verified" if condition else code):
            raise Stop()

    def detail(self, parent, name, condition):
        if not self.journal.detail(name, bool(condition)):
            self.require(parent, False, "v2_evidence_mismatch")

    def ids(self, group, values):
        self.journal.ids(("general_" if self.flow_mode == "general" else "") + group, values)

    def call(self, name, *, poll=False, allow_denial=False):
        spec = self.plan["operations"][name]
        deadline = self.clock() + self.timeout
        while True:
            reply = self.transport.send(spec, self.context)
            if allow_denial:
                return reply
            if poll and name != 'index' and isinstance(reply.body, dict):
                state = reply.body.get('state')
                if state in {'failed', 'refused', 'cancelled', 'expired', 'uncertain', 'terminal_failure'}:
                    raise Refused('terminal_failure')
                if state == 'controller_refused':
                    raise Refused('controller_refused')
            if name == 'index' and isinstance(reply.body, dict):
                state = reply.body.get('state', '')
                if isinstance(state, str) and (state == 'refused' or state.startswith('refused-')):
                    reason = reply.body.get('reason', state.removeprefix('refused-'))
                    # Only closed local codes may enter the durable report.
                    raise Refused(reason if reason in INSTALL_REASONS else 'install_refused')
            if poll and (reply.status == 202 or reply.body.get('state') == 'not_yet_complete'):
                if self.clock() >= deadline:
                    reason = 'not_yet_complete_timeout' if name in {'chain', 'native_chain', 'modal_execution', 'card_a'} else 'poll_timeout'
                    raise Refused(reason)
                self.sleep(min(self.interval, max(0, deadline - self.clock())))
                continue
            if reply.status not in (200, 201):
                raise Refused("required_hook_or_request_unavailable", http_status=reply.status)
            if name in {"native_chain", "canary_state", "revocation_state"}:
                body = reply.body.get("message", reply.body)
                if not isinstance(body, dict):
                    raise Refused("native_evidence_envelope_invalid")
                return body
            return reply.body

    def capture(self, spec, body):
        # Validate the whole capture before publishing any bindings.
        values = {key: at(body, path) for key, path in spec.get("capture", {}).items()}
        if any(key in self.context and self.context[key] != value for key, value in values.items()):
            raise Refused("binding_overwrite")
        self.context.update(values)

    def reconcile(self, spec):
        """A reviewed exact GET recovers committed writes; never retry blindly."""
        readback = spec.get("reconcile")
        if not readback:
            raise Refused("canary_write_outcome_unknown")
        reply = self.transport.send(readback["request"], self.context)
        if reply.status != 200:
            raise Refused("canary_reconciliation_failed")
        body = reply.body
        # Lists must identify exactly one run-owned document, never a first match.
        if isinstance(body.get("data"), list):
            if len(body["data"]) != 1:
                raise Refused("canary_reconciliation_ambiguous")
            body = {"data": body["data"][0]}
        expected = expand(readback["expected"], self.context)
        if not expected or any(at(body, key) != value for key, value in expected.items()):
            raise Refused("canary_reconciliation_mismatch")
        self.capture(spec, body)
        if self.live_delete() and spec.get('cleanup_intent'):
            self.wait_intent(spec['cleanup_intent'])
        return body

    def live_delete(self):
        return self.journal.report['mode'] == 'live'

    def wait_intent(self, proof):
        expected = expand(proof['resource'], self.context)
        validate_cleanup_proof(expand(proof, self.context), doctype=expected['doctype'], name=expected['name'], kind='cleanup_intent')
        if expected['site'] != self.context['site'] or expected['run_id'] != self.context['run_id']:
            raise Refused('cleanup_intent_mismatch')
        deadline = self.clock() + self.timeout
        while True:
            reply = self.transport.send(proof['request'], self.context)
            if self.clock() >= deadline:
                raise Refused('cleanup_intent_timeout')
            if reply.status == 200:
                data = reply.body
                now = time.time_ns() // 1_000_000
                if (data.get('resource') != expected or not is_digest(data.get('intent_sha256')) or not data.get('intent_id')
                    or data.get('owner_approval_sha256') != self.plan['owner_approval_sha256']
                    or any(type(data.get(k)) is not int for k in ('started_at_ms', 'created_at_ms', 'expires_at_ms'))
                    or not data['started_at_ms'] <= data['created_at_ms'] <= now < data['expires_at_ms']):
                    raise Refused('cleanup_intent_mismatch')
                key = canonical(expected)
                previous = self.cleanup_intents.get(key)
                if previous is not None and previous != data:
                    raise Refused('cleanup_intent_changed')
                self.cleanup_intents[key] = data
                return data
            if reply.status != 202:
                raise Refused('cleanup_intent_unavailable')
            self.sleep(min(self.interval, max(0, deadline - self.clock())))

    def deletion_intent(self, spec):
        proof = expand(spec['delete_evidence'], self.context)
        expected = proof['resource']
        validate_cleanup_proof(proof, doctype=expected['doctype'], name=expected['name'], kind='native_delete')
        request = {**proof['request'], 'path': '/v2/acceptance/cleanup_intent'}
        return self.wait_intent({'request': request, 'resource': expected})

    def wait_delete(self, spec):
        proof = spec.get("delete_evidence")
        if not proof:
            raise Refused("delete_evidence_required")
        deadline = self.clock() + self.timeout
        expected = expand(proof["resource"], self.context)
        while True:
            reply = self.transport.send(proof["request"], self.context)
            if self.clock() >= deadline:
                raise Refused("delete_evidence_timeout")
            if reply.status == 200:
                data = reply.body
                valid = (data.get("run_id") == self.context["run_id"] and data.get("resource") == expected
                    and bool(data.get("tombstone_id")) and data.get("writer_fenced") is True)
                if data.get("state") == "purged":
                    valid = (valid and data.get("producers_drained") is True and data.get("readback_verified") is True
                        and all(type(data.get(k)) is int and data[k] == 0 for k in ("vector_count", "text_count", "vault_count")))
                elif data.get("state") != "tombstoned":
                    valid = False
                if self.live_delete():
                    intent = self.cleanup_intents.get(canonical(expected), {})
                    times = [data.get(k) for k in ('deleted_at_ms', 'writer_cleanup_at_ms', 'native_cleanup_at_ms')]
                    valid = (valid and data.get('state') == 'purged' and data.get('native_absent') is True
                        and bool(data.get('writer_receipt_id')) and bool(intent)
                        and all(data.get(k) == intent.get(k) for k in ('intent_id', 'intent_sha256', 'expires_at_ms'))
                        and all(type(t) is int for t in times) and times == sorted(times)
                        and intent['created_at_ms'] <= times[0] <= times[-1] <= time.time_ns() // 1_000_000 < intent['expires_at_ms'])
                if not valid:
                    raise Refused("delete_evidence_mismatch")
                self.delete_completions[canonical(expected)] = data
                return data
            if reply.status != 202:
                raise Refused("delete_evidence_unavailable")
            if self.clock() >= deadline:
                raise Refused("delete_evidence_timeout")
            self.sleep(min(self.interval, max(0, deadline - self.clock())))
            if self.clock() >= deadline:
                raise Refused("delete_evidence_timeout")

    def action(self, spec):
        """Version-specific LMS writes are an explicit, reviewed REST plan."""
        if any(key not in self.context for key in spec.get("if_bound", [])) or any(self.context.get(key) for key in spec.get("unless", [])):
            return {}
        request = spec["request"]
        if request["target"] != "admin" or not request["path"].startswith("/api/resource/"):
            raise Refused("canary_action_not_native_resource")
        if request["method"] not in {"GET", "POST", "PUT", "DELETE"}:
            raise Refused("canary_method_refused")
        if self.live_delete() and request['method'] != 'GET' and not self.delete_ready:
            raise Refused('delete_capability_required_before_mutation')
        identity = canonical(expand(request, self.context))
        if identity in self.completed_actions and (request["method"] == "DELETE" or getattr(self, "in_cleanup", False)):
            return {}
        if self.live_delete() and request['method'] == 'DELETE':
            self.deletion_intent(spec)
        if identity in self.uncertain_actions:
            if request["method"] == "DELETE":
                self.wait_delete(spec)
                body = {}
            else:
                body = self.reconcile(spec)
        else:
            self.touched = self.touched or request["method"] != "GET"
            try:
                reply = self.transport.send(request, self.context)
                accepted = (200, 202, 204) if request["method"] == "DELETE" else (200, 201)
                if reply.status not in accepted:
                    raise Refused("canary_action_failed")
                self.capture(spec, reply.body)
                if self.live_delete() and request['method'] == 'POST' and spec.get('cleanup_intent'):
                    self.wait_intent(spec['cleanup_intent'])
                if reply.status == 202 or self.live_delete() and request['method'] == 'DELETE':
                    # Accepted is not complete: authenticated, bound evidence is mandatory.
                    self.uncertain_actions.add(identity)
                    self.wait_delete(spec)
                body = reply.body
            except TRANSPORT_ERRORS as exc:
                self.journal.probe_detail("tombstone_purge" if getattr(self, "in_cleanup", False) else "execution", exc=exc)
                if request["method"] in {"POST", "PUT"} and spec.get("reconcile"):
                    self.uncertain_actions.add(identity)
                    self.recovery_actions[identity] = spec
                    # Recover IDs for finally-cleanup even when setup must stop.
                    self.reconcile(spec)
                    self.recovery_actions.pop(identity, None)
                elif request["method"] != "GET":
                    self.uncertain_actions.add(identity)
                raise
        if request["method"] == "DELETE" or getattr(self, "in_cleanup", False):
            self.completed_actions.add(identity)
        self.uncertain_actions.discard(identity)
        self.recovery_actions.pop(identity, None)
        return body

    def preflight_probe(self, assertion, operation, validate, *, code="missing_or_invalid_evidence", record_check=True):
        for attempt in range(2):
            try:
                # Keep validation outside this retry boundary. Malformed or
                # false evidence must never gain a second chance.
                body = self.call(operation)
            except TRANSPORT_ERRORS as exc:
                self.journal.probe_detail(assertion, exc=exc)
                if attempt == 0 and transport_failure(exc):
                    self.sleep(2)
                    continue
                passed = False
            else:
                try:
                    clauses = validate(body)
                    false_clauses = [name for name, value in clauses.items() if not value]
                    passed = not false_clauses
                except TRANSPORT_ERRORS as exc:
                    self.journal.probe_detail(assertion, exc=exc, clauses=["validator_error"])
                    passed = False
                else:
                    self.journal.probe_detail(assertion, clauses=false_clauses, passed=passed)
            break
        return self.journal.check(assertion, passed, "verified" if passed else code) if record_check else passed

    def preflight(self):
        if self.live_delete():
            validate_delete_plan(self.plan)
        validators = preflight_validators(self.context, live_delete=self.live_delete(), hooks=REQUIRED_HOOKS)
        outcomes = [self.preflight_probe(assertion, operation, validate)
            for assertion, operation, validate in validators]
        # Probe each credential independently so a retry never repeats the
        # successful identity read or conceals which principal failed.
        a = self.preflight_probe("student_identities", "identity_a",
            lambda r: {"identity_a": r["message"] == self.context["user_a"]}, record_check=False)
        b = self.preflight_probe("student_identities", "identity_b",
            lambda r: {"identity_b": r["message"] == self.context["user_b"],
                "distinct_identities": r["message"] != self.context["user_a"]}, record_check=False)
        outcomes.append(self.journal.check("student_identities", a and b, "verified" if a and b else "credential_identity_mismatch"))
        if not all(outcomes):
            raise Stop()
        self.delete_ready = True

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
        self.ids("index", {"job_id": data["job_id"], "version_id": data["version_id"], **data["resource"]})

    def post(self, name):
        response = self.call(name)["data"]
        if not response.get("name") or not response.get("modified"):
            raise Refused("source_response_missing")
        key = {"post_a": "source_a", "post_b": "source_b", "post_failure": "source_failure", "post_revoke": "source_revoke", "post_negative_custom": "source_negative_custom"}[name]
        self.context[key] = response["name"]
        stamp = datetime.fromisoformat(response["modified"]).replace(tzinfo=UTC)
        delta = stamp - datetime(1970, 1, 1, tzinfo=UTC)
        self.context[key + "_revision"] = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds

    def positive(self, mode="grounded", question=None):
        self.flow_mode = mode
        question = question or self.context[mode + "_question"]
        self.context.update(answer_mode=mode, question=question,
            question_sha256=digest(question), nonce=self.context[mode + "_nonce"])
        self.post("post_a")
        chain = self.call("chain", poll=True)
        native = self.call("native_chain", poll=True)
        binding = chain["binding"]
        Binding.model_validate(binding)
        self.require("source_binding", chain.get("source_id") == self.context["source_a"]
            and binding.get("source_id") == self.context["source_a"]
            and binding.get("source_revision") == self.context["source_a_revision"] and binding.get("site") == self.context["site"]
            and binding.get("channel_id") == self.context["channel_a"] and binding.get("owner_pseudonym") == self.context["owner_a"])
        if native.get("binding") != binding:
            self.require("chain_binding", False)
        chain.update({key: native[key] for key in ("outbox", "receipt", "delivery_gate")})
        if 'status_evidence' in native:
            chain['status_evidence'] = native['status_evidence']
        nodes = [chain[k] for k in ("outbox", "control", "retrieval", "gateway", "result", "receipt", "delivery_gate")]
        self.require("chain_binding", all(all(node.get(k) == binding.get(k) for k in BINDING) for node in nodes)
            and all(binding.get(k) is not None for k in BINDING) and bool(chain["outbox"].get("event_id"))
            and chain["control"].get("event_id") == chain["outbox"]["event_id"] and bool(chain["control"].get("attempt_id"))
            and chain["outbox"]["event_id"] not in self.observed_events
            and chain["outbox"].get("payload_digest") == self.context["question_sha256"]
            and chain["control"].get("payload_digest") == self.context["question_sha256"])
        self.observed_events.add(chain["outbox"]["event_id"])
        self.ids("binding", binding)
        self.ids("outbox", {"event_id": chain["outbox"]["event_id"]})
        self.ids("control", {"event_id": chain["control"]["event_id"], "attempt_id": chain["control"]["attempt_id"]})
        stages = STAGES if mode == "grounded" else ("scope", "generation")
        points = self.verify_checkpoints(chain["checkpoints"], binding, stages)
        retrieval = chain["retrieval"]
        if mode == "general":
            self.require("authorised_retrieval", general_retrieval(chain, self.context))
        else:
            self.require("authorised_retrieval", retrieval.get("tuple_filter") == [self.context["resource"]]
            and retrieval.get("dependencies") and all(d.get("resource") == self.context["resource"] and d.get("chunk_id") for d in retrieval["dependencies"])
            and retrieval.get("manifest_sha256") == self.context["retrieval_manifest_sha256"])
        generation = next(p for p in points if p["stage"] == "generation")
        gateway, result = chain["gateway"], chain["result"]
        self.require("gateway_binding", gateway.get("permit_id") == generation["permit_id"]
            and gateway.get("dependency_hash") == generation["dependency_hash"] and gateway.get("request_id")
            and gateway.get("manifest_digest") == generation["dependency_hash"]
            and gateway.get("http_request_id") and gateway.get("fallback_used") is False and gateway.get("processor") == "university-modal")
        self.detail("authorised_retrieval", mode + ".manifest", manifest_evidence(chain, native, self.context, mode))
        self.ids("gateway", {k: gateway[k] for k in ("request_id", "http_request_id", "permit_id", "dependency_hash", "manifest_digest")})
        self.context["gateway_request_id"] = gateway["request_id"]
        modal = self.call("modal_execution", poll=True)
        self.require("modal_execution", modal.get("request_id") == gateway["request_id"] and bool(modal.get("execution_id"))
            and modal.get("execution_id") == gateway.get("execution_id")
            and modal.get("http_request_id") == gateway["http_request_id"]
            and modal.get("deployment") == self.context["deployment"] and modal.get("account_verified") is True
            and modal.get("run_id") == self.context["run_id"] and modal.get("started_at_ms", 0) >= self.started_ms
            and modal.get("completed_at_ms", 0) >= modal["started_at_ms"] and modal.get("network_destination_verified") is True)
        self.ids("modal", {"execution_id": modal["execution_id"], "http_request_id": modal["http_request_id"],
            **({"modal_http_request_id": modal["modal_http_request_id"]} if modal.get("modal_http_request_id") else {}),
            **modal["deployment"]})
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
        self.detail("receipt_card", mode + ".status", status_sequence(chain["status_evidence"], binding, terminal="ready", mode=mode,
            card_id=receipt["card_id"], answer_id=receipt["vault_id"], started_ms=self.started_ms,
            search_cause="catalog-check" if chain["manifest"].get("no_evidence_reason") == "course_no_resources" else "retrieval-start"))
        self.detail("receipt_card", mode + ".card", reference_card(self.call("card_a")["data"], binding, receipt, mode))
        self.ids("delivery", {k: receipt[k] for k in ("result_id", "receipt_id", "vault_id", "card_id")})
        answer = self.call("view_a")["message"]
        text = answer.get("answer", "")
        self.require("student_a_view", answer.get("vault_id") == receipt["vault_id"] and answer.get("status") == "ready"
            and isinstance(text, str) and self.context["nonce"] in text
            and (general_view(answer, self.context) if mode == "general" else all(self.context[k] in text for k in ("course_id", "chapter_id", "lesson_id"))))
        self.context[mode + "_binding"] = binding
        self.context[mode + "_vault_id"] = receipt["vault_id"]
        self.context[mode + "_event_id"] = chain["outbox"]["event_id"]
        self.flow_mode = "grounded"

    def valid_checkpoint(self, point, binding):
        return self.checkpoint_outcome(point, binding) == ('consumed', 'permit_consumed')

    def checkpoint_outcome(self, point, binding):
        return checkpoint_outcome(point, binding, policy_version=self.context['deployment']['policy_version'],
            started_ms=self.started_ms, now_ms=time.time_ns() // 1_000_000, legacy=not self.live_delete())

    def verify_checkpoints(self, points, binding, stages):
        outcomes = [self.checkpoint_outcome(point, binding) for point in points]
        consumed = [p for p, outcome in zip(points, outcomes, strict=True) if outcome and outcome[0] == 'consumed']
        permit_ids = [p['permit_id'] for p in points if p.get('permit_id')]
        self.require('fresh_checkpoints', bool(points) and len(points) <= 100 and all(outcomes)
            and all(p.get('stage') in stages for p in points)
            and [p['stage'] for p in consumed] == list(stages)
            and len({p['checkpoint_id'] for p in points}) == len(points)
            and len(set(permit_ids)) == len(permit_ids)
            and not self.observed_permits.intersection(permit_ids))
        self.observed_permits.update(permit_ids)
        for i, (point, outcome) in enumerate(zip(points, outcomes, strict=True)):
            values = {k: point[k] for k in ('checkpoint_id', 'permit_id', 'dependency_hash', 'issued_at_ms',
                'start_before_ms', 'consumed_at_ms', 'decided_at_ms') if point.get(k) is not None}
            self.ids('checkpoint_' + point['stage'] + '_' + str(i), values)
            self.journal.checkpoint(point, outcome)
        return consumed

    def negatives(self):
        for question in self.context["negative_questions"]:
            self.context.update(question=question, question_sha256=digest(question))
            self.post("post_b")
            denied = self.call("negative_b", poll=True)
            self.require("student_b_retrieval", denied.get("source_id") == self.context["source_b"]
                and denied.get("source_revision") == self.context["source_b_revision"] and denied.get("channel_id") == self.context["channel_b"]
                and denied.get("terminal") is True and denied.get("outcome") == "refused" and denied.get("general_fallback_requests") == 0
                and denied.get("retrieved_resources") == [] and denied.get("cited_resources") == [] and denied.get("fallback_used") is False)
            self.ids("student_b", {"source_id": self.context["source_b"], "source_revision": self.context["source_b_revision"]})
            self.require("student_b_view", self.call("view_b", allow_denial=True).status in (403, 404))
            denied_binding = Binding.model_validate(denied["binding"]).model_dump(mode="json")
            self.detail("student_b_retrieval", "negative.status", all(denied_binding[k] == self.context[v] for k, v in (
                ("site", "site"), ("owner_pseudonym", "owner_b"), ("channel_id", "channel_b"), ("source_id", "source_b"), ("source_revision", "source_b_revision")))
                and status_sequence(denied["status_evidence"], denied_binding, terminal="refused", started_ms=self.started_ms))
        self.custom_negatives()
        self.revocations()
        self.require("egress_dry_run", egress_dry_run(self.manifest_path))
        self.context.update(answer_mode="grounded", question=self.context["grounded_question"],
            question_sha256=digest(self.context["grounded_question"]))
        self.post("post_failure")
        failure = self.call("failure", poll=True)
        self.require("modal_unreachable", failure.get("source_id") == self.context["source_failure"]
            and failure.get("source_revision") == self.context["source_failure_revision"] and failure.get("authorised") is True
            and failure.get("fault") == "modal-unreachable" and failure.get("fault_scope") == "canary-job"
            and failure.get("upstream_attempted") is True and failure.get("status") in {"failed", "deferred", "uncertain"}
            and failure.get("fallback_requests") == 0 and failure.get("plaintext_logged") is False
            and failure.get("general_fallback_requests") == 0 and failure.get("card_plaintext") is False and failure.get("fault_restored") is True)
        failure_binding = Binding.model_validate(failure["binding"]).model_dump(mode="json")
        terminal = failure["native_status"]
        self.detail("modal_unreachable", "failure.status", all(failure_binding[k] == self.context[v] for k, v in (
            ("site", "site"), ("owner_pseudonym", "owner_a"), ("channel_id", "channel_a"), ("source_id", "source_failure"), ("source_revision", "source_failure_revision")))
            and terminal in {"refused", "deferred"}
            and (failure["status"] == "uncertain" or terminal == {"failed": "refused", "deferred": "deferred"}[failure["status"]])
            and status_sequence(failure["status_evidence"], failure_binding, terminal=terminal, started_ms=self.started_ms))
        self.ids("failure", {"source_id": self.context["source_failure"], "source_revision": self.context["source_failure_revision"]})

    def custom_negatives(self):
        for index, question in enumerate(self.context["negative_custom_questions"], 1):
            self.context.update(answer_mode="grounded", question=question, question_sha256=digest(question))
            self.post("post_negative_custom")
            denied = self.call("negative_custom", poll=True)
            binding = Binding.model_validate(denied["binding"]).model_dump(mode="json")
            valid = (all(binding[k] == self.context[v] for k, v in (
                ("site", "site"), ("owner_pseudonym", "owner_a"), ("channel_id", "channel_a"),
                ("source_id", "source_negative_custom"), ("source_revision", "source_negative_custom_revision")))
                and denied.get("source_id") == binding["source_id"]
                and denied.get("source_revision") == binding["source_revision"]
                and denied.get("channel_id") == binding["channel_id"]
                and denied.get("question_sha256") == digest(question)
                and denied.get("authorised") is True
                and denied.get("terminal") is True and denied.get("outcome") == "refused"
                and denied.get("reason") in CUSTOM_REFUSAL_REASONS
                and denied.get("retrieved_resources") == [] and denied.get("cited_resources") == []
                and denied.get("fallback_used") is False
                and type(denied.get("general_fallback_requests")) is int and denied["general_fallback_requests"] == 0
                and denied.get("general_answer") is False
                and type(denied.get("released_bytes")) is int and denied["released_bytes"] == 0
                and denied.get("plaintext_leaked") is False
                and not any(denied.get(k) for k in ("answer", "text", "content", "citations", "vault_id"))
                and status_sequence(denied["status_evidence"], binding, terminal="refused", started_ms=self.started_ms))
            if not self.journal.detail(f"negative_custom.{index}", valid):
                raise Stop()
            self.ids(f"negative_custom_{index}", binding)

    def revocations(self):
        """Hold a new job immediately before each release, then revoke natively.

        The external commissioned controller owns the hold/resume. A GET only
        observes it. The harness never calls a worker or mutates service state.
        """
        for mode, stages in RELEASES.items():
            for stage in stages:
                self.context.update(answer_mode=mode, release_stage=stage, question=self.context[mode + "_question"],
                    vault_id=self.context[mode + "_vault_id"], question_sha256=digest(self.context[mode + "_question"]))
                self.post("post_revoke")
                barrier = self.call("revocation_barrier", poll=True)
                binding = Binding.model_validate(barrier["binding"]).model_dump(mode="json")
                valid = (binding["site"] == self.context["site"] and binding["owner_pseudonym"] == self.context["owner_a"]
                    and binding["channel_id"] == self.context["channel_a"] and binding["source_id"] == self.context["source_revoke"]
                    and binding["source_revision"] == self.context["source_revoke_revision"]
                    and barrier.get("source_id") == binding["source_id"] and barrier.get("stage") == stage
                    and barrier.get("answer_mode") == mode and barrier.get("decision") == "pending"
                    and barrier.get("held_before_release") is True and barrier.get("held_before_view") is True
                    and barrier.get("checkpoint_id") and type(barrier.get("issued_at_ms")) is int
                    and barrier["issued_at_ms"] >= self.started_ms)
                if not valid:
                    self.require("revocation_barrier", False)
                for spec in self.plan["revoke"]:
                    self.action(spec)
                self.context["enrollment_revoked"] = True
                revoked = self.call("revocation_state", poll=True)
                denied_view = self.call("view_revoked_a", allow_denial=True).status in (403, 404)
                valid = (revoked.get("binding") == binding and revoked.get("enrolled") is False
                    and revoked.get("source_id") == binding["source_id"] and revoked.get("stage") == stage
                    and revoked.get("answer_mode") == mode and revoked.get("checkpoint_id") == barrier["checkpoint_id"]
                    and type(revoked.get("revoked_at_ms")) is int and revoked["revoked_at_ms"] >= barrier["issued_at_ms"]
                    and type(revoked.get("decided_at_ms")) is int and revoked["decided_at_ms"] >= revoked["revoked_at_ms"]
                    and revoked.get("next_release") == "refused" and revoked.get("released_bytes_after_revoke") == 0
                    and revoked.get("general_fallback_requests") == 0 and revoked.get("hold_released") is True and denied_view)
                self.detail("revoked_a_view", f"revoke.{mode}.{stage}", valid)
                self.ids(f"revoke_{mode}_{stage}", {**binding, "checkpoint_id": barrier["checkpoint_id"]})
                # Every subsequent barrier/drill must start with current access.
                for spec in self.plan["restore_enrollment"]:
                    self.action(spec)
                self.context["enrollment_id"] = self.context.pop("restored_enrollment_id")
                self.context["enrollment_revoked"] = False
        self.require("revocation_barrier", True)
        self.require("revoked_a_view", True)

    def lifecycle(self):
        """Native edit plus independently observed duplicate/restart injections."""
        before = self.context["general_binding"]
        self.context.update(edited_question="Repeat " + self.context["general_nonce"] + " briefly.")
        edited = self.call("edit_a")["data"]
        stamp = datetime.fromisoformat(edited["modified"]).replace(tzinfo=UTC)
        delta = stamp - datetime(1970, 1, 1, tzinfo=UTC)
        revision = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
        self.context["edited_revision"] = revision
        data = self.call("lifecycle", poll=True)
        duplicate, edit, restart = (data[k] for k in ("duplicate", "edit", "restart"))
        common = data.get("run_id") == self.context["run_id"] and data.get("binding") == before
        self.detail("receipt_card", "lifecycle.duplicate", common and duplicate.get("binding") == before
            and duplicate.get("event_id") == self.context["general_event_id"] and duplicate.get("replayed_event_id") == duplicate["event_id"]
            and duplicate.get("submissions_observed", 0) >= 2 and duplicate.get("job_count") == 1
            and duplicate.get("receipt_count") == 1 and duplicate.get("card_count") == 1
            and duplicate.get("upstream_dispatches") == 1 and duplicate.get("vault_id") == self.context["vault_id"]
            and duplicate.get("card_id") == self.context["card_id"])
        after = Binding.model_validate(edit["binding"]).model_dump(mode="json")
        self.detail("revoked_a_view", "lifecycle.edit", edited.get("name") == before["source_id"]
            and all(after[k] == before[k] for k in ("site", "owner_pseudonym", "channel_id", "source_id"))
            and revision > before["source_revision"] and after["source_revision"] == revision
            and after["job_id"] != before["job_id"] and edit.get("previous_binding") == before
            and edit.get("previous_release") == "refused" and edit.get("stale_events_applied") == 0
            and self.call("view_a", allow_denial=True).status in (403, 404))
        self.detail("receipt_card", "lifecycle.restart", restart.get("binding") == after
            and bool(restart.get("instance_before")) and bool(restart.get("instance_after"))
            and restart["instance_before"] != restart["instance_after"]
            and type(restart.get("sequence_before")) is int and type(restart.get("sequence_after")) is int
            and 0 < restart["sequence_before"] <= restart["sequence_after"]
            and type(restart.get("cursor_before")) is int and type(restart.get("cursor_after")) is int
            and 0 <= restart["cursor_before"] <= restart["cursor_after"]
            and restart.get("upstream_dispatches") == 1 and restart.get("receipt_count") == 1 and restart.get("card_count") == 1
            and restart.get("reconnect") == restart.get("durable_snapshot")
            and isinstance(restart.get("reconnect"), dict)
            and set(restart["reconnect"]) == {"job_id", "channel_id", "source_id", "source_revision", "sequence", "status", "card_id", "answer_id", "answer_mode"}
            and all(restart["reconnect"][k] == after[k] for k in ("job_id", "channel_id", "source_id", "source_revision"))
            and restart["reconnect"]["sequence"] == restart["sequence_after"])

    def hygiene(self):
        self.context["hygiene_requested_ms"] = time.time_ns() // 1_000_000
        evidence = self.call("hygiene", poll=True)
        coverage = {"api", "bridge", "gateway", "retrieval", "modal", "metrics", "raven-card", "realtime", "generic-read"}
        samples = evidence.get("samples", [])
        compact = (evidence.get('scanned_canary_digests') == sorted(digest(self.context[k]) for k in
            ('grounded_nonce', 'general_nonce', 'user_a', 'user_b'))
            and all(set(s) == {'component', 'collected', 'records', 'content_sha256', 'forbidden_matches'}
                and is_digest(s['content_sha256']) and type(s['forbidden_matches']) is int and s['forbidden_matches'] == 0 for s in samples))
        legacy_fixture = self.journal.report['mode'] == 'fixture'
        self.require("no_plaintext", evidence.get("run_id") == self.context["run_id"] and evidence.get("complete") is True
            and {s.get("component") for s in samples} == coverage and all(s.get("collected") is True and s.get("records", 0) > 0
                and type(s.get('records')) is int
                and (compact or legacy_fixture and isinstance(s.get("content"), str)
                and all(self.context[k] not in s["content"] for k in ("grounded_nonce", "general_nonce", "user_a", "user_b"))) for s in samples)
            and evidence.get("backend_to_frappe_connections") == 0)
        window = evidence["error_log"]
        counts = classify_error_logs(window)
        self.detail("no_plaintext", "error_log", window.get("run_id") == self.context["run_id"]
            and type(window.get("started_at_ms")) is int and type(window.get("finished_at_ms")) is int
            and window["started_at_ms"] <= self.started_ms <= self.context["hygiene_requested_ms"] <= window["finished_at_ms"]
            and counts["passed"])
        self.ids("error_log", {k: v for k, v in counts.items() if type(v) is int})
        self.ids("hygiene", {s["component"]: s['content_sha256'] if compact else digest(s["content"]) for s in samples})

    def cleanup(self):
        if self.cleanup_verified:
            return
        failures = False
        # Retry readback, never the write, if setup could not recover committed IDs.
        for identity, spec in list(self.recovery_actions.items()):
            try:
                self.reconcile(spec)
                self.recovery_actions.pop(identity, None)
            except TRANSPORT_ERRORS as exc:
                self.journal.probe_detail("tombstone_purge", exc=exc)
                failures = True
        self.in_cleanup = True
        deferred = []
        for spec in self.plan["cleanup"]:
            if self.live_delete() and spec['request']['method'] in {'PUT', 'POST'}:
                deferred.append(spec)
                continue
            try:
                self.action(spec)
            except TRANSPORT_ERRORS as exc:
                self.journal.probe_detail("tombstone_purge", exc=exc)
                # Try independent DELETEs, but never restore before completion.
                failures = True
        self.in_cleanup = False
        if failures:
            raise Refused("cleanup_actions_unverified")
        if self.live_delete():
            matches = [value for value in self.delete_completions.values()
                if value['resource']['doctype'] == 'File' and value['resource']['name'] == self.context.get('file_id')]
            if len(matches) != 1:
                self.require('tombstone_purge', False)
            purge = matches[0]
            expected_resource = {'site': self.context['site'], 'run_id': self.context['run_id'],
                'doctype': 'File', 'name': self.context['file_id']}
        else:
            purge = self.call("purge", poll=True)
            expected_resource = self.context.get('resource')
        self.require("tombstone_purge", purge.get("run_id") == self.context["run_id"] and bool(self.context.get("resource"))
            and purge.get('resource') == expected_resource
            and purge.get("tombstone_id") and purge.get("writer_fenced") is True and purge.get("producers_drained") is True
            and purge.get("state") == "purged" and purge.get("vector_count") == 0 and purge.get("text_count") == 0
            and purge.get("vault_count") == 0 and purge.get("readback_verified") is True)
        self.ids("cleanup", {"tombstone_id": purge["tombstone_id"], "writer_receipt_id": purge["writer_receipt_id"]})
        self.in_cleanup = True
        try:
            for spec in deferred:
                self.action(spec)
        finally:
            self.in_cleanup = False
        self.cleanup_verified = True

    def run(self):
        try:
            self.preflight()
            self.canary()
            for mode in ("grounded", "general"):
                for question in self.context[mode + "_questions"]:
                    self.positive(mode, question)
            self.negatives()
            self.lifecycle()
            self.hygiene()
        except Stop:
            pass
        except TRANSPORT_ERRORS as exc:
            self.journal.probe_detail("execution", exc=exc)
            codes = INSTALL_REASONS | {'terminal_failure', 'controller_refused', 'not_yet_complete_timeout'}
            code = str(exc) if isinstance(exc, Refused) and str(exc) in codes else 'missing_or_invalid_evidence'
            self.journal.check("execution", False, code)
        finally:
            self.flow_mode = "grounded"
            if self.touched:
                try:
                    self.cleanup()
                except Stop:
                    pass
                except TRANSPORT_ERRORS as exc:
                    self.journal.probe_detail("tombstone_purge", exc=exc)
                    self.journal.check("tombstone_purge", False, "cleanup_unverified")
        try:
            self.transport.finish()
        except TRANSPORT_ERRORS as exc:
            self.journal.probe_detail("fixture_integrity", exc=exc)
            self.journal.check("fixture_integrity", False, "unconsumed_recordings")
        return self.journal.finish()


def is_digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def make_context(plan):
    context = dict(plan["context"])
    context["run_id"] = context.get('run_id') or secrets.token_hex(16)
    if not isinstance(context['run_id'], str) or re.fullmatch('[0-9a-f]{32}', context['run_id']) is None:
        raise Refused('invalid_run_id')
    context["started_ms"] = time.time_ns() // 1_000_000
    context["execution_start_ms"] = context["started_ms"] + 1
    context["execution_end_ms"] = context["started_ms"] + 2
    context["permit_deadline_ms"] = context["started_ms"] + 1000
    context["nonce"] = "UNI_CANARY_" + secrets.token_hex(24)
    context["grounded_nonce"] = context["nonce"]
    context["general_nonce"] = "UNI_GENERAL_" + secrets.token_hex(24)
    defaults = {
        "grounded": "Cite the course, chapter and lesson for " + context["grounded_nonce"],
        "general": "Repeat " + context["general_nonce"] + " using general knowledge without citations.",
    }
    for mode in ("grounded", "general"):
        configured = plan_questions(plan, mode)
        questions = []
        for template in configured:
            question = expand(template, {**context, "nonce": context[mode + "_nonce"]})
            # Custom prompts keep the same nonce/label answer checks as defaults.
            if mode == "grounded":
                question += "\nAlso cite the course, chapter and lesson and repeat " + context["grounded_nonce"] + "."
            else:
                question += "\nAlso repeat " + context["general_nonce"] + " using general knowledge without citations."
            questions.append(question)
        context[mode + "_questions"] = questions or [defaults[mode]]
        context[mode + "_question"] = context[mode + "_questions"][0]
    for mode in ("negative", "negative_custom"):
        context[mode + "_questions"] = [expand(q, context) for q in plan_questions(plan, mode)]
    context["negative_questions"] = context["negative_questions"] or [context["general_questions"][-1]]
    context["question"] = context["grounded_question"]
    context["answer_mode"] = "grounded"
    context["question_sha256"] = digest(context["question"])
    citation = "\n".join(label + ": " + context[key] for label, key in (("Course", "course_id"), ("Chapter", "chapter_id"), ("Lesson", "lesson_id")))
    context["pdf_b64"] = base64.b64encode(pdf_bytes(context["nonce"] + "\n" + citation)).decode()
    context["pdf_sha256"] = digest(base64.b64decode(context["pdf_b64"]))
    return context
