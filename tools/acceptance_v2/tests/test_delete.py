"""DELETE acceptance and recovery, kept inside ACCEPT-DELETE-202's owned tree."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tools.acceptance_v2.harness import Harness
from tools.acceptance_v2.harness import Journal as RealJournal
from tools.acceptance_v2.run import FIXTURE, validate_live_recovery, validate_plan
from tools.acceptance_v2.transport import Live, NativeClient, Refused, Reply

DELETE = {"target": "admin", "method": "DELETE", "path": "/api/resource/File/temporary"}
PROBE = {"target": "evidence", "method": "GET", "path": "/v2/acceptance/purge"}
RESOURCE = {"site": "university.invalid", "resource_id": "temporary", "version_id": "v1"}
PROOF = {"run_id": "run", "resource": RESOURCE, "state": "purged", "tombstone_id": "t1",
    "writer_fenced": True, "producers_drained": True, "readback_verified": True,
    "vector_count": 0, "text_count": 0, "vault_count": 0, "writer_receipt_id": "w1"}


class Wire:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def send(self, request, _context):
        self.calls.append(request)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


class Journal:
    report = {"mode": "fixture"}

    def check(self, *_args):
        return True

    def ids(self, *_args):
        pass

    def probe_detail(self, *_args, **_kwargs):
        pass

    def cleanup_retry(self, *_args, **_kwargs):
        pass

    def assertion_detail(self, *_args, **_kwargs):
        pass


def harness(replies, *, cleanup=()):
    timer = [0]
    def sleep(seconds):
        timer[0] += seconds
    return Harness({"cleanup": cleanup, "operations": {"purge": PROBE}}, Wire(replies), Journal(),
        {"run_id": "run", "started_ms": 1, "negative_custom_questions": [], "resource": RESOURCE},
        manifest_path=None, timeout=2, interval=1, clock=lambda: timer[0], sleep=sleep)


def asynchronous():
    return {"request": DELETE, "delete_evidence": {"request": PROBE, "resource": RESOURCE}}


@pytest.mark.parametrize("state", ["purged", "tombstoned"])
def test_202_message_waits_for_bound_evidence_before_next_action(state):
    proof = {**PROOF, "state": state}
    instance = harness([Reply(202, {"message": "ok"}), Reply(202, {}), Reply(200, proof), Reply(200, {})])
    instance.action(asynchronous())
    instance.action({"request": {**DELETE, "path": "/api/resource/File/next"}})
    assert instance.transport.calls == [DELETE, PROBE, PROBE, {**DELETE, "path": "/api/resource/File/next"}]


def test_202_without_evidence_times_out_closed_and_never_resends_delete():
    instance = harness([Reply(202, {"message": "ok"}), Reply(202, {}), Reply(202, {})])
    with pytest.raises(Refused, match="delete_evidence_timeout"):
        instance.action(asynchronous())
    assert instance.transport.calls == [DELETE, PROBE, PROBE]
    assert not instance.completed_actions


def test_202_without_reviewed_evidence_fails_closed():
    instance = harness([Reply(202, {"message": "ok"})])
    with pytest.raises(Refused, match="delete_evidence_required"):
        instance.action({"request": DELETE})


@pytest.mark.parametrize("status", [200, 204])
def test_synchronous_delete_and_repeated_cleanup_are_idempotent(status):
    instance = harness([Reply(status, {}), Reply(200, PROOF)], cleanup=[{"request": DELETE}])
    instance.cleanup()
    instance.cleanup()
    assert instance.transport.calls == [DELETE, PROBE]


@pytest.mark.parametrize("status", [201, 301, 400, 401, 403, 404, 409, 429, 500, 503])
def test_other_delete_statuses_fail(status):
    instance = harness([Reply(status, {})])
    with pytest.raises(Refused, match="canary_action_failed"):
        instance.action({"request": DELETE})


@pytest.mark.parametrize("field,value", [("run_id", "other"), ("resource", {}), ("tombstone_id", ""),
    ("writer_fenced", False), ("producers_drained", False), ("readback_verified", False),
    ("state", "deleting"), ("vector_count", 1), ("text_count", False), ("vault_count", 1)])
def test_wrong_or_incomplete_delete_evidence_is_refused(field, value):
    instance = harness([Reply(202, {"message": "ok"}), Reply(200, {**PROOF, field: value})])
    with pytest.raises(Refused, match="delete_evidence_mismatch"):
        instance.action(asynchronous())


def test_cleanup_continues_restoration_after_file_failure_and_retries_only_evidence():
    restore = {"target": "admin", "method": "POST", "path": "/api/resource/LMS%20Enrollment",
        "data": {"course": "canary", "member": "student"}}
    instance = harness([Reply(202, {"message": "ok"}), Reply(503, {}), Reply(200, {"data": {"name": "restored"}}),
        Reply(200, PROOF), Reply(200, PROOF)], cleanup=[asynchronous(), {"request": restore}])
    with pytest.raises(Refused, match="cleanup_actions_unverified"):
        instance.cleanup()
    assert instance.transport.calls == [DELETE, PROBE, restore]
    instance.cleanup()
    instance.cleanup()
    assert instance.transport.calls == [DELETE, PROBE, restore, PROBE, PROBE]


def test_cleanup_delete_retries_one_500_after_two_seconds():
    instance = harness([Reply(500, {}), Reply(204, {}), Reply(200, PROOF)], cleanup=[{"request": DELETE}])
    sleeps = []
    instance.sleep = sleeps.append
    instance.cleanup()
    assert instance.transport.calls == [DELETE, DELETE, PROBE]
    assert sleeps == [2]


def test_cleanup_failed_request_has_one_probe_detail(tmp_path):
    instance = harness([Reply(409, {})], cleanup=[{"request": DELETE}])
    instance.journal = RealJournal(tmp_path / "report", mode="fixture", run_id="run", site="university.invalid",
        commit="a" * 40, manifest_sha256="b" * 64, plan_sha256="c" * 64)
    with pytest.raises(Refused, match="cleanup_actions_unverified"):
        instance.cleanup()
    entries = [json.loads(line) for line in (tmp_path / "report" / "evidence-journal.jsonl").read_text().splitlines()]
    details = [entry for entry in entries if entry.get("type") == "probe_detail" and entry["assertion"] == "tombstone_purge"]
    assert len(details) == 1
    assert details[0]["http_status"] == 409


def test_failed_setup_recovers_file_id_for_finally_cleanup_without_repeating_post():
    post = {"target": "admin", "method": "POST", "path": "/api/resource/File", "data": {"file_name": "run.pdf"}}
    read = {**post, "method": "GET"}
    read.pop("data")
    spec = {"request": post, "capture": {"file_id": "data.name"},
        "reconcile": {"request": read, "expected": {"data.file_name": "run.pdf"}}}
    instance = harness([Refused("transport_unavailable"), Reply(200, {"data": [{"name": "temporary", "file_name": "run.pdf"}]}),
        Reply(204, {}), Reply(200, PROOF)], cleanup=[{"request": DELETE}])
    with pytest.raises(Refused, match="transport_unavailable"):
        instance.action(spec)
    assert instance.context["file_id"] == "temporary"
    instance.cleanup()
    instance.cleanup()
    assert instance.transport.calls == [post, read, DELETE, PROBE]


@pytest.mark.parametrize("rows", [[], [{"name": "a"}, {"name": "b"}], [{"name": "a", "file_name": "foreign.pdf"}]])
def test_ambiguous_setup_is_never_retried_or_captured(rows):
    post = {"target": "admin", "method": "POST", "path": "/api/resource/File"}
    spec = {"request": post, "capture": {"file_id": "data.name"}, "reconcile": {
        "request": {**post, "method": "GET"}, "expected": {"data.file_name": "run.pdf"}}}
    instance = harness([Refused("transport_unavailable"), Reply(200, {"data": rows}), Reply(200, {"data": rows})])
    for _ in range(2):
        with pytest.raises(Refused):
            instance.action(spec)
    assert sum(r["method"] == "POST" for r in instance.transport.calls) == 1
    assert "file_id" not in instance.context


class Response:
    def __init__(self, status, raw):
        self.status, self.raw, self.headers = status, raw, {}

    def read(self, limit):
        return self.raw[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass


@pytest.mark.parametrize("status,raw,body", [(202, b'{"message":"ok"}', {"message": "ok"}),
    (204, b"", {}), (200, b'{"message":"ok"}', {"message": "ok"}), (503, b"private remote error", {})])
def test_live_native_transport_preserves_real_frappe_status_and_message(status, raw, body):
    client = NativeClient("https://native.invalid", "synthetic:token")
    client._opener = SimpleNamespace(open=lambda *_args, **_kwargs: Response(status, raw))
    live = Live({"admin": {"origin": "https://native.invalid"}})
    live.clients["admin"] = client
    with pytest.raises(Refused, match='delete_capability_required_before_mutation'):
        live.send(DELETE, {})
    assert client.request_reply('DELETE', DELETE['path']) == Reply(status, body)


def test_delete_capture_of_nonexistent_data_is_refused_before_mutation():
    plan = json.loads(FIXTURE.read_bytes())["plan"]
    plan["cleanup"][0]["capture"] = {"removed": "data"}
    with pytest.raises(Refused, match="delete_has_no_document_capture"):
        validate_plan(plan)


@pytest.mark.parametrize("kind", ["delete_evidence", "reconcile"])
def test_readback_cannot_mutate_or_target_native_methods(kind):
    plan = json.loads(FIXTURE.read_bytes())["plan"]
    action = plan["cleanup"][0] if kind == "delete_evidence" else plan["canary"][-1]
    action[kind] = {"request": {"target": "admin", "method": "POST", "path": "/api/method/arbitrary"},
        "resource": RESOURCE, "expected": {"data.name": "temporary"}}
    with pytest.raises(Refused):
        validate_plan(plan)


def test_successful_setup_post_does_not_suppress_later_restoration():
    post = {"target": "admin", "method": "POST", "path": "/api/resource/LMS%20Enrollment"}
    instance = harness([Reply(201, {}), Reply(201, {}), Reply(200, PROOF)], cleanup=[{"request": post}])
    instance.action({"request": post})
    instance.cleanup()
    instance.cleanup()
    assert instance.transport.calls == [post, post, PROBE]


def test_signed_transport_refusal_is_not_replaced_with_native_delete_acknowledgement():
    instance = harness([Reply(202, {"message": "ok"}), Refused("response_signature_refused")])
    with pytest.raises(Refused, match="response_signature_refused"):
        instance.action(asynchronous())
    assert not instance.completed_actions


def test_unsigned_or_wrong_run_evidence_cannot_complete_live_setup():
    plan = json.loads(FIXTURE.read_bytes())["plan"]
    plan["synthetic"] = False
    with pytest.raises(Refused, match="canary_reconciliation_required"):
        validate_live_recovery(plan)


def test_failed_setup_runs_independent_restoration_and_reports_failure(tmp_path):
    file_post = {"target": "admin", "method": "POST", "path": "/api/resource/File"}
    file_read = {**file_post, "method": "GET"}
    restore = {"target": "admin", "method": "POST", "path": "/api/resource/LMS%20Enrollment"}
    instance = harness([Refused("transport_unavailable"),
        Reply(200, {"data": [{"name": "temporary", "file_name": "run.pdf"}]}),
        Reply(204, {}), Reply(201, {}), Reply(200, PROOF)],
        cleanup=[{"request": DELETE}, {"request": restore}])
    instance.journal = RealJournal(tmp_path / "report", mode="fixture", run_id="run", site="university.invalid",
        commit="a" * 40, manifest_sha256="b" * 64, plan_sha256="c" * 64)
    instance.preflight = lambda: None
    def setup():
        instance.action({"request": file_post, "capture": {"file_id": "data.name"},
            "reconcile": {"request": file_read, "expected": {"data.file_name": "run.pdf"}}})
    instance.canary = setup
    instance.transport.finish = lambda: None
    report = instance.run()
    assert instance.transport.calls == [file_post, file_read, DELETE, restore, PROBE]
    assert instance.cleanup_verified
    assert report["status"] == "FAIL" and report["production_accepted"] is False
    assert any(r["assertion"] == "execution" and r["status"] == "FAIL" for r in report["assertions"])
    assert not any("run.pdf" in p.read_text() for p in (tmp_path / "report").iterdir())


def test_cleanup_retries_failed_setup_readback_to_find_committed_temporary_file():
    post = {"target": "admin", "method": "POST", "path": "/api/resource/File"}
    read = {**post, "method": "GET"}
    instance = harness([Refused("transport_unavailable"), Reply(503, {}),
        Reply(200, {"data": [{"name": "temporary", "file_name": "run.pdf"}]}),
        Reply(204, {}), Reply(200, PROOF)], cleanup=[{"request": DELETE, "if_bound": ["file_id"]}])
    with pytest.raises(Refused, match="canary_reconciliation_failed"):
        instance.action({"request": post, "capture": {"file_id": "data.name"},
            "reconcile": {"request": read, "expected": {"data.file_name": "run.pdf"}}})
    instance.cleanup()
    assert instance.context["file_id"] == "temporary"
    assert instance.transport.calls == [post, read, read, DELETE, PROBE]
    assert not instance.recovery_actions
