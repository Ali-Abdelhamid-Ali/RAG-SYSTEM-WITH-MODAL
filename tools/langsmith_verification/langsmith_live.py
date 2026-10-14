"""Explicit, bounded LangSmith verification; never generates an answer.

The CLI defaults to offline input validation. --execute reads only the explicit
private API-key file and runs the installed SDK in a fresh, sanitized process.
The request manifest and every referenced artifact require independent SHA256s.
No root is inferred from a job, and ambiguous feedback is never retried.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4
import warnings

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# -I script execution deliberately ignores cwd/PYTHONPATH and user site packages.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.langsmith_verification import langsmith_linkage as linkage
from tools.langsmith_verification import receipt_collection as collection
from tools.langsmith_verification import rehearsal_evidence as rehearsal
from tools.student_simulation.guard import tool_sources_sha256

RESPONSE_BYTES = 4 * 1024 * 1024
CASE_BYTES = 32 * 1024 * 1024
MAX_PAGES = 16
MAX_RUNS = 1024
TIMEOUT = (10, 30)
WALL_SECONDS = 180
SDK_VERSION = "0.14.4"
_SELECT = frozenset("app_path completion_cost completion_tokens dotted_order end_time error events extra "
    "feedback_stats first_token_time id inputs name outputs parent_run_id parent_run_ids prompt_cost "
    "prompt_tokens reference_example_id run_type s3_urls session_id start_time status tags total_cost "
    "total_tokens trace_id".split())


class LiveRefused(ValueError):
    """Only fixed codes are raised; SDK messages and bodies are never retained."""


def require(condition, code):
    if not condition:
        raise LiveRefused(code)


def json_object(data):
    try:
        value = json.loads(data, object_pairs_hook=linkage._unique_pairs,
                           parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))
        require(type(value) is dict, "json_shape")
        return value
    except Exception:
        raise LiveRefused("json_shape") from None


def origin(value):
    parsed = urlsplit(value)
    require(parsed.scheme == "https" and bool(parsed.hostname) and parsed.netloc == parsed.hostname
            and parsed.path in ("", "/") and not parsed.query and not parsed.fragment, "origin_refused")
    return "https://" + parsed.hostname


def uuid_text(value):
    try:
        result = str(UUID(value))
        require(type(value) is str and value == result, "uuid_refused")
        return result
    except Exception:
        raise LiveRefused("uuid_refused") from None


def private_directory(path):
    linkage._no_symlink_path(path)
    info = path.stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not stat.S_IMODE(info.st_mode) & 0o077, "private_directory_refused")


def read_json_artifact(path, digest):
    return json_object(linkage._read_artifact(path, digest))


def artifact(spec):
    linkage._keys(spec, {"path", "sha256"})
    require(type(spec["path"]) is str, "artifact_path")
    return Path(spec["path"]), linkage._digest(spec["sha256"])


@dataclass(frozen=True, repr=False)
class Inputs:
    request: linkage.VerificationRequest = field(repr=False)
    receipt: dict = field(repr=False)
    manifest_sha256: str


def load_inputs(path, digest, commit):
    """Pin either fixture evidence contract before any network; never a university.

    Rehearsal source hashes are operator-pinned Git blobs from the same trusted
    commit. Comparing installed bytes proves snapshot compatibility only, not
    execution of the observer/collector or remote persistence.
    """
    manifest = read_json_artifact(path, digest)
    if manifest.get("schema") == "raven-langsmith-rehearsal-inputs/1":
        return _load_rehearsal_inputs(manifest, digest, commit)
    linkage._keys(manifest, {"schema", "commit", "case_id", "dataset", "rubric", "driver_manifest",
                             "quality_report", "evaluation", "export_receipt"})
    require(manifest["schema"] == "raven-langsmith-live-inputs/1"
            and re.fullmatch(r"[0-9a-f]{40}", commit or "") is not None
            and manifest["commit"] == commit, "candidate_binding")
    dataset, dataset_sha = artifact(manifest["dataset"])
    rubric, rubric_sha = artifact(manifest["rubric"])
    receipt_path, receipt_sha = artifact(manifest["export_receipt"])
    driver = read_json_artifact(*artifact(manifest["driver_manifest"]))
    quality = read_json_artifact(*artifact(manifest["quality_report"]))
    grade = read_json_artifact(*artifact(manifest["evaluation"]))
    require(driver.get("schema") == "student-simulation-run/1" and driver.get("git_head") == commit
            and driver.get("git_dirty") is False and driver.get("exit_code") == 0
            and type(driver.get("questions_file")) is dict
            and driver["questions_file"].get("sha256") == dataset_sha, "driver_binding")
    # A receipt cannot borrow another copy of the simulator silently.
    require(driver.get("tool_sources_sha256") == tool_sources_sha256(), "driver_source_binding")
    require(quality.get("schema") == "student-simulation-quality/1"
            and type(quality.get("questions")) is list and 1 <= len(quality["questions"]) <= 20, "quality_shape")
    rows = quality["questions"]
    require(all(type(row) is dict for row in rows), "quality_shape")
    matches = [row for row in rows if row.get("question_id") == manifest["case_id"]]
    require(len(matches) == 1, "case_ambiguous")
    observation = matches[0]
    job_id = uuid_text(observation.get("job_id"))
    require(sum(row.get("job_id") == job_id for row in rows) == 1, "job_ambiguous")
    linkage._keys(grade, {"schema", "case_id", "dataset_sha256", "job_id", "reply_message_id",
                          "reply_text_sha256", "commit", "rubric_id", "rubric_sha256", "score", "verdict"})
    require(grade["schema"] == "raven-answer-case-evaluation/1"
            and grade["case_id"] == manifest["case_id"] and grade["dataset_sha256"] == dataset_sha
            and grade["job_id"] == job_id and grade["reply_message_id"] == observation.get("reply_message_id")
            and grade["reply_text_sha256"] == observation.get("reply_text_sha256")
            and grade["commit"] == commit and grade["rubric_sha256"] == rubric_sha, "grade_binding")
    request = linkage.VerificationRequest(dataset_path=dataset, dataset_sha256=dataset_sha,
        case_id=manifest["case_id"], commit=commit, rubric_path=rubric, rubric_id=grade["rubric_id"],
        rubric_sha256=rubric_sha, score=grade["score"], verdict=grade["verdict"], observation=observation,
        export_receipt_path=receipt_path, export_receipt_sha256=receipt_sha)
    linkage._dataset_question(request, None)
    linkage._read_artifact(rubric, rubric_sha)
    receipt = linkage._receipt(request)
    require(receipt["job_id"] == job_id and observation.get("job_status") == "delivered"
            and observation.get("reply_text_complete") is True
            and observation.get("reply_text_contract") == linkage.CONTRACT, "delivery_binding")
    linkage._digest(observation.get("reply_text_sha256"))
    linkage._uint(observation.get("reply_text_utf8_bytes"))
    require(type(grade["score"]) in (int, float) and 0 <= grade["score"] <= 1
            and grade["verdict"] in {"pass", "fail"}
            and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", grade["rubric_id"] or "") is not None, "grade_invalid")
    return Inputs(request, receipt, digest)


_REHEARSAL_SOURCES = ("tools/langsmith_verification/rehearsal_evidence.py",
                      "tools/langsmith_verification/receipt_collection.py")
_OBSERVATION_KEYS = frozenset("schema evidence_scope case_id question_id dataset_sha256 rubric_sha256 commit site "
    "owner_user_id parent_channel_id channel_id question_message_id source_revision job_id job_status reply_message_id "
    "reply_text_contract reply_text_complete reply_text_sha256 reply_text_utf8_bytes question_sha256 observed_at "
    "sent_receipt_sha256 release_manifest_sha256 bridge_installation_sha256 site_metadata_sha256 site_timezone "
    "frappe_version runtime_before_sha256 runtime_after_sha256 containers bridge_source_sha256 "
    "bridge_runtime_execution_proven remote_persistence_verified requests response_bytes".split())


def _rehearsal_runtime(observation):
    containers = linkage._keys(observation["containers"], {"api", "dispatcher"})
    observed = collection.moment(observation["observed_at"])
    for service, container in containers.items():
        linkage._keys(container, {"id", "image", "image_ref", "started_at", "running", "labels"})
        linkage._digest(container["id"])
        require(type(container["image"]) is str and re.fullmatch(r"sha256:[0-9a-f]{64}", container["image"])
                and type(container["image_ref"]) is str
                and re.fullmatch(r"rag-assistant-app:[A-Za-z0-9._-]{1,128}", container["image_ref"])
                and container["running"] is True and container["labels"] == {
                    "com.docker.compose.project": "rag-assistant", "com.docker.compose.service": service}
                and collection.moment(container["started_at"]) <= observed, "rehearsal_runtime_binding")
    require(containers["api"]["id"] != containers["dispatcher"]["id"]
            and containers["api"]["image"] == containers["dispatcher"]["image"]
            and containers["api"]["image_ref"] == containers["dispatcher"]["image_ref"], "rehearsal_runtime_binding")
    return containers["dispatcher"]


def _load_rehearsal_inputs(manifest, digest, commit):
    linkage._keys(manifest, {"schema", "commit", "case_id", "dataset", "rubric", "observation", "collection",
                             "evaluation", "export_receipt", "evidence_sources"})
    require(type(commit) is str and re.fullmatch(r"[0-9a-f]{40}", commit) is not None
            and manifest["commit"] == commit, "candidate_binding")
    sources = linkage._keys(manifest["evidence_sources"], set(_REHEARSAL_SOURCES))
    root = Path(__file__).resolve().parents[2]
    for name in _REHEARSAL_SOURCES:
        linkage._read_artifact(root / name, linkage._digest(sources[name]))
    dataset, dataset_sha = artifact(manifest["dataset"])
    rubric, rubric_sha = artifact(manifest["rubric"])
    receipt_path, receipt_sha = artifact(manifest["export_receipt"])
    observation_path, observation_sha = artifact(manifest["observation"])
    observation = linkage._keys(read_json_artifact(observation_path, observation_sha), _OBSERVATION_KEYS)
    require(observation["schema"] == "raven-rehearsal-observation/1"
            and observation["evidence_scope"] == "local-fixture-operator-attested"
            and observation["case_id"] == observation["question_id"] == manifest["case_id"]
            and observation["commit"] == commit and observation["dataset_sha256"] == dataset_sha
            and observation["rubric_sha256"] == rubric_sha and observation["site"] == rehearsal.SITE
            and observation["frappe_version"] == "16.34.0"
            and observation["bridge_runtime_execution_proven"] is False
            and observation["remote_persistence_verified"] is False, "rehearsal_observation_binding")
    for key in _OBSERVATION_KEYS:
        if key.endswith("_sha256"):
            linkage._digest(observation[key])
    for key in ("owner_user_id", "parent_channel_id", "channel_id", "question_message_id", "reply_message_id"):
        require(type(observation[key]) is str
                and re.fullmatch(r"[A-Za-z0-9._@:-]{1,140}", observation[key]), "rehearsal_identity")
    revision = collection.uint(observation["source_revision"])
    require(0 < collection.uint(observation["requests"], MAX_PAGES)
            and collection.uint(observation["response_bytes"], CASE_BYTES) > 0, "rehearsal_observation_bound")
    require(type(observation["site_timezone"]) is str and (observation["site_timezone"] == "UTC"
            or re.fullmatch(r"[A-Za-z_]+(?:/[A-Za-z0-9_+.-]+){1,3}", observation["site_timezone"])), "rehearsal_timezone")
    job_id = uuid_text(observation["job_id"])
    identity = (rehearsal.SITE, observation["channel_id"], observation["question_message_id"], revision)
    require(job_id == str(rehearsal.deterministic_job_id(*identity))
            and observation["reply_message_id"] == str(rehearsal.deterministic_reply_id(*identity))
            and observation["job_status"] == "delivered" and observation["reply_text_complete"] is True
            and observation["reply_text_contract"] == linkage.CONTRACT, "rehearsal_delivery_binding")
    collection.uint(observation["reply_text_utf8_bytes"], 65535)
    dispatcher = _rehearsal_runtime(observation)
    collected = linkage._keys(read_json_artifact(*artifact(manifest["collection"])), {
        "schema", "job_id", "root_run_id", "payloads_sha256", "export_receipt", "observer_sha256",
        "source_before_sha256", "source_after_sha256", "dispatcher", "matching_receipts", "state",
        "remote_persistence_verified"})
    require(collected["schema"] == "raven-rehearsal-receipt-collection/1"
            and collected["state"] == "collected_prepared_not_persisted"
            and collected["remote_persistence_verified"] is False
            and type(collected["matching_receipts"]) is int and collected["matching_receipts"] == 1
            and collected["observer_sha256"] == observation_sha and collected["job_id"] == job_id
            and collected["dispatcher"] == dispatcher
            and artifact(collected["export_receipt"]) == (receipt_path, receipt_sha), "rehearsal_collection_binding")
    for key in ("source_before_sha256", "source_after_sha256"):
        linkage._digest(collected[key])
    receipt = collection.validate_export_receipt(linkage._read_artifact(receipt_path, receipt_sha), receipt_path.name)
    require(receipt["root_run_id"] == collected["root_run_id"] and receipt["job_id"] == job_id
            and receipt["payloads_sha256"] == collected["payloads_sha256"], "rehearsal_receipt_binding")
    evaluation_path, evaluation_sha = artifact(manifest["evaluation"])
    grade = rehearsal.bind_evaluation(observation, collection.Artifact(evaluation_path, evaluation_sha))
    request = linkage.VerificationRequest(dataset_path=dataset, dataset_sha256=dataset_sha,
        case_id=manifest["case_id"], commit=commit, rubric_path=rubric, rubric_id=grade["rubric_id"],
        rubric_sha256=rubric_sha, score=grade["score"], verdict=grade["verdict"], observation=observation,
        export_receipt_path=receipt_path, export_receipt_sha256=receipt_sha)
    question = linkage._dataset_question(request, None)
    loaded = rehearsal.load_question_file(dataset)
    require(loaded.sha256 == dataset_sha and loaded.file.site == rehearsal.SITE
            and loaded.file.student.owner_user_id == observation["owner_user_id"]
            and loaded.file.student.parent_channel_id == observation["parent_channel_id"]
            and linkage._text(question)["sha256"] == observation["question_sha256"]
            and receipt["completeness"]["expected"]["question"] == linkage._text(question), "rehearsal_question_binding")
    linkage._read_artifact(rubric, rubric_sha)
    linkage._receipt(request)
    return Inputs(request, receipt, digest)


def feedback_value(request):
    return {"case_id": request.case_id, "dataset_sha256": request.dataset_sha256, "commit": request.commit,
            "rubric_id": request.rubric_id, "rubric_sha256": request.rubric_sha256,
            "verification_scope": linkage.SCOPE, "verdict": request.verdict}


class ScopedSession(requests.Session):
    """Only this case's readback and one feedback POST can reach the transport."""

    def __init__(self, api_origin, inputs, *, clock=time.monotonic):
        super().__init__()
        self.trust_env = False
        self.origin = origin(api_origin)
        self.root_id = inputs.receipt["root_run_id"]
        self.expected_ids = {row["id"] for row in inputs.receipt["runs"]}
        self.feedback_value = feedback_value(inputs.request)
        self.score = inputs.request.score
        self.session_id = None
        self.feedback_id = None
        self.post_attempted = False
        self.total_bytes = self.pages = self.run_rows = 0
        self.cursor = None
        self.seen_cursors = set()
        self.clock = clock
        self.deadline = clock() + WALL_SECONDS
        adapter = HTTPAdapter(max_retries=Retry(total=0, connect=0, read=0, status=0, redirect=0))
        self.mount("https://", adapter)

    def __repr__(self):
        return "ScopedSession(<explicit case>)"

    def _body(self, kwargs):
        require("json" not in kwargs and isinstance(kwargs.get("data"), (str, bytes))
                and len(kwargs["data"]) <= 16384, "request_body_refused")
        return json_object(kwargs["data"])

    def _request_guard(self, method, url, kwargs):
        require(self.clock() < self.deadline, "case_deadline")
        parsed = urlsplit(url)
        require(parsed.scheme + "://" + parsed.netloc == self.origin and not parsed.query and not parsed.fragment,
                "request_origin_refused")
        require(not kwargs.get("params") and not kwargs.get("files") and not kwargs.get("proxies")
                and kwargs.get("auth") is None and kwargs.get("verify", True) is True
                and kwargs.get("cert") is None and kwargs.get("hooks") is None
                and not self.proxies and self.auth is None and self.trust_env is False, "request_options_refused")
        path = parsed.path
        if method == "GET" and path == "/info":
            require(not kwargs.get("data"), "request_body_refused")
        elif method == "GET" and path == f"/runs/{self.root_id}":
            require(not kwargs.get("data") and not self.post_attempted, "request_order_refused")
            self.cursor = None
            self.seen_cursors = set()
        elif method == "POST" and path == "/runs/query":
            body = self._body(kwargs)
            require(set(body) == {"is_root", "trace", "select", "session_id"} | ({"cursor"} if self.cursor else set())
                    and body["is_root"] is False and body["trace"] == self.root_id
                    and self.session_id is not None and body["session_id"] == self.session_id
                    and type(body["select"]) is list and len(body["select"]) == len(_SELECT)
                    and set(body["select"]) == _SELECT and body.get("cursor") == self.cursor
                    and not self.post_attempted and self.pages < MAX_PAGES, "query_scope_refused")
            self.pages += 1
        elif method == "POST" and path == "/feedback":
            body = self._body(kwargs)
            require(not self.post_attempted and self.session_id is not None, "feedback_repeat_refused")
            require(set(body) == {"id", "run_id", "key", "score", "value", "feedback_source",
                                  "created_at", "modified_at", "extend_trace_retention"}
                    and body["run_id"] == self.root_id and body["key"] == "raven_answer_evaluation"
                    and type(body["score"]) in (int, float) and body["score"] == self.score
                    and body["value"] == self.feedback_value
                    and body["feedback_source"] == {"type": "api", "metadata": {}}
                    and body["extend_trace_retention"] is True, "feedback_scope_refused")
            for key in ("created_at", "modified_at"):
                require(type(body[key]) is str and len(body[key]) <= 40, "feedback_time_refused")
                datetime.fromisoformat(body[key].replace("Z", "+00:00"))
            self.feedback_id = uuid_text(body["id"])
            self.post_attempted = True  # Set before transport: a timeout is ambiguous.
        elif method == "GET" and self.feedback_id and path == f"/feedback/{self.feedback_id}":
            require(self.post_attempted and not kwargs.get("data"), "request_order_refused")
        else:
            raise LiveRefused("request_not_allowed")
        return path

    def _run(self, row, *, root=False):
        require(type(row) is dict and uuid_text(row.get("id")) in self.expected_ids
                and row.get("trace_id") == self.root_id, "response_run_binding")
        # The installed SDK's converter can download these outside this Session.
        require(not row.get("s3_urls") and not row.get("attachments"), "external_attachment_refused")
        if root:
            require(row["id"] == self.root_id and row.get("parent_run_id") is None, "response_root_binding")
            session = uuid_text(row.get("session_id"))
            require(self.session_id in (None, session), "response_session_changed")
            self.session_id = session
        else:
            require(row["id"] != self.root_id and row.get("session_id") == self.session_id
                    and row.get("parent_run_id") in self.expected_ids, "response_child_binding")
        # Embedded trees are not the SDK query contract. Refuse hidden attachment paths.
        require(not row.get("child_runs"), "embedded_children_refused")
        self.run_rows += 1
        require(self.run_rows <= MAX_RUNS, "run_count_limit")

    def _response_guard(self, path, value):
        if path == f"/runs/{self.root_id}":
            self._run(value, root=True)
        elif path == "/runs/query":
            require(set(value) <= {"runs", "cursors"} and type(value.get("runs")) is list, "query_response_shape")
            for row in value["runs"]:
                self._run(row)
            cursors = value.get("cursors")
            require(cursors is None or type(cursors) is dict and set(cursors) <= {"next", "prev"}, "cursor_shape")
            cursor = (cursors or {}).get("next")
            require(cursor is None or type(cursor) is str and 1 <= len(cursor) <= 4096, "cursor_shape")
            require(cursor is None or cursor not in self.seen_cursors, "cursor_repeated")
            if cursor is not None:
                self.seen_cursors.add(cursor)
            self.cursor = cursor
        elif path.startswith("/feedback/"):
            require(value.get("id") == self.feedback_id and value.get("run_id") == self.root_id,
                    "feedback_response_binding")

    def request(self, method, url, **kwargs):
        method = method.upper()
        path = self._request_guard(method, url, kwargs)
        kwargs.update(timeout=TIMEOUT, stream=True, allow_redirects=False, verify=True)
        response = None
        try:
            response = super().request(method, url, **kwargs)
            require(200 <= response.status_code < 300, "http_status_refused")
            declared = response.headers.get("Content-Length")
            require(declared is None or declared.isdigit() and int(declared) <= RESPONSE_BYTES, "response_size_limit")
            chunks, size = [], 0
            for chunk in response.iter_content(chunk_size=65536):
                require(self.clock() < self.deadline, "case_deadline")
                size += len(chunk)
                self.total_bytes += len(chunk)
                require(size <= RESPONSE_BYTES and self.total_bytes <= CASE_BYTES, "response_size_limit")
                chunks.append(chunk)
            data = b"".join(chunks)
            # create_feedback only checks HTTP status. Some servers return no
            # JSON here; only the subsequent GET can prove persistence.
            if path != "/feedback":
                value = json_object(data)
                self._response_guard(path, value)
            response._content = data
            response._content_consumed = True
            return response
        except LiveRefused:
            raise
        except Exception:
            raise LiveRefused("transport_failed") from None
        finally:
            if response is not None:
                response.close()


