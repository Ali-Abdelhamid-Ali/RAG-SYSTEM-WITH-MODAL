"""Offline REST recordings and adversarial evidence; no live service claims."""
from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import replace

import pytest

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.query_path_inference.image_build import image_pins
from tools.acceptance_v2.harness import CHECKS, Harness, Journal, canonical, digest, make_context, pdf_bytes, private_capture_directory
from tools.acceptance_v2.policy import egress_dry_run
from tools.acceptance_v2.run import FIXTURE, deployment_projection, main, validate_plan
from tools.acceptance_v2.transport import Refused, Replay, Reply, expand

MANIFEST = FIXTURE.with_name("manifest.toml")


@pytest.fixture(params=['registry', 'modal_build'])
def deployment_manifest(request):
    manifest = load_manifest(MANIFEST)
    if request.param == 'modal_build':
        manifest = replace(manifest, image_source='modal_build', image_ref='', image_digest='',
                           image_pull_secret='', **image_pins())
    manifest.require_ready()
    return manifest


def test_deployment_projection_binds_the_runtime_image_for_both_modes(deployment_manifest, scenario):
    manifest = deployment_manifest
    projection = deployment_projection(manifest)
    expected = dict(scenario['plan']['context']['deployment'])
    expected['image_digest'] = manifest.runtime_image_digest
    expected.update({key: getattr(manifest, key) for key in (
        'approval_version', 'cold_start_policy', 'cold_start_approval_version')})
    assert projection == expected
    if manifest.image_source == 'registry':
        assert projection['image_digest'] == manifest.image_digest
    else:
        assert manifest.image_digest == ''
        assert len(projection['image_digest']) == 64
        for field in image_pins():
            changed = replace(manifest, **{field: 'e' * 64})
            assert deployment_projection(changed)['image_digest'] != projection['image_digest']


@pytest.fixture
def scenario():
    return json.loads(FIXTURE.read_bytes())


def record(scenario, suffix, *, mode="grounded"):
    suffix = {'/chain': '/v2/bridge/evidence', '/negative_b': '/v2/bridge/evidence/negative', '/capabilities': '/v2/bridge/evidence/capabilities'}.get(suffix, suffix)
    return next(row for row in reversed(scenario["records"]) if row["request"]["path"].endswith(suffix)
        and row["body"] and row.get("flow", mode) == mode)


def assign(body, path, value):
    parts = path.split(".")
    for key in parts[:-1]:
        body = body[int(key)] if isinstance(body, list) else body[key]
    if isinstance(body, list):
        body[int(parts[-1])] = value
    else:
        body[parts[-1]] = value


class FailureReplay(Replay):
    """Select the recorded cleanup branch when an adversarial run stops early.

    Successful runs use exact sequential replay. The failure branch only accepts
    the plan's explicit cleanup DELETEs and the writer purge GET; it cannot
    supply missing positive evidence or make the acceptance result PASS.
    """
    def __init__(self, scenario):
        super().__init__(scenario["records"])
        self.scenario = scenario
        self.attempts = []

    def send(self, spec, context):
        self.attempts.append(expand(spec, context))
        try:
            return super().send(spec, context)
        except Refused:
            request = expand(spec, context)
            cleanup = []
            for item in self.scenario["plan"]["cleanup"]:
                if all(key in context for key in item.get("if_bound", [])):
                    cleanup.append(expand(item["request"], context))
            if request in cleanup:
                return Reply(200, {"data": {}})
            if request == expand(self.scenario["plan"]["operations"]["purge"], context):
                return Reply(200, expand(record(self.scenario, "/purge")["body"], context))
            raise


def execute(scenario, tmp_path, *, strict=False, **options):
    plan = scenario["plan"]
    validate_plan(plan)
    context = make_context(plan)
    journal = Journal(tmp_path / "run", mode="fixture", run_id=context["run_id"], site=context["site"],
        commit=context["release_commit"], manifest_sha256=digest(MANIFEST.read_bytes()), plan_sha256=digest(canonical(plan)))
    transport = Replay(scenario["records"]) if strict else FailureReplay(scenario)
    report = Harness(plan, transport, journal, context, manifest_path=MANIFEST, sleep=lambda _: None, **options).run()
    return report, transport, context


