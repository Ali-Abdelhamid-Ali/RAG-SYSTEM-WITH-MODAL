"""Offline probe diagnostics, fail-closed validation and bounded read retries."""
import json
from urllib.error import HTTPError

import jsonschema
import pytest

from test.tools.acceptance_v2.test_harness import MANIFEST
from tools.acceptance_v2.harness import Harness, Journal, Stop, canonical, digest, make_context
from tools.acceptance_v2.probes import linkage
from tools.acceptance_v2.run import FIXTURE
from tools.acceptance_v2.transport import Refused, Replay, Reply
from tools.raven_linkage.client import RestError


class ProbeReplay(Replay):
    def __init__(self, records):
        super().__init__(records)
        self.faults = []
        self.fault_path = records[0]["request"]["path"]
        self.attempts = []

    def send(self, spec, context):
        self.attempts.append(spec)
        if spec["path"] == self.fault_path and self.faults:
            fault = self.faults.pop(0)
            if isinstance(fault, Exception):
                raise fault
            return fault
        return super().send(spec, context)


@pytest.fixture
def probe(tmp_path):
    scenario = json.loads(FIXTURE.read_bytes())
    plan = scenario["plan"]
    context = make_context(plan)
    journal = Journal(tmp_path / "run", mode="fixture", run_id=context["run_id"], site=context["site"],
        commit=context["release_commit"], manifest_sha256=digest(MANIFEST.read_bytes()), plan_sha256=digest(canonical(plan)))
    transport = ProbeReplay(scenario["records"])
    sleeps = []
    harness = Harness(plan, transport, journal, context, manifest_path=MANIFEST, sleep=sleeps.append)
    yield harness, transport, journal, sleeps
    if not journal._stream.closed:
        journal._stream.close()


def journal_details(journal):
    entries = [json.loads(line) for line in (journal.output / "evidence-journal.jsonl").read_text().splitlines()]
    details = [entry for entry in entries if entry.get("type") == "probe_detail"]
    assert details == journal.report["probe_details"]
    return details


@pytest.mark.parametrize(("exc", "status", "code"), [
    (Refused("transport_unavailable"), None, "transport_unavailable"),
    (TimeoutError("private response and credential"), None, None),
    (RestError(503), 503, None),
    (HTTPError("https://private.invalid/secret", 502, "private response", {}, None), 502, None),
])
def test_transport_error_journals_both_attempts_and_retries_once(probe, exc, status, code):
    harness, transport, journal, sleeps = probe
    transport.faults = [exc]
    assert harness.preflight_probe("linkage", "linkage", linkage)
    details = journal_details(journal)
    assert len(details) == 2
    assert details[0]["cause"] == {"exception": type(exc).__name__, "code": code}
    assert details[0]["http_status"] == status
    assert details[0]["clauses"] == []
    assert details[1]["cause"] == {"exception": None, "code": "verified"}
    assert sleeps == [2] and len(transport.attempts) == 2
    assert len(journal.report["assertions"]) == 1
    assert journal.report["assertions"][0]["status"] == "PASS"
    assert "private" not in json.dumps(journal.report)
    assert all(request["method"] == "GET" for request in transport.attempts)


def test_second_transport_failure_is_final(probe):
    harness, transport, journal, sleeps = probe
    transport.faults = [Refused("transport_unavailable")] * 3
    assert not harness.preflight_probe("linkage", "linkage", linkage)
    assert len(journal_details(journal)) == 2
    assert sleeps == [2] and len(transport.attempts) == 2
    assert len(transport.faults) == 1
    assert journal.report["assertions"][0]["code"] == "missing_or_invalid_evidence"


@pytest.mark.parametrize("status", [401, 502, 503])
def test_http_reply_status_survives_call_and_retry(probe, status):
    harness, transport, journal, sleeps = probe
    transport.faults = [Reply(status, {"private": "remote body"})]
    assert harness.preflight_probe("linkage", "linkage", linkage)
    first, second = journal_details(journal)
    assert first["cause"] == {"exception": "Refused", "code": "required_hook_or_request_unavailable"}
    assert first["http_status"] == status
    assert second["cause"]["code"] == "verified"
    assert sleeps == [2]
    assert "private" not in json.dumps(journal.report)