def create_client(api_origin, api_key, inputs, profile_path):
    """Called only in the isolated child (or explicitly isolated fake-SDK tests)."""
    require(importlib.metadata.version("langsmith") == SDK_VERSION, "sdk_version_refused")
    private_directory(profile_path.parent)
    require(not profile_path.exists() and not profile_path.is_symlink(), "profile_path_refused")
    forbidden = [key for key in os.environ if key.startswith(("LANGCHAIN_", "LANGSMITH_", "OTEL_"))
                 or key.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "netrc"}]
    require(not forbidden, "ambient_configuration_refused")
    os.environ["LANGSMITH_CONFIG_FILE"] = str(profile_path)
    logging.disable(logging.CRITICAL)
    warnings.filterwarnings("ignore")
    from langsmith import Client
    session = ScopedSession(api_origin, inputs)
    try:
        client = Client(api_url=session.origin, api_key=api_key, session=session,
            retry_config=Retry(total=0, connect=0, read=0, status=0, redirect=0),
            timeout_ms=(10000, 30000), auto_batch_tracing=False, tracing_mode="langsmith",
            disable_prompt_cache=True, tracing_sampling_rate=1.0)
        return client, session
    except Exception:
        session.close()
        raise LiveRefused("sdk_initialization_refused") from None