def failed(report, name):
    return any(row["assertion"] == name and row["status"] == "FAIL" for row in report["assertions"])


def test_full_recorded_flow_and_private_content_free_artifacts(scenario, tmp_path):
    report, transport, context = execute(scenario, tmp_path, strict=True)
    assert report["status"] == "PASS"
    assert report["passed"] == len(CHECKS) == 26
    assert report["failed"] == 0 and not report["production_accepted"]
    assert transport.position == len(scenario["records"])
    assert set(report["identifiers"]) >= {"binding", "gateway", "modal", "delivery", "cleanup", "index"}
    output = tmp_path / "run"
    assert output.stat().st_mode & 0o777 == 0o700
    for path in output.iterdir():
        raw = path.read_text()
        assert path.stat().st_mode & 0o777 == 0o600
        assert context["nonce"] not in raw
        assert context["question"] not in raw
        assert context["user_a"] not in raw
        assert context["user_b"] not in raw
        assert context["pdf_b64"] not in raw
    events = [json.loads(line) for line in (output / "evidence-journal.jsonl").read_text().splitlines()]
    assert [event for event in events if "assertion" in event and "type" not in event] == report["assertions"]
    assert [event for event in events if event.get("type") == "probe_detail"] == report["probe_details"]
    assert [{k: v for k, v in event.items() if k != "type"} for event in events if event.get("type") == "detail"] == report["details"]
    assert any(event.get("type") == "identifiers" for event in events)
    assert "قبول الإنتاج" in (output / "summary-ar.txt").read_text()


def test_private_capture_writes_external_view_envelopes_and_journals_hashes_only(scenario, tmp_path):
    capture_dir = tmp_path / "private-diagnostics"
    report, _, _ = execute(scenario, tmp_path, strict=True, private_capture_dir=capture_dir)
    view_a = json.loads((capture_dir / "view-a.private.json").read_bytes())
    view_b = json.loads((capture_dir / "view-b.private.json").read_bytes())
    assert set(view_a) == set(view_b) == {"vault_id", "status", "answer", "answer_mode", "citations", "warning"}
    assert view_a["answer"] and view_a["vault_id"]
    assert capture_dir.stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in capture_dir.iterdir())
    entries = [json.loads(line) for line in (tmp_path / "run" / "evidence-journal.jsonl").read_text().splitlines()]
    captures = [entry for entry in entries if entry.get("type") == "private_capture"]
    assert {entry["assertion"] for entry in captures} == {"student_a_view", "student_b_view"}
    assert all(set(entry) == {"type", "assertion", "bytes", "sha256"} and entry["bytes"] > 0 for entry in captures)
    assert view_a["answer"] not in json.dumps(report)
    assert view_a["answer"] not in json.dumps(captures)


def test_private_capture_refuses_a_directory_inside_the_checkout():
    with pytest.raises(Refused, match="private_capture_inside_checkout"):
        private_capture_directory(FIXTURE.parent)


def test_private_capture_runs_before_cleanup_after_a_failed_view_assertion(scenario, tmp_path):
    row = next(item for item in scenario["records"] if item["request"] == scenario["plan"]["operations"]["view_a"])
    row["body"]["message"]["answer"] = "private failed view"
    capture_dir = tmp_path / "private-diagnostics"
    report, _, _ = execute(scenario, tmp_path, private_capture_dir=capture_dir)
    captured = json.loads((capture_dir / "view-a.private.json").read_bytes())
    assert failed(report, "student_a_view")
    assert captured["answer"] == "private failed view"
    assert "private failed view" not in json.dumps(report)