def test_validator_false_names_every_false_clause_and_never_retries(probe):
    harness, transport, journal, sleeps = probe
    status = transport.records[0]["body"]["message"]
    status.update(bot_ready=False, service_bot_names=["private unexpected bot"])
    status["flags"]["assistant_generation_enabled"] = False
    with pytest.raises(Stop):
        harness.preflight()
    first = journal_details(journal)[0]
    assert first["cause"] == {"exception": None, "code": "validator_false"}
    assert first["clauses"] == ["bot_ready", "service_bot_names", "assistant_generation_enabled"]
    assert len([r for r in transport.attempts if r["path"] == transport.fault_path]) == 1
    assert sleeps == []
    assert "private" not in json.dumps(journal.report)
    assert all(request["method"] == "GET" for request in transport.attempts)


@pytest.mark.parametrize(("body", "clause"), [
    ({}, "message_object"), ({"message": "private malformed response"}, "message_object"),
    ({"message": {"flags": []}}, "flags_object"),
])
def test_malformed_validator_envelope_is_not_retried(probe, body, clause):
    harness, transport, journal, sleeps = probe
    transport.records[0]["body"] = body
    assert not harness.preflight_probe("linkage", "linkage", linkage)
    assert journal_details(journal)[0]["clauses"] == [clause]
    assert len(transport.attempts) == 1 and sleeps == []


def test_validator_exception_is_content_free_and_not_retried(probe):
    harness, transport, journal, sleeps = probe

    def invalid(_body):
        raise ValueError("private response body")

    assert not harness.preflight_probe("linkage", "linkage", invalid)
    detail = journal_details(journal)[0]
    assert detail["cause"] == {"exception": "ValueError", "code": None}
    assert detail["clauses"] == ["validator_error"]
    assert sleeps == [] and len(transport.attempts) == 1
    assert "private" not in json.dumps(journal.report)


@pytest.mark.parametrize("exc", [Refused("invalid_response_json"), Refused("response_signature_refused"), KeyError("private")])
def test_non_transport_refusals_and_shape_errors_are_not_retried(probe, exc):
    harness, transport, journal, sleeps = probe
    transport.faults = [exc]
    assert not harness.preflight_probe("linkage", "linkage", linkage)
    assert len(journal_details(journal)) == 1
    assert sleeps == [] and len(transport.attempts) == 1


def test_identity_sibling_retries_only_the_failed_read(probe):
    harness, transport, journal, sleeps = probe
    transport.fault_path = harness.plan["operations"]["identity_b"]["path"]
    # The native identity paths are shared, so select by target as well.
    original_send = transport.send

    def send(spec, context):
        if spec["target"] == "student_b" and spec["path"] == transport.fault_path and not sleeps:
            transport.faults = [TimeoutError("private credential")]
        return original_send(spec, context)

    transport.send = send
    harness.preflight()
    details = [d for d in journal_details(journal) if d["assertion"] == "student_identities"]
    assert len(details) == 3
    assert [d["cause"]["exception"] for d in details] == [None, "TimeoutError", None]
    assert sleeps == [2]
    assert len([r for r in transport.attempts if r["target"] == "student_a"]) == 1
    assert len(journal.report["assertions"]) == 7
    assert all(c["status"] == "PASS" for c in journal.report["assertions"])


def test_report_schema_accepts_details_and_legacy_absence(probe):
    harness, _, journal, _ = probe
    harness.preflight()
    report = journal.finish()
    schema = json.loads(FIXTURE.parent.parent.joinpath("evidence.schema.json").read_text())
    jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(report)
    assert report["probe_details"] == journal_details(journal)
    del report["probe_details"]
    jsonschema.validate(report, schema)
    # Diagnostics never add properties to the legacy check records.
    assert all(set(check) == {"assertion", "status", "code", "at"} for check in report["assertions"])