def _exclusive_json(directory, name, value):
    private_directory(directory)
    require(re.fullmatch(r"[a-z0-9.-]{1,180}", name) is not None, "result_name_refused")
    data = linkage.canonical_bytes(value) + b"\n"
    target = directory / name
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return target


def child(args):
    logging.disable(logging.CRITICAL)
    warnings.filterwarnings("ignore")
    status = {"schema": "raven-langsmith-live-status/1", "complete": False, "code": "verification_failed"}
    session = None
    try:
        inputs = load_inputs(args.input_manifest, args.input_sha256, args.commit)
        raw_key = sys.stdin.buffer.read(4097)
        require(16 <= len(raw_key) <= 4096 and raw_key.isascii()
                and all(33 <= byte <= 126 for byte in raw_key), "credential_shape_refused")
        client, session = create_client(args.api_origin, raw_key.decode("ascii"), inputs,
                                       args.output_directory / (".absent-profile-" + args.operation_id))
        raw_key = b""
        result = linkage.verify_linkage(inputs.request, client=client)
        path = linkage.write_verification_receipt(args.output_directory, result)
        status = {"schema": "raven-langsmith-live-status/1", "complete": True, "code": "verified",
                  "receipt_name": path.name, "receipt_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                  "input_sha256": inputs.manifest_sha256}
    except (linkage.LinkageRefused, LiveRefused):
        # Fixed public code; never stringify arbitrary SDK exceptions.
        status["code"] = "verification_refused"
    except Exception:
        status["code"] = "verification_failed"
    finally:
        if session is not None:
            session.close()
    _exclusive_json(args.output_directory, args.operation_id + ".status.json", status)
    return 0 if status["complete"] else 1


def _key_bytes(path):
    linkage._no_symlink_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and 16 <= info.st_size <= 4096, "credential_file_refused")
        data = stream.read(4097)
        after = os.fstat(stream.fileno())
        require(len(data) == info.st_size and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns), "credential_file_changed")
    return data


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False


