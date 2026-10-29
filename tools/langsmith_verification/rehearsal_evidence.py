"""Observe an already-sent synthetic question in the local nopatch rehearsal.

There is no login, sender, Docker adapter or default network transport. An
authorized executor supplies an authenticated fixture-session transport and
fresh operator-attested runtime metadata. This cannot target a university.
Only hashes/IDs/metadata leave the observer; evaluation is separately approved.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
import re
import time
from typing import Callable, Protocol
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from scr.integrations.raven_job_contract import deterministic_job_id, deterministic_reply_id
from tools.student_simulation.questions import load_question_file
from .receipt_collection import (Artifact, CONTRACT, EvidenceRefused, MAX_BYTES, MAX_TOTAL_BYTES,
                                 digest, keys, moment, parse_json, read_artifact,
                                 require, sha, uint, guarded_call)

ORIGIN = "http://127.0.0.1:28080"
SITE = "raven.localhost"
STATUS = "/api/method/raven_chat_bridge.events.handoff_status"
BATCH = "/api/method/raven.api.raven_message.get_message_batch"
WALL_SECONDS = 180
MAX_PAGES = 16


class Transport(Protocol):
    """The executor supplies its existing fixture session; never credentials here."""
    def request(self, method: str, url: str, **kwargs): ...


@dataclass(frozen=True, repr=False)
class ObservationRequest:
    case_id: str
    commit: str
    dataset: Artifact = field(repr=False)
    rubric: Artifact = field(repr=False)
    sent: Artifact = field(repr=False)
    release_manifest: Artifact = field(repr=False)
    bridge_installation: Artifact = field(repr=False)
    site_metadata: Artifact = field(repr=False)


def _identifier(value):
    require(type(value) is str and re.fullmatch(r"[A-Za-z0-9._@:-]{1,140}", value) is not None, "identifier_invalid")
    return value


def _commit(value):
    require(type(value) is str and re.fullmatch(r"[0-9a-f]{40}", value) is not None, "commit_invalid")
    return value


def _image(value):
    require(type(value) is str and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None, "image_invalid")
    return value


def canonical_reply(raw):
    """Exact events._canonical_bridge_reply_text contract, without Frappe import."""
    require(type(raw) is str and raw.startswith("<p>") and raw.endswith("</p>"), "reply_shape_unsupported")
    body = re.sub(r"<br\s*/?>", "\n", raw[3:-4])
    require("<" not in body and ">" not in body, "reply_shape_unsupported")
    return unescape(body)


def text_summary(text):
    require(type(text) is str and len(text) <= 32768, "text_bound")
    raw = None
    try:
        raw = text.encode("utf-8")
    except UnicodeError:
        pass
    require(raw is not None and len(raw) <= 65535, "text_encoding_or_bound")
    return {"sha256": sha(raw), "utf8_bytes": len(raw)}


def _zone(name):
    require(type(name) is str and (name == "UTC" or re.fullmatch(r"[A-Za-z_]+(?:/[A-Za-z0-9_+.-]+){1,3}", name)),
            "site_timezone_invalid")
    result = None
    try:
        result = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        pass
    require(result is not None, "site_timezone_invalid")
    return result


def frappe_moment(value, site_timezone):
    """Only Raven Message creation/modified use this conversion. Frappe
    v16.34.0 now_datetime removes tzinfo after converting to the site zone;
    response.json_handler preserves that local wall time. No host fallback.
    Ambiguous/nonexistent DST wall times are evidence gaps, never guessed.
    """
    require(type(value) is str and len(value) <= 40, "time_invalid")
    parsed = None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    require(parsed is not None, "time_invalid")
    if parsed.tzinfo is not None:
        return moment(value)
    zone = _zone(site_timezone)
    candidates = set()
    for fold in (0, 1):
        candidate = parsed.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if candidate.astimezone(zone).replace(tzinfo=None) == parsed:
            candidates.add(candidate)
    require(len(candidates) == 1, "site_time_ambiguous_or_nonexistent")
    return candidates.pop()


class _Reader:
    def __init__(self, transport, monotonic):
        self.transport = transport
        self.monotonic = monotonic
        self.deadline = monotonic() + WALL_SECONDS
        self.total = self.pages = 0

    def budget(self):
        require(self.monotonic() < self.deadline, "observer_deadline")

    def read(self, path, payload):
        return guarded_call(self._read, path, payload)

    def _read(self, path, payload):
        self.budget()
        require(path in (BATCH, STATUS), "endpoint_refused")
        method = "GET" if path == BATCH else "POST"
        expected = {"message_id"} if path == BATCH else {"channel_id", "question_message_id"}
        keys(payload, expected)
        for value in payload.values():
            _identifier(value)
        self.pages += 1
        require(self.pages <= MAX_PAGES, "request_bound")
        response = None
        transport_failed = False
        try:
            response = self.transport.request(method, ORIGIN + path, headers={"Host": SITE},
                params=payload if method == "GET" else None,
                json=payload if method == "POST" else None,
                timeout=(10, 30), allow_redirects=False, stream=True)
        except Exception:
            transport_failed = True
        require(not transport_failed and response is not None, "transport_failed")
        try:
            require(response.status_code == 200 and not response.history, "http_status_or_redirect")
            parsed = urlsplit(response.url)
            require(parsed.scheme + "://" + parsed.netloc == ORIGIN and parsed.path == path
                    and not parsed.fragment and parsed.query in ("", urlencode(payload) if method == "GET" else ""),
                    "response_origin")
            parts, count = [], 0
            failed = False
            try:
                for chunk in response.iter_content(chunk_size=65536):
                    self.budget()
                    require(type(chunk) is bytes, "response_type")
                    count += len(chunk)
                    self.total += len(chunk)
                    require(count <= MAX_BYTES and self.total <= MAX_TOTAL_BYTES, "response_bound")
                    parts.append(chunk)
            except EvidenceRefused:
                raise
            except Exception:
                failed = True
            require(not failed, "transport_failed")
            self.budget()
            result = parse_json(b"".join(parts))
            require("message" in result and not any(k in result for k in ("exception", "exc", "exc_type")), "response_shape")
            return result["message"]
        finally:
            guarded_call(response.close)


def _inputs(request):
    _commit(request.commit)
    require(type(request.case_id) is str and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", request.case_id) is not None, "case_invalid")
    read_artifact(request.dataset)
    loaded = guarded_call(load_question_file, request.dataset.path)
    require(loaded.sha256 == request.dataset.sha256 and loaded.file.site == SITE, "dataset_binding")
    cases = [row for row in loaded.file.questions if row.id == request.case_id]
    require(len(cases) == 1, "case_missing_or_ambiguous")
    question = cases[0].text
    require(question == question.strip() and not any(c in question for c in ("\r", "\u00a0", "<", ">")), "question_shape_unsupported")
    text_summary(question)
    read_artifact(request.rubric)
    sent = keys(parse_json(read_artifact(request.sent)), {"schema", "case_id", "dataset_sha256", "owner_user_id",
        "site", "parent_channel_id", "channel_id", "question_message_id", "source_revision", "sent_at", "window_start",
        "site_timezone", "site_metadata_sha256"})
    require(sent["schema"] == "raven-rehearsal-sent/1" and sent["case_id"] == request.case_id
            and sent["dataset_sha256"] == request.dataset.sha256 and sent["site"] == SITE
            and sent["owner_user_id"] == loaded.file.student.owner_user_id
            and sent["parent_channel_id"] == loaded.file.student.parent_channel_id, "sent_binding")
    for key in ("channel_id", "question_message_id", "parent_channel_id"):
        _identifier(sent[key])
    uint(sent["source_revision"])
    require(moment(sent["window_start"]) <= moment(sent["sent_at"]), "sent_window")
    manifest = parse_json(read_artifact(request.release_manifest))
    require(manifest.get("schema") == "rag-assistant-release/1" and manifest.get("commit") == request.commit,
            "release_commit_binding")
    images = manifest.get("images")
    require(type(images) is list and len(images) <= 20 and all(type(item) is dict for item in images), "release_images")
    apps = [item for item in images if item.get("role") == "app"]
    require(len(apps) == 1, "release_app_ambiguous")
    app = apps[0]
    _image(app.get("config_digest"))
    require(type(app.get("ref")) is str and re.fullmatch(r"rag-assistant-app:[A-Za-z0-9._-]{1,128}", app["ref"]) is not None,
            "release_app_ref")
    bridge = keys(parse_json(read_artifact(request.bridge_installation)), {"schema", "commit", "container_id",
        "source_tree_sha256", "archive_tree_sha256", "installed_at", "restarted_at", "installed", "restarted"})
    require(bridge["schema"] == "raven-rehearsal-bridge-install/1" and bridge["commit"] == request.commit
            and bridge["installed"] is True and bridge["restarted"] is True, "bridge_install_binding")
    digest(bridge["container_id"])
    require(digest(bridge["source_tree_sha256"]) == digest(bridge["archive_tree_sha256"]), "bridge_source_binding")
    require(moment(bridge["installed_at"]) <= moment(bridge["restarted_at"]) <= moment(sent["sent_at"]), "bridge_epoch")
    site = keys(parse_json(read_artifact(request.site_metadata)), {"schema", "site", "container_id", "frappe_version",
        "site_timezone", "observed_at", "timezone_source", "version_source"})
    require(site["schema"] == "raven-rehearsal-site-metadata/1" and site["site"] == SITE
            and site["container_id"] == bridge["container_id"] and site["frappe_version"] == "16.34.0"
            and site["timezone_source"] == "frappe.client.get_single_value:System Settings.time_zone"
            and site["version_source"] == "importlib.metadata.version:frappe"
            and site["site_timezone"] == sent["site_timezone"]
            and sent["site_metadata_sha256"] == request.site_metadata.sha256, "site_metadata_binding")
    _zone(site["site_timezone"])
    require(moment(bridge["restarted_at"]) <= moment(site["observed_at"]) <= moment(sent["sent_at"]), "site_metadata_epoch")
    return question, sent, app, bridge


def _runtime(raw, request, sent, app, bridge, now):
    snapshot = keys(parse_json(raw), {"schema", "observed_at", "commit", "release_manifest_sha256", "containers", "bridge"})
    require(snapshot["schema"] == "raven-rehearsal-runtime/1" and snapshot["commit"] == request.commit
            and snapshot["release_manifest_sha256"] == request.release_manifest.sha256, "runtime_release_binding")
    require(0 <= (now - moment(snapshot["observed_at"])).total_seconds() <= 300, "runtime_stale")
    containers = keys(snapshot["containers"], {"api", "dispatcher"})
    for service, container in containers.items():
        keys(container, {"id", "image", "image_ref", "started_at", "running", "labels"})
        digest(container["id"])
        require(container["image"] == app["config_digest"] and container["image_ref"] == app["ref"]
                and container["running"] is True
                and container["labels"] == {"com.docker.compose.project": "rag-assistant", "com.docker.compose.service": service},
                "runtime_container_binding")
        require(moment(container["started_at"]) <= moment(sent["sent_at"]), "runtime_epoch_after_question")
    require(containers["api"]["id"] != containers["dispatcher"]["id"], "runtime_container_ambiguous")
    require(snapshot["bridge"] == {"container_id": bridge["container_id"], "source_tree_sha256": bridge["source_tree_sha256"]},
            "runtime_bridge_binding")
    return snapshot


def _message(reader, identity):
    rows = reader.read(BATCH, {"message_id": identity})
    require(type(rows) is list and 1 <= len(rows) <= 1024 and all(type(row) is dict for row in rows), "message_batch_bound")
    names = [row.get("name") for row in rows]
    require(all(type(name) is str for name in names) and len(set(names)) == len(names), "message_batch_ambiguous")
    selected = [row for row in rows if row.get("name") == identity]
    require(len(selected) == 1, "message_missing_or_ambiguous")
    return selected[0]


def _bot_flag(value, expected):
    return type(value) in (bool, int) and value == expected


def _question(row, question, sent, now):
    require(row.get("owner") == sent["owner_user_id"] and row.get("channel_id") in
            {sent["channel_id"], sent["parent_channel_id"]} and _bot_flag(row.get("is_bot_message"), False), "question_owner_or_thread")
    raw = row.get("text")
    # Plain text and the bridge's one-paragraph representation are the only
    # supported fixture shapes. No generic HTML stripping or normalization.
    text = canonical_reply(raw) if type(raw) is str and raw.startswith("<p>") else raw
    require(text == question, "question_text_mismatch")
    require(moment(sent["window_start"]) <= frappe_moment(row.get("creation"), sent["site_timezone"])
            <= frappe_moment(row.get("modified"), sent["site_timezone"]) <= now, "question_stale")
    return {key: row.get(key) for key in ("name", "owner", "channel_id", "text", "creation", "modified", "is_bot_message")}


def _status(reader, sent, job_id, now):
    status = reader.read(STATUS, {"channel_id": sent["channel_id"], "question_message_id": sent["question_message_id"]})
    require(type(status) is dict and status.get("job_id") == job_id and status.get("status") == "delivered", "handoff_not_delivered")
    require(moment(sent["sent_at"]) <= moment(status.get("updated_at")) <= now, "handoff_stale")
    return {key: status[key] for key in ("job_id", "status", "updated_at")}


def observe(request: ObservationRequest, *, transport: Transport, runtime_snapshot: Callable[[], bytes],
            utcnow=lambda: datetime.now(timezone.utc), monotonic=time.monotonic) -> dict:
    """One bounded observation, no polling/retry or grading. Adapter calls must
    honor their timeouts; an executor must impose the separate hard 180s wall
    deadline. Between-call checks alone do not cancel a blocking injected call.
    """
    reader = _Reader(transport, monotonic)
    question, sent, app, bridge = _inputs(request)
    now = utcnow()
    require(moment(sent["sent_at"]) <= now, "sent_in_future")
    before_raw = guarded_call(runtime_snapshot)
    before = _runtime(before_raw, request, sent, app, bridge, now)
    job_id = str(deterministic_job_id(SITE, sent["channel_id"], sent["question_message_id"], sent["source_revision"]))
    reply_id = str(deterministic_reply_id(SITE, sent["channel_id"], sent["question_message_id"], sent["source_revision"]))
    source_before = _question(_message(reader, sent["question_message_id"]), question, sent, utcnow())
    first_status = _status(reader, sent, job_id, utcnow())
    reply = _message(reader, reply_id)
    require(reply.get("channel_id") == sent["channel_id"] and _bot_flag(reply.get("is_bot_message"), True), "reply_binding")
    require(moment(sent["sent_at"]) <= frappe_moment(reply.get("creation"), sent["site_timezone"])
            <= frappe_moment(reply.get("modified"), sent["site_timezone"]) <= utcnow(), "reply_stale")
    summary = text_summary(canonical_reply(reply.get("text")))
    second_status = _status(reader, sent, job_id, utcnow())
    source_after = _question(_message(reader, sent["question_message_id"]), question, sent, utcnow())
    require(first_status == second_status and source_before == source_after, "source_or_status_changed")
    after_raw = guarded_call(runtime_snapshot)
    after = _runtime(after_raw, request, sent, app, bridge, utcnow())
    require(before["containers"] == after["containers"] and before["bridge"] == after["bridge"]
            and moment(after["observed_at"]) >= moment(before["observed_at"]), "runtime_changed")
    reader.budget()
    # Recheck trusted artifacts after the reads; output contains no question,
    # response body, access cookie, auth header, token, or exception message.
    for artifact in (request.dataset, request.rubric, request.sent, request.release_manifest, request.bridge_installation, request.site_metadata):
        read_artifact(artifact)
    return {"schema": "raven-rehearsal-observation/1", "evidence_scope": "local-fixture-operator-attested",
        "case_id": request.case_id, "question_id": request.case_id, "dataset_sha256": request.dataset.sha256,
        "rubric_sha256": request.rubric.sha256, "commit": request.commit, "site": SITE,
        "owner_user_id": sent["owner_user_id"], "parent_channel_id": sent["parent_channel_id"],
        "channel_id": sent["channel_id"], "question_message_id": sent["question_message_id"],
        "source_revision": sent["source_revision"], "job_id": job_id, "job_status": "delivered",
        "reply_message_id": reply_id, "reply_text_contract": CONTRACT, "reply_text_complete": True,
        "reply_text_sha256": summary["sha256"], "reply_text_utf8_bytes": summary["utf8_bytes"],
        "question_sha256": text_summary(question)["sha256"], "observed_at": utcnow().isoformat(),
        "sent_receipt_sha256": request.sent.sha256, "release_manifest_sha256": request.release_manifest.sha256,
        "bridge_installation_sha256": request.bridge_installation.sha256,
        "site_metadata_sha256": request.site_metadata.sha256, "site_timezone": sent["site_timezone"], "frappe_version": "16.34.0",
        "runtime_before_sha256": sha(before_raw), "runtime_after_sha256": sha(after_raw),
        "containers": after["containers"], "bridge_source_sha256": bridge["source_tree_sha256"],
        "bridge_runtime_execution_proven": False, "remote_persistence_verified": False,
        "requests": reader.pages, "response_bytes": reader.total}


def bind_evaluation(observation, evaluation: Artifact):
    """Bind a separately approved grade; this function performs no grading."""
    grade = keys(parse_json(read_artifact(evaluation)), {"schema", "case_id", "dataset_sha256", "job_id", "reply_message_id",
        "reply_text_sha256", "commit", "rubric_id", "rubric_sha256", "score", "verdict"})
    require(observation.get("schema") == "raven-rehearsal-observation/1"
            and grade["schema"] == "raven-answer-case-evaluation/1", "evaluation_contract")
    for key in ("case_id", "dataset_sha256", "job_id", "reply_message_id", "reply_text_sha256", "commit", "rubric_sha256"):
        require(grade[key] == observation[key], "evaluation_binding")
    require(type(grade["score"]) in (int, float) and 0 <= grade["score"] <= 1
            and grade["verdict"] in {"pass", "fail"}
            and type(grade["rubric_id"]) is str and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", grade["rubric_id"]), "evaluation_invalid")
    return {"evaluation_sha256": evaluation.sha256, "rubric_id": grade["rubric_id"],
            "score": grade["score"], "verdict": grade["verdict"], "graded_here": False}