@pytest.mark.parametrize(("path", "value", "assertion"), [
    ("source_id", "wrong-source", "source_binding"),
    ("binding.source_revision", 2, "source_binding"),
    ("binding.channel_id", "wrong-channel", "source_binding"),
    ("control.job_id", "wrong-job", "chain_binding"),
    ("control.source_id", "wrong-source", "chain_binding"),
    ("control.event_id", "wrong-event", "chain_binding"),
    ("control.payload_digest", "0" * 64, "chain_binding"),
    ("outbox.source_revision", 3, "chain_binding"),
    ("retrieval.owner_pseudonym", "other-owner", "chain_binding"),
    ("checkpoints.0.decision", "deny", "fresh_checkpoints"),
    ("checkpoints.0.issued_at_ms", 0, "fresh_checkpoints"),
    ("checkpoints.1.consumed_at_ms", 0, "fresh_checkpoints"),
    ("checkpoints.1.dependency_hash", "not-a-digest", "fresh_checkpoints"),
    ("checkpoints.2.policy_version", "stale", "fresh_checkpoints"),
    ("checkpoints.2.source_revision", 4, "fresh_checkpoints"),
    ("retrieval.tuple_filter", [], "authorised_retrieval"),
    ("retrieval.dependencies.0.resource.semester_id", "other-semester", "authorised_retrieval"),
    ("retrieval.dependencies", [], "authorised_retrieval"),
    ("gateway.permit_id", "unrelated-permit", "gateway_binding"),
    ("gateway.fallback_used", True, "gateway_binding"),
    ("gateway.processor", "openai", "gateway_binding"),
    ("gateway.manifest_digest", "0" * 64, "gateway_binding"),
    ("result.request_id", "other-request", "sealed_result"),
    ("result.dependency_hash", "0" * 64, "sealed_result"),
    ("result.deployment.workspace", "other-workspace", "sealed_result"),
    ("result.manifest_digest", "1" * 64, "sealed_result"),
    ("result.execution_id", "other-execution", "sealed_result"),
    ("result.provenance_in_aad", False, "sealed_result"),
    ("receipt.result_id", "other-result", "receipt_card"),
    ("receipt.card_count", 2, "receipt_card"),
    ("receipt.reference_only", False, "receipt_card"),
    ("receipt.dependency_hash", "0" * 64, "receipt_card"),
    ("delivery_gate.dependency_hash", "0" * 64, "receipt_card"),
])
def test_chain_tampering_fails_and_still_attempts_cleanup(scenario, tmp_path, path, value, assertion):
    suffix = "commissioning.acceptance_chain" if path.split(".")[0] in {"outbox", "receipt", "delivery_gate"} else "/chain"
    assign(record(scenario, suffix)["body"], path, value)
    report, transport, _ = execute(scenario, tmp_path)
    assert failed(report, assertion)
    assert not report["production_accepted"]
    assert any(r["method"] == "DELETE" and "/File/" in r["path"] for r in transport.attempts)


@pytest.mark.parametrize(("suffix", "path", "value", "assertion"), [
    ("/modal_execution", "request_id", "another-request", "modal_execution"),
    ("/modal_execution", "http_request_id", "another-http-request", "modal_execution"),
    ("/modal_execution", "execution_id", "", "modal_execution"),
    ("/modal_execution", "account_verified", False, "modal_execution"),
    ("/modal_execution", "deployment.model_id", "medmo-8b-fp8-spoof", "modal_execution"),
    ("/modal_execution", "deployment.content_manifest_sha256", "0" * 64, "modal_execution"),
    ("/modal_execution", "started_at_ms", 0, "modal_execution"),
    ("/modal_execution", "network_destination_verified", False, "modal_execution"),
    ("/negative_b", "retrieved_resources", ["another-course"], "student_b_retrieval"),
    ("/negative_b", "terminal", False, "student_b_retrieval"),
    ("/negative_b", "fallback_used", True, "student_b_retrieval"),
    ("/revocation_barrier", "held_before_view", False, "revocation_barrier"),
    ("commissioning.acceptance_revocation_state", "enrolled", True, "revoked_a_view"),
    ("commissioning.acceptance_revocation_state", "next_release", "allow", "revoked_a_view"),
    ("/failure", "fallback_requests", 1, "modal_unreachable"),
    ("/failure", "authorised", False, "modal_unreachable"),
    ("/failure", "fault_scope", "global", "modal_unreachable"),
    ("/failure", "plaintext_logged", True, "modal_unreachable"),
    ("/failure", "fault_restored", False, "modal_unreachable"),
    ("/hygiene", "complete", False, "no_plaintext"),
    ("/hygiene", "samples", [], "no_plaintext"),
    ("/hygiene", "backend_to_frappe_connections", 1, "no_plaintext"),
    ("/hygiene", "samples.0.content", "${nonce}", "no_plaintext"),
    ("/hygiene", "samples.0.collected", False, "no_plaintext"),
    ("/purge", "producers_drained", False, "tombstone_purge"),
    ("/purge", "writer_fenced", False, "tombstone_purge"),
    ("/purge", "vector_count", 1, "tombstone_purge"),
    ("/purge", "vault_count", 1, "tombstone_purge"),
    ("/purge", "state", "deleting", "tombstone_purge"),
])
def test_missing_or_forged_evidence_never_passes(scenario, tmp_path, suffix, path, value, assertion):
    assign(record(scenario, suffix)["body"], path, value)
    report, _, context = execute(scenario, tmp_path)
    assert failed(report, assertion)
    assert context["nonce"] not in json.dumps(report)