def stop_owned(process):
    """Bounded termination of only the new session started by this runner."""
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        for sig in handlers:
            signal.signal(sig, signal.SIG_IGN)
        for sig, seconds in ((signal.SIGINT, 20), (signal.SIGTERM, 10), (signal.SIGKILL, 5)):
            if not _group_alive(process.pid):
                process.wait(timeout=1)
                return
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                process.wait(timeout=1)
                return
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                process.poll()  # Reap the leader before checking group existence.
                if not _group_alive(process.pid):
                    process.wait(timeout=1)
                    return
                time.sleep(0.05)
        raise LiveRefused("child_not_quiescent")
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def _execute(args, inputs, operation):
    private_directory(args.output_directory)
    origin(args.api_origin)
    script = Path(__file__).resolve()
    command = [sys.executable, "-I", str(script), "--child", "--input-manifest", str(args.input_manifest),
        "--input-sha256", args.input_sha256, "--commit", args.commit, "--api-origin", args.api_origin,
        "--output-directory", str(args.output_directory), "--operation-id", operation]
    # Preserve HOME's meaning; profile loading is directed to a guarded absent file.
    environment = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR") if key in os.environ}
    environment.update(PYTHONDONTWRITEBYTECODE="1", PYTHON_DOTENV_DISABLED="1")
    key = _key_bytes(args.api_key_file)
    process = None
    old_term = signal.getsignal(signal.SIGTERM)
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, interrupted)
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env=environment, cwd=script.parents[2], start_new_session=True)
        process.communicate(input=key, timeout=WALL_SECONDS)
        key = b""
        require(not _group_alive(process.pid), "child_not_quiescent")
        require(process.returncode == 0, "child_verification_failed")
    except subprocess.TimeoutExpired:
        raise LiveRefused("child_deadline") from None
    finally:
        key = b""
        try:
            if process is not None and _group_alive(process.pid):
                stop_owned(process)
        finally:
            signal.signal(signal.SIGTERM, old_term)
    status_path = args.output_directory / (operation + ".status.json")
    linkage._no_symlink_path(status_path)
    info = status_path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= 4096, "child_result_invalid")
    status = json_object(status_path.read_bytes())
    linkage._keys(status, {"schema", "complete", "code", "receipt_name", "receipt_sha256", "input_sha256"})
    require(status["schema"] == "raven-langsmith-live-status/1" and status["complete"] is True
            and status["code"] == "verified" and status["input_sha256"] == args.input_sha256, "child_result_invalid")
    name = status["receipt_name"]
    require(type(name) is str and re.fullmatch(r"[0-9a-f-]{36}\.[0-9a-f-]{36}\.verified\.json", name) is not None,
            "child_result_invalid")
    result = read_json_artifact(args.output_directory / name, status["receipt_sha256"])
    expected = {"schema": "raven-langsmith-linkage-verification/1", "complete": True,
        "root_run_id": inputs.receipt["root_run_id"], "job_id": inputs.receipt["job_id"],
        "reply_message_id": inputs.request.observation["reply_message_id"],
        "reply_text_sha256": inputs.request.observation["reply_text_sha256"],
        "reply_text_utf8_bytes": inputs.request.observation["reply_text_utf8_bytes"],
        "reply_text_contract": linkage.CONTRACT, "export_receipt_sha256": inputs.request.export_receipt_sha256,
        "payloads_sha256": inputs.receipt["payloads_sha256"], "score": inputs.request.score,
        **feedback_value(inputs.request)}
    require(all(result.get(key) == value for key, value in expected.items()), "parent_result_binding")
    feedback = uuid_text(result.get("feedback_id"))
    require(name == f"{inputs.receipt['root_run_id']}.{feedback}.verified.json"
            and result.get("run_count") == len(inputs.receipt["runs"]), "parent_result_binding")
    linkage._private_trace_url({"url": result.get("private_trace_url")}, inputs.receipt["root_run_id"])
    return {"complete": True, "receipt_name": name, "receipt_sha256": status["receipt_sha256"]}


