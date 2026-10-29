"""Behavioral local observer checks: injected HTTP only, never a live session."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from html import escape
import json

import pytest

from tools.langsmith_verification import rehearsal_evidence as module
from tools.langsmith_verification.receipt_collection import Artifact, EvidenceRefused, canonical, sha

NOW = datetime(2026, 10, 14, 12, tzinfo=timezone.utc)
COMMIT = "a" * 40
QUESTION = "Explain NEVERTEXTCANARY?"
ANSWER = "ANSWERPRIVATE & <>\r\nكتاب [S1]"


def artifact(directory, name, value):
    raw = canonical(value)
    path = directory / name
    path.write_bytes(raw)
    return Artifact(path, sha(raw))


class Response:
    def __init__(self, url, message):
        self.url, self.status_code, self.history = url, 200, []
        self.raw = canonical({"message": message})
        self.closed = False

    def iter_content(self, chunk_size):
        for start in range(0, len(self.raw), chunk_size):
            yield self.raw[start:start + chunk_size]

    def close(self):
        self.closed = True


class Harness:
    def __init__(self, tmp_path):
        self.path = tmp_path
        self.dataset = artifact(tmp_path, "dataset.json", {
            "schema": "student-simulation-questions/1", "id": "unit-file", "site": module.SITE,
            "student": {"owner_user_id": "student-1@example.invalid", "parent_channel_id": "parent1"},
            "conversations": [{"id": "c1", "questions": [{"id": "q1", "language": "en",
                "kind": "in_sources", "text": QUESTION}]}]})
        self.rubric = artifact(tmp_path, "rubric.json", {"id": "rubric-1"})
        self.sent = {"schema": "raven-rehearsal-sent/1", "case_id": "q1", "dataset_sha256": self.dataset.sha256,
            "owner_user_id": "student-1@example.invalid", "site": module.SITE, "parent_channel_id": "parent1",
            "channel_id": "thread1", "question_message_id": "question1", "source_revision": 7,
            "sent_at": "2026-10-14T11:00:00Z", "window_start": "2026-10-14T10:59:59Z"}
        self.manifest = artifact(tmp_path, "manifest.json", {"schema": "rag-assistant-release/1", "commit": COMMIT,
            "images": [{"role": "app", "ref": "rag-assistant-app:unit", "config_digest": "sha256:" + "b" * 64}]})
        self.bridge = artifact(tmp_path, "bridge.json", {"schema": "raven-rehearsal-bridge-install/1", "commit": COMMIT,
            "container_id": "c" * 64, "source_tree_sha256": "d" * 64, "archive_tree_sha256": "d" * 64,
            "installed_at": "2026-10-14T10:00:00Z", "restarted_at": "2026-10-14T10:01:00Z", "installed": True, "restarted": True})
        self.site = artifact(tmp_path, "site-metadata.json", {"schema": "raven-rehearsal-site-metadata/1", "site": module.SITE,
            "container_id": "c" * 64, "frappe_version": "16.34.0", "site_timezone": "Africa/Cairo",
            "observed_at": "2026-10-14T10:30:00Z", "timezone_source": "frappe.client.get_single_value:System Settings.time_zone",
            "version_source": "importlib.metadata.version:frappe"})
        self.sent.update(site_timezone="Africa/Cairo", site_metadata_sha256=self.site.sha256)
        self.runtime = {"schema": "raven-rehearsal-runtime/1", "observed_at": NOW.isoformat(), "commit": COMMIT,
            "release_manifest_sha256": self.manifest.sha256, "containers": {},
            "bridge": {"container_id": "c" * 64, "source_tree_sha256": "d" * 64}}
        for service, identity in (("api", "e"), ("dispatcher", "f")):
            self.runtime["containers"][service] = {"id": identity * 64, "image": "sha256:" + "b" * 64,
                "image_ref": "rag-assistant-app:unit", "started_at": "2026-10-14T10:00:00Z", "running": True,
                "labels": {"com.docker.compose.project": "rag-assistant", "com.docker.compose.service": service}}
        self.job = str(module.deterministic_job_id(module.SITE, "thread1", "question1", 7))
        self.reply_id = str(module.deterministic_reply_id(module.SITE, "thread1", "question1", 7))
        self.question = {"name": "question1", "owner": "student-1@example.invalid", "channel_id": "thread1",
            "is_bot_message": 0, "text": QUESTION, "creation": self.sent["sent_at"], "modified": self.sent["sent_at"]}
        self.reply = {"name": self.reply_id, "channel_id": "thread1", "is_bot_message": 1,
            "text": "<p>" + escape(ANSWER).replace("\n", "<br>") + "</p>",
            "creation": "2026-10-14T11:59:00Z", "modified": "2026-10-14T11:59:00Z"}
        self.status = {"job_id": self.job, "status": "delivered", "updated_at": "2026-10-14T11:59:01Z"}
        self.calls, self.responses, self.snapshots = [], [], []
        self.response_hook = lambda response, number: None
        self.snapshot_hook = lambda snapshot, number: None

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        assert url in (module.ORIGIN + module.STATUS, module.ORIGIN + module.BATCH)
        assert kwargs["headers"] == {"Host": module.SITE}
        assert kwargs["allow_redirects"] is False and kwargs["timeout"] == (10, 30)
        if url.endswith(module.STATUS):
            assert method == "POST" and kwargs["json"] == {"channel_id": "thread1", "question_message_id": "question1"}
            message = self.status
        else:
            assert method == "GET"
            message = [copy.deepcopy(self.question if kwargs["params"]["message_id"] == "question1" else self.reply)]
            # An earlier bot row is intentionally wrong: never select first bot.
            message.insert(0, {"name": "oldbot", "is_bot_message": 1, "text": "<p>Old</p>"})
        response = Response(url, message)
        self.response_hook(response, len(self.calls))
        self.responses.append(response)
        return response

    def snapshot(self):
        value = copy.deepcopy(self.runtime)
        self.snapshot_hook(value, len(self.snapshots) + 1)
        raw = canonical(value)
        self.snapshots.append(raw)
        return raw

    def observe(self, **kwargs):
        request = module.ObservationRequest("q1", COMMIT, self.dataset, self.rubric,
            artifact(self.path, "sent.json", self.sent), self.manifest, self.bridge, self.site)
        self.last_request = request
        return module.observe(request, transport=self, runtime_snapshot=self.snapshot, utcnow=lambda: NOW, **kwargs)


def test_exact_existing_reply_revision_and_long_generation_are_observed_without_send(tmp_path, capsys):
    harness = Harness(tmp_path)
    result = harness.observe()
    assert result["job_id"] == harness.job and result["reply_message_id"] == harness.reply_id
    assert result["reply_text_sha256"] == sha(ANSWER.encode())
    assert result["reply_text_utf8_bytes"] == len(ANSWER.encode())
    assert result["requests"] == 5 and len(harness.snapshots) == 2
    assert result["bridge_runtime_execution_proven"] is False and result["remote_persistence_verified"] is False
    assert all(response.closed for response in harness.responses)
    assert QUESTION not in json.dumps(result) and ANSWER not in json.dumps(result)
    assert QUESTION not in repr(harness.last_request)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("change", ["job", "reply", "owner", "thread", "question", "float_bot", "status", "stale_reply", "stale_question"])
def test_wrong_or_stale_actual_evidence_is_refused(tmp_path, change):
    harness = Harness(tmp_path)
    if change == "job": harness.status["job_id"] = "0" * 36
    elif change == "reply": harness.reply["name"] = "oldbot2"
    elif change == "owner": harness.question["owner"] = "student-2@example.invalid"
    elif change == "thread": harness.reply["channel_id"] = "thread2"
    elif change == "question": harness.question["text"] += "changed"
    elif change == "float_bot": harness.reply["is_bot_message"] = 1.0
    elif change == "status": harness.status["status"] = "answered"
    elif change == "stale_reply": harness.reply["creation"] = harness.reply["modified"] = "2026-10-13T12:00:00Z"
    else: harness.question["creation"] = "2026-10-13T12:00:00Z"
    with pytest.raises(EvidenceRefused): harness.observe()


@pytest.mark.parametrize("change", ["commit", "manifest", "id", "image", "started", "label", "stale", "future", "bridge"])
def test_runtime_identity_and_freshness_boundaries(tmp_path, change):
    harness = Harness(tmp_path)
    def mutate(value, number):
        if change == "commit": value["commit"] = "b" * 40
        elif change == "manifest": value["release_manifest_sha256"] = "b" * 64
        elif change == "id" and number == 2: value["containers"]["api"]["id"] = "a" * 64
        elif change == "image": value["containers"]["api"]["image"] = "sha256:" + "a" * 64
        elif change == "started": value["containers"]["dispatcher"]["started_at"] = "2026-10-14T11:30:00Z"
        elif change == "label": value["containers"]["api"]["labels"]["com.docker.compose.project"] = "raven-isolated"
        elif change == "stale": value["observed_at"] = "2026-10-14T11:54:59Z"
        elif change == "future": value["observed_at"] = "2026-10-14T12:00:01Z"
        elif change == "bridge": value["bridge"]["source_tree_sha256"] = "b" * 64
    harness.snapshot_hook = mutate
    with pytest.raises(EvidenceRefused): harness.observe()


@pytest.mark.parametrize("change", ["redirect", "remote", "duplicate", "changed", "huge", "exception"])
def test_http_refuses_redirect_duplicate_race_and_bodies(tmp_path, change):
    harness = Harness(tmp_path)
    def mutate(response, number):
        if change == "redirect": response.status_code = 302
        elif change == "remote": response.url = "https://university.invalid/api"
        elif change == "huge": response.raw = b"x" * (module.MAX_BYTES + 1)
        elif change == "exception": response.raw = canonical({"message": [], "exception": "PRIVATE-SECRET"})
        elif change == "duplicate" and number == 1:
            value = json.loads(response.raw); value["message"].append(value["message"][-1]); response.raw = canonical(value)
        elif change == "changed" and number == 5:
            value = json.loads(response.raw); value["message"][-1]["modified"] = "2026-10-14T11:00:01Z"; response.raw = canonical(value)
    harness.response_hook = mutate
    with pytest.raises(EvidenceRefused) as caught: harness.observe()
    assert "PRIVATE-SECRET" not in str(caught.value)
    assert all(response.closed for response in harness.responses)


def test_transport_exception_is_not_attached_or_printed(tmp_path, capsys):
    harness = Harness(tmp_path)
    def fail(*args, **kwargs): raise RuntimeError("PRIVATE-TRANSPORT")
    harness.request = fail
    with pytest.raises(EvidenceRefused) as caught: harness.observe()
    assert caught.value.__context__ is None and "PRIVATE" not in str(caught.value)
    assert capsys.readouterr() == ("", "")


def test_observer_deadline_is_checked_without_polling(tmp_path):
    harness = Harness(tmp_path)
    times = iter((0, 181))
    with pytest.raises(EvidenceRefused, match="observer_deadline"):
        harness.observe(monotonic=lambda: next(times))
    assert not harness.calls


@pytest.mark.parametrize("raw,expected", [("<p>A&amp;B</p>", "A&B"), ("<p>&lt;x&gt;</p>", "<x>"),
    ("<p>A<br/>B<br />C<br>D</p>", "A\nB\nC\nD"), ("<p>A\r\nB</p>", "A\r\nB")])
def test_decoder_matches_bridge_contract(raw, expected):
    assert module.canonical_reply(raw) == expected


@pytest.mark.parametrize("raw", ["raw", "<p><b>x</b></p>", "<p>A<BR>B</p>", "<p><x></p>"])
def test_decoder_does_not_expand_supported_shapes(raw):
    with pytest.raises(EvidenceRefused): module.canonical_reply(raw)


def test_invalid_utf8_is_not_silently_normalized():
    with pytest.raises(EvidenceRefused): module.text_summary("\ud800")


def test_site_timezone_only_applies_to_naive_frappe_message_dates(tmp_path):
    harness = Harness(tmp_path)
    harness.question.update(creation="2026-10-14 14:00:00", modified="2026-10-14 14:00:00")
    harness.reply.update(creation="2026-10-14 14:59:00", modified="2026-10-14 14:59:00")
    assert harness.observe()["job_status"] == "delivered"
    assert module.frappe_moment("2026-10-14T14:00:00+03:00", "Africa/Cairo").hour == 11
    harness.status["updated_at"] = "2026-10-14 11:59:01"
    with pytest.raises(EvidenceRefused, match="time_invalid"): harness.observe()


def test_explicit_utc_site_proof_accepts_naive_messages_without_host_fallback(tmp_path):
    harness = Harness(tmp_path)
    site = json.loads(harness.site.path.read_bytes())
    site["site_timezone"] = "UTC"
    harness.site = artifact(tmp_path, "site-metadata.json", site)
    harness.sent.update(site_timezone="UTC", site_metadata_sha256=harness.site.sha256)
    harness.question.update(creation="2026-10-14 11:00:00", modified="2026-10-14 11:00:00")
    harness.reply.update(creation="2026-10-14 11:59:00", modified="2026-10-14 11:59:00")
    result = harness.observe()
    assert result["site_timezone"] == "UTC" and result["job_status"] == "delivered"
    assert result["reply_text_sha256"] == sha(ANSWER.encode())


@pytest.mark.parametrize("value,zone", [("2026-11-01 01:30:00", "America/New_York"),
    ("2026-03-08 02:30:00", "America/New_York"), ("2026-10-14 14:00:00", "Africa/Unknown"),
    ("2026-10-14 14:00:00", "EET"), ("2026-10-14 14:00:00", "CST"),
    ("2026-10-14 14:00:00", "EST"), ("2026-10-14 14:00:00", "utc"), ("2026-10-14 14:00:00", "UTC ")])
def test_timezone_ambiguity_nonexistence_and_abbreviations_refused(value, zone):
    with pytest.raises(EvidenceRefused): module.frappe_moment(value, zone)


@pytest.mark.parametrize("change", ["missing", "version", "zone", "binding", "epoch"])
def test_site_metadata_proof_is_required(tmp_path, change):
    harness = Harness(tmp_path)
    if change == "missing": harness.site.path.unlink()
    elif change == "binding": harness.sent["site_metadata_sha256"] = "a" * 64
    else:
        data = json.loads(harness.site.path.read_bytes())
        if change == "version": data["frappe_version"] = "16.35.0"
        elif change == "zone": data["site_timezone"] = "Africa/Khartoum"
        else: data["observed_at"] = "2026-10-14T09:00:00Z"
        harness.site = artifact(tmp_path, "site-metadata.json", data)
        harness.sent["site_metadata_sha256"] = harness.site.sha256
    with pytest.raises(EvidenceRefused): harness.observe()


def test_separately_approved_evaluation_must_bind_exact_case_reply_commit(tmp_path):
    observed = Harness(tmp_path).observe()
    grade = {key: observed[key] for key in ("case_id", "dataset_sha256", "job_id", "reply_message_id", "reply_text_sha256", "commit", "rubric_sha256")}
    grade.update(schema="raven-answer-case-evaluation/1", rubric_id="rubric-1", score=1, verdict="pass")
    result = module.bind_evaluation(observed, artifact(tmp_path, "grade.json", grade))
    assert result["graded_here"] is False
    for key, wrong in (("job_id", "x"), ("reply_message_id", "x"), ("commit", "b" * 40), ("rubric_sha256", "b" * 64), ("dataset_sha256", "b" * 64)):
        altered = {**grade, key: wrong}
        with pytest.raises(EvidenceRefused): module.bind_evaluation(observed, artifact(tmp_path, "wrong-grade.json", altered))