@pytest.mark.parametrize(("operation", "path", "value", "assertion"), [
    ("linkage", "message.service_bot_names", ["one", "two"], "linkage"),
    ("linkage", "message.native_dispatch_blocked", False, "linkage"),
    ("linkage", "message", "private-malformed-response", "linkage"),
    ("linkage", "message.flags", [], "linkage"),
    ("linkage", "message.flags.assistant_policy_lock_coverage", False, "linkage"),
    ("settings", "data.enable_openai_services", 1, "raven_openai_off"),
    ("gateway_ready", "verified", False, "gateway_ready"),
    ("gateway_ready", "pools.chat.upstream", "unverified", "gateway_ready"),
    ("gateway_ready", "deployment.workspace", "spoof", "gateway_ready"),
    ("retrieval_ready", "manifest_sha256", "0" * 64, "retrieval_ready"),
    ("capabilities", "hooks", [], "evidence_hooks"),
    ("capabilities", "release_commit", "0" * 40, "evidence_hooks"),
    ("identity_b", "message", "${user_a}", "student_identities"),
])
def test_preflight_failure_performs_no_writes(scenario, tmp_path, operation, path, value, assertion):
    spec = scenario["plan"]["operations"][operation]
    target = next(row for row in scenario["records"] if row["request"] == spec)
    assign(target["body"], path, value)
    report, transport, _ = execute(scenario, tmp_path)
    assert failed(report, assertion)
    assert all(r["method"] == "GET" for r in transport.attempts)


@pytest.mark.parametrize("status", [200, 401, 429, 500, 503])
def test_only_authorization_denials_count_for_student_b(scenario, tmp_path, status):
    spec = scenario["plan"]["operations"]["view_b"]
    row = next(row for row in scenario["records"] if row["request"] == spec)
    row["status"] = status
    row["body"] = {"message": {"answer": "remote-sensitive-text"}}
    report, _, _ = execute(scenario, tmp_path)
    assert failed(report, "student_b_view")
    assert "remote-sensitive-text" not in json.dumps(report)


def test_api_without_evidence_hook_fails_before_canary(scenario, tmp_path):
    row = record(scenario, "/capabilities")
    row.update(status=404, body={"error": "remote-sensitive-stack"})
    report, transport, _ = execute(scenario, tmp_path)
    assert failed(report, "evidence_hooks")
    assert all(r["method"] == "GET" for r in transport.attempts)
    assert "remote-sensitive" not in json.dumps(report)


def test_valid_answer_must_have_nonce_and_course_chapter_lesson(scenario, tmp_path):
    record(scenario, "raven_chat_bridge.vault.view_answer")["body"] = {"message": {"answer": "not enough"}}
    # Select the successful A response explicitly (the last view is a denial).
    row = next(r for r in scenario["records"] if r["request"] == scenario["plan"]["operations"]["view_a"])
    row["body"]["message"]["answer"] = "${nonce}"
    report, _, _ = execute(scenario, tmp_path)
    assert failed(report, "student_a_view")