def execute(args, inputs):
    """Record a closed acceptance outcome even when the child times out."""
    private_directory(args.output_directory)
    operation = uuid4().hex
    result = None
    try:
        result = _execute(args, inputs, operation)
        return result
    finally:
        _exclusive_json(args.output_directory, operation + ".parent.json", {
            "schema": "raven-langsmith-live-parent/1", "complete": result is not None,
            "code": "verified" if result is not None else "acceptance_failed_no_automatic_retry",
            "input_sha256": inputs.manifest_sha256, "root_run_id": inputs.receipt["root_run_id"],
            "job_id": inputs.receipt["job_id"], "result": result,
        })


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-manifest", type=Path, required=True)
    parser.add_argument("--input-sha256", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--api-origin", required=True)
    parser.add_argument("--output-directory", type=Path, required=True)
    parser.add_argument("--api-key-file", type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--operation-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.child:
            require(not args.execute and re.fullmatch(r"[0-9a-f]{32}", args.operation_id or "") is not None,
                    "child_arguments")
            return child(args)
        inputs = load_inputs(args.input_manifest, args.input_sha256, args.commit)
        private_directory(args.output_directory)
        origin(args.api_origin)
        if not args.execute:
            print(json.dumps({"complete": False, "code": "inputs_validated_no_network"}))
            return 0
        require(args.api_key_file is not None, "credential_path_required")
        result = execute(args, inputs)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (Exception, KeyboardInterrupt):
        print('{"complete": false, "code": "live_verification_refused"}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