def test_poll_deadline_does_not_spin_forever(scenario, tmp_path):
    rows = [r for r in scenario["records"] if r["request"]["path"].endswith("/index")]
    for r in rows:
        r.update(status=202, body={})
    ticks = iter(range(100))
    report, transport, _ = execute(scenario, tmp_path, timeout=1, clock=lambda: next(ticks))
    assert failed(report, "execution")
    assert len(transport.attempts) < 30


@pytest.mark.parametrize('status,body,code', [
    (200, {'state': 'refused-catalog_not_ready'}, 'catalog_not_ready'),
    (200, {'state': 'refused-install_transport_failed'}, 'install_transport_failed'),
    (200, {'state': 'refused-kwargs_json_required'}, 'kwargs_json_required'),
    (409, {'state': 'refused', 'reason': 'catalog_not_ready'}, 'catalog_not_ready'),
    (202, {'state': 'refused', 'reason': 'install_refused'}, 'install_refused'),
    (202, {'state': 'refused-AssertionError'}, 'install_refused'),
    (409, {'state': 'refused', 'reason': 'SECRET remote traceback'}, 'install_refused'),
])
def test_index_terminal_refusal_stops_poll_immediately_and_preserves_safe_reason(scenario, tmp_path, status, body, code):
    rows = [r for r in scenario['records'] if r['request']['path'].endswith('/index')]
    for row in rows:
        row.update(status=status, body=body)
    report, transport, _ = execute(scenario, tmp_path, timeout=900)
    assert report['production_accepted'] is False
    assert any(r['assertion'] == 'execution' and r['code'] == code for r in report['assertions'])
    assert len([r for r in transport.attempts if r['path'].endswith('/index')]) == 1
    assert 'SECRET' not in json.dumps(report)


def test_real_gateway_egress_validator_no_network_and_no_environment_drift(monkeypatch):
    monkeypatch.setenv("ASSISTANT_MODAL_MANIFEST", "original-path")
    monkeypatch.setenv("ASSISTANT_MODAL_PROFILE", "non-serving-test")
    assert egress_dry_run(MANIFEST)
    assert os.environ["ASSISTANT_MODAL_MANIFEST"] == "original-path"
    assert os.environ["ASSISTANT_MODAL_PROFILE"] == "non-serving-test"


def test_config_probe_has_a_positive_control(monkeypatch):
    from tools.acceptance_v2 import policy
    monkeypatch.setattr(policy.GatewaySettings, "validate_egress", lambda _s: (_ for _ in ()).throw(ValueError("sensitive-exception")))
    with pytest.raises(ValueError):
        egress_dry_run(MANIFEST)


def test_allowing_openai_is_a_failed_probe(monkeypatch):
    from tools.acceptance_v2 import policy
    monkeypatch.setattr(policy.GatewaySettings, "validate_egress", lambda _s: None)
    assert not egress_dry_run(MANIFEST)


def test_exact_replay_rejects_different_role():
    replay = Replay([{"request": {"target": "student_a", "method": "GET", "path": "/api/x"}, "status": 200, "body": {}}])
    with pytest.raises(Refused, match="fixture_request_mismatch"):
        replay.send({"target": "admin", "method": "GET", "path": "/api/x"}, {})


def test_expansion_is_literal_and_quotes_native_path_segments():
    assert expand({"path": "/api/resource/User/${user}"}, {"user": "a/b@example.invalid"}) == {"path": "/api/resource/User/a%2Fb%40example.invalid"}
    assert expand("${number}", {"number": 7}) == 7
    assert expand("literal $(do-nothing) ${value}", {"value": "`text`"}) == "literal $(do-nothing) `text`"
    with pytest.raises(Refused):
        expand("${missing}", {})


@pytest.mark.parametrize(("field", "value"), [("target", "student_a"), ("path", "/api/resource/Raven%20Settings"), ("path", "/api/method/arbitrary"), ("method", "PATCH")])
def test_lifecycle_plan_cannot_change_settings_or_execute_rpc(scenario, field, value):
    scenario["plan"]["canary"][0]["request"][field] = value
    with pytest.raises(Refused):
        validate_plan(scenario["plan"])


def test_native_user_writes_and_student_owner_claims_are_not_planned(scenario):
    scenario["plan"]["canary"][0]["request"]["method"] = "DELETE"
    with pytest.raises(Refused, match="students_must_be_preprovisioned"):
        validate_plan(scenario["plan"])


def test_pdf_has_valid_offsets_and_contains_fresh_phrase():
    from io import BytesIO

    from pypdf import PdfReader
    raw = pdf_bytes("UNI-abcd-0123-ef45")
    reader = PdfReader(BytesIO(raw), strict=True)
    assert len(reader.pages) == 1
    assert "UNI-abcd-0123-ef45" in reader.pages[0].extract_text()


def test_cli_dry_run_never_opens_tokens_or_sockets(tmp_path, monkeypatch, capsys):
    from tools.acceptance_v2 import transport
    monkeypatch.setattr(transport, "load_token", lambda *_a, **_k: pytest.fail("credential access"))
    assert main(["--dry-run", "--output", str(tmp_path / "run")]) == 0
    assert "PASS" in capsys.readouterr().out
    report = json.loads((tmp_path / "run" / "acceptance-report.json").read_bytes())
    assert report["mode"] == "fixture" and report["production_accepted"] is False


def test_cli_refuses_output_reuse_without_altering_evidence(tmp_path):
    output = tmp_path / "run"
    output.mkdir()
    sentinel = output / "acceptance-report.json"
    sentinel.write_text("sentinel")
    assert main(["--dry-run", "--output", str(output)]) == 2
    assert sentinel.read_text() == "sentinel"


def test_synthetic_plan_is_refused_live_before_any_network(scenario, tmp_path, monkeypatch):
    from tools.acceptance_v2 import transport
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(scenario["plan"]))
    monkeypatch.setattr(transport.Live, "send", lambda *_a, **_k: pytest.fail("live call"))
    assert main(["--plan", str(plan_path), "--manifest", str(MANIFEST), "--output", str(tmp_path / "run")]) == 1
    report = json.loads((tmp_path / "run" / "acceptance-report.json").read_bytes())
    assert report["production_accepted"] is False and failed(report, "configuration")
    assert report["probe_details"][0]["assertion"] == "configuration"
    assert report["probe_details"][0]["cause"] == {"exception": "Refused", "code": "synthetic_plan_forbidden_live"}


def test_broken_fixture_returns_nonzero_without_echoing_remote_text(scenario, tmp_path, capsys):
    record(scenario, "/chain")["body"]["gateway"]["processor"] = "remote-sensitive-provider"
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(scenario))
    assert main(["--dry-run", "--fixture", str(path), "--output", str(tmp_path / "run")]) == 1
    assert "remote-sensitive" not in capsys.readouterr().out


def test_fresh_nonce_and_run_id_for_each_execution(scenario):
    a, b = make_context(scenario["plan"]), make_context(copy.deepcopy(scenario["plan"]))
    assert a["run_id"] != b["run_id"] and a["nonce"] != b["nonce"]
    assert a["pdf_b64"] != b["pdf_b64"]
    for context in (a, b):
        assert context['nonce'] == context['grounded_nonce'] != context['general_nonce']
        for key in ('grounded_nonce', 'general_nonce'):
            assert re.fullmatch(r'UNI-(?:[0-9a-f]{4}-){2}[0-9a-f]{4}', context[key])


@pytest.mark.parametrize("operation", ["native_chain", "canary_state", "revocation_state"])
def test_native_evidence_accepts_normal_frappe_message_envelope(scenario, tmp_path, operation):
    spec = scenario["plan"]["operations"][operation]
    row = next(r for r in scenario["records"] if r["request"] == spec)
    row["body"] = {"message": row["body"]}
    report, _, _ = execute(scenario, tmp_path, strict=True)
    assert report["status"] == "PASS"


@pytest.mark.parametrize('tamper', [False, True])
def test_native_aad_evidence_requires_same_ciphertext_before_real_vault_view(scenario, tmp_path, tamper):
    chain = record(scenario, '/chain')['body']
    native = record(scenario, 'commissioning.acceptance_chain')['body']
    result = chain['result']
    result.update(seal_verified=False, digests_verified=True, provenance_in_aad=True, aad_digest='a' * 64, ciphertext_digest='b' * 64)
    native['sealed_result'] = {'result_id': result['result_id'], 'dependency_hash': result['dependency_hash'],
        'aad_digest': 'a' * 64, 'ciphertext_digest': ('c' if tamper else 'b') * 64,
        'provenance': {'gateway_request_id': chain['gateway']['http_request_id'], 'permit_id': result['permit_id']}}
    report, _, _ = execute(scenario, tmp_path)
    if tamper:
        assert failed(report, 'sealed_result')
    else:
        assert report['status'] == 'PASS'


@pytest.mark.parametrize('mode,coverage,passed', [('fresh_reads', False, True), ('policy_locks', True, True),
    ('policy_locks', False, False), ('fresh_reads', True, False), ('unknown', True, False), (None, True, False)])
def test_authorization_mode_is_explicit_and_coverage_is_mode_specific(scenario, tmp_path, mode, coverage, passed):
    status = record(scenario, 'commissioning.linkage_status')['body']['message']
    status['authorization_mode'] = mode
    status['flags']['assistant_policy_lock_coverage'] = coverage
    report, transport, _ = execute(scenario, tmp_path)
    assert (report['status'] == 'PASS') is passed
    if not passed:
        assert failed(report, 'linkage')
        assert all(r['method'] == 'GET' for r in transport.attempts)


@pytest.mark.parametrize('mode', ['grounded', 'general'])
@pytest.mark.parametrize('stage', ['scope', 'generation', 'delivery', 'view'])
def test_fresh_reads_requires_each_live_release_checkpoint(scenario, tmp_path, mode, stage):
    status = record(scenario, 'commissioning.linkage_status')['body']['message']
    status['authorization_mode'] = 'fresh_reads'
    status['flags']['assistant_policy_lock_coverage'] = False
    if stage in {'scope', 'generation'}:
        chain = record(scenario, '/chain', mode=mode)['body']
        chain['checkpoints'] = [p for p in chain['checkpoints'] if p['stage'] != stage]
        expected = 'fresh_checkpoints' if mode == 'grounded' else 'general.fresh_checkpoints'
    elif stage == 'delivery':
        native = record(scenario, 'commissioning.acceptance_chain', mode=mode)['body']
        native['receipt']['current_gate'] = 'deny'
        expected = 'receipt_card' if mode == 'grounded' else 'general.receipt_card'
    else:
        view = next(r for r in scenario['records'] if r.get('flow', 'grounded') == mode
            and r['request'] == scenario['plan']['operations']['view_a'])
        view['status'] = 403
        expected = 'student_a_view' if mode == 'grounded' else 'general.student_a_view'
    report, _, _ = execute(scenario, tmp_path)
    assert report['status'] == 'FAIL'
    assert any(row['assertion'] == expected and row['status'] == 'FAIL'
        for row in report['assertions'] + report['details'])


@pytest.mark.parametrize('mode', ['grounded', 'general'])
def test_acceptance_retains_modal_rewritten_http_id(scenario, tmp_path, mode):
    modal = record(scenario, '/modal_execution', mode=mode)['body']
    modal['modal_http_request_id'] = '7be1fe3d-a95a-4900-ade0-0d7fa065028f'
    report, _, _ = execute(scenario, tmp_path)
    assert report['status'] == 'PASS'
    key = 'modal' if mode == 'grounded' else 'general_modal'
    assert report['identifiers'][key]['modal_http_request_id'] == modal['modal_http_request_id']
    assert report['identifiers'][key]['http_request_id'] != modal['modal_http_request_id']
