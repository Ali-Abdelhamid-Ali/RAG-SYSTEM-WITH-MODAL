"""Installed SDK 0.14.4 through fake HTTP transport; no sockets or credentials."""
import copy
from dataclasses import replace
from datetime import datetime
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
from types import SimpleNamespace
from uuid import UUID
import warnings

import pytest
import requests
from requests.adapters import BaseAdapter

from tools.langsmith_verification import langsmith_live as m
from tools.langsmith_verification import langsmith_linkage as linkage
from test.scr.test_trace_linkage import pipeline
from tools.student_simulation.guard import tool_sources_sha256


def wire_json(value):
    def encode(item):
        if isinstance(item, datetime):
            return item.isoformat()
        if isinstance(item, UUID):
            return str(item)
        raise TypeError("synthetic wire shape")
    return json.dumps(value, default=encode).encode()


@pytest.fixture
def case(tmp_path, monkeypatch, request):
    directory = tmp_path.resolve() / "private"
    directory.mkdir(mode=0o700)
    payloads, receipt, _ = pipeline(**getattr(request, "param", {}))
    def save(name, value):
        path = directory / name
        path.write_bytes(wire_json(value))
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    dataset = save("dataset.json", {"schema": "student-simulation-questions/1", "id": "unit-file",
        "site": "raven.localhost", "student": {"owner_user_id": "unit@example.invalid", "parent_channel_id": "abc123"},
        "conversations": [{"id": "c1", "questions": [{"id": "q1", "language": "en", "kind": "in_sources",
                                                        "text": "Exact question?"}]}]})
    rubric = save("rubric.json", {"id": "rubric-one", "version": 1})
    final = payloads[0]["outputs"]["final_answer"]
    observation = {"question_id": "q1", "job_id": receipt["job_id"], "job_status": "delivered",
        "reply_message_id": "reply-1", "reply_text_contract": linkage.CONTRACT, "reply_text_complete": True,
        "reply_text_sha256": hashlib.sha256(final.encode()).hexdigest(), "reply_text_utf8_bytes": len(final.encode())}
    quality = {"schema": "student-simulation-quality/1", "questions": [observation]}
    driver = {"schema": "student-simulation-run/1", "git_head": "a" * 40, "git_dirty": False, "exit_code": 0,
              "questions_file": {"sha256": dataset["sha256"]}, "tool_sources_sha256": tool_sources_sha256()}
    grade = {"schema": "raven-answer-case-evaluation/1", "case_id": "q1", "dataset_sha256": dataset["sha256"],
        "job_id": receipt["job_id"], "reply_message_id": "reply-1", "reply_text_sha256": observation["reply_text_sha256"],
        "commit": "a" * 40, "rubric_id": "rubric-one", "rubric_sha256": rubric["sha256"], "score": 1.0, "verdict": "pass"}
    spec = {"schema": "raven-langsmith-live-inputs/1", "commit": "a" * 40, "case_id": "q1",
            "dataset": dataset, "rubric": rubric, "driver_manifest": save("driver.json", driver),
            "quality_report": save("quality.json", quality), "evaluation": save("grade.json", grade),
            "export_receipt": save(receipt["root_run_id"] + "." + receipt["payloads_sha256"] + ".json", receipt)}
    manifest = save("inputs.json", spec)
    inputs = m.load_inputs(Path(manifest["path"]), manifest["sha256"], "a" * 40)
    rows = json.loads(wire_json(payloads))
    for row in rows:
        row["session_id"] = str(UUID(int=12))
        row.pop("session_name", None)
    rows[0]["app_path"] = f"/o/{UUID(int=11)}/projects/p/{UUID(int=12)}/r/{receipt['root_run_id']}"
    return SimpleNamespace(directory=directory, inputs=inputs, rows=rows, manifest=manifest,
                           spec=spec, driver=driver, quality=quality, grade=grade, save=save)


class Transport(BaseAdapter):
    def __init__(self, case, *, mutate=lambda path, value: value, feedback_error=False):
        self.case, self.mutate, self.feedback_error = case, mutate, feedback_error
        self.calls = []
        self.feedback = None

    def send(self, request, **kwargs):
        self.calls.append((request.method, request.path_url, request.body, kwargs))
        assert kwargs["stream"] is True and kwargs["timeout"] == (10, 30) and kwargs["verify"] is True
        assert kwargs["proxies"] == {}
        path = request.path_url
        if path == "/info":
            value = {"version": "0.9.0", "instance_flags": {}, "batch_ingest_config": {}}
        elif path.startswith("/runs/") and request.method == "GET":
            value = copy.deepcopy(self.case.rows[0])
        elif path == "/runs/query":
            value = {"runs": copy.deepcopy(self.case.rows[1:]), "cursors": {"next": None}}
        elif path == "/feedback" and request.method == "POST":
            self.feedback = json.loads(request.body)
            if self.feedback_error:
                raise requests.Timeout("PRIVATE_PROVIDER_PROMPT_PASSWORD_CANARY")
            value = copy.deepcopy(self.feedback)
        elif path.startswith("/feedback/"):
            value = copy.deepcopy(self.feedback)
            # GET Feedback has required-nullable trace_id; POST excludes None.
            value["trace_id"] = None
        else:
            pytest.fail("unexpected transport endpoint")
        response = requests.Response()
        response.status_code = 200
        response.headers = {"Content-Type": "application/json"}
        response.raw = io.BytesIO(wire_json(self.mutate(path, value)))
        response.url, response.request = request.url, request
        return response

    def close(self):
        pass


@pytest.fixture
def sdk_factory(monkeypatch):
    # Prevent all SDK ambient lookup without reading any actual private file.
    monkeypatch.setattr(os, "environ", {"PATH": "/usr/bin:/bin", "HOME": "/synthetic-unused-home"})
    old_disable, old_filters = logging.root.manager.disable, list(warnings.filters)
    made = []
    def factory(case, **options):
        os.environ.pop("LANGSMITH_CONFIG_FILE", None)
        client, session = m.create_client("https://api.smith.langchain.com", "SYNTHETIC_KEY_NOT_A_CREDENTIAL",
            case.inputs, case.directory / "absent-profile")
        assert session.get_adapter("https://api.smith.langchain.com").max_retries.total == 0
        transport = Transport(case, **options)
        session.mount("https://", transport)
        made.append(session)
        return client, session, transport
    yield factory
    for session in made:
        session.close()
    logging.disable(old_disable)
    warnings.filters[:] = old_filters


@pytest.mark.parametrize("case", [{}, {"prior": "failed"}, {"no_answer": True}], indirect=True)
def test_actual_sdk_readback_and_feedback_match_actual_capture_pipeline(case, sdk_factory):
    client, session, transport = sdk_factory(case)
    assert client.tracing_queue is None
    assert client.retry_config.total == client.retry_config.redirect == 0
    assert client._timeout == (10, 30)
    result = linkage.verify_linkage(case.inputs.request, client=client, policy=linkage.ReadPolicy(attempts=1))
    assert result["complete"] and result["run_count"] == len(case.rows)
    assert result["root_run_id"] == case.inputs.receipt["root_run_id"]
    assert sum(method == "POST" and path == "/feedback" for method, path, _, _ in transport.calls) == 1
    assert session.post_attempted and session.feedback_id == result["feedback_id"]
    assert "RAW JSON CANARY" not in json.dumps(result)
    assert not (case.directory / "absent-profile").exists()


def test_ambiguous_feedback_transport_failure_is_exactly_one_post_and_no_text(case, sdk_factory, capsys):
    client, session, transport = sdk_factory(case, feedback_error=True)
    with pytest.raises(linkage.LinkageRefused, match="feedback_create_ambiguous"):
        linkage.verify_linkage(case.inputs.request, client=client, policy=linkage.ReadPolicy(attempts=1))
    assert sum(path == "/feedback" for _, path, _, _ in transport.calls) == 1
    assert session.post_attempted
    assert "CANARY" not in "".join(capsys.readouterr())


@pytest.mark.parametrize("field", ["s3_urls", "attachments"])
@pytest.mark.parametrize("target", ["root", "child"])
def test_external_attachment_refused_before_sdk_converter(case, sdk_factory, monkeypatch, field, target):
    def mutate(path, value):
        if target == "root" and path.startswith("/runs/") and path != "/runs/query":
            value[field] = {"file": {"url": "https://external.invalid/private"}}
        elif target == "child" and path == "/runs/query":
            value["runs"][0][field] = {"file": {"url": "https://external.invalid/private"}}
        return value
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("out-of-session download"))
    client, _, transport = sdk_factory(case, mutate=mutate)
    with pytest.raises(linkage.LinkageRefused):
        linkage.verify_linkage(case.inputs.request, client=client, policy=linkage.ReadPolicy(attempts=1))
    assert all(path != "/feedback" for _, path, _, _ in transport.calls)


@pytest.mark.parametrize("url,options", [
    ("https://external.invalid/info", {}), ("http://api.smith.langchain.com/info", {}),
    ("https://api.smith.langchain.com/info?token=CANARY", {}),
    ("https://api.smith.langchain.com/runs", {}),
    ("https://api.smith.langchain.com/info", {"verify": False}),
    ("https://api.smith.langchain.com/info", {"proxies": {"https": "https://proxy.invalid"}}),
    ("https://api.smith.langchain.com/info", {"auth": ("user", "CANARY")}),
])
def test_origin_and_transport_option_refusals_never_reach_send(case, url, options):
    session = m.ScopedSession("https://api.smith.langchain.com", case.inputs)
    session.send = lambda *args, **kwargs: pytest.fail("transport reached")
    with pytest.raises(m.LiveRefused):
        session.get(url, **options)


def test_stream_cap_precedes_json_decode_and_closes_response(case, monkeypatch):
    session = m.ScopedSession("https://api.smith.langchain.com", case.inputs)
    raw = io.BytesIO(b"x" * (m.RESPONSE_BYTES + 1))
    response = requests.Response()
    response.status_code, response.raw, response.headers = 200, raw, {}
    session.send = lambda *args, **kwargs: response
    monkeypatch.setattr(m, "json_object", lambda value: pytest.fail("decoded oversized response"))
    with pytest.raises(m.LiveRefused, match="response_size_limit"):
        session.get(session.origin + "/info")
    assert raw.closed


def test_redirect_is_refused_without_following(case):
    session = m.ScopedSession("https://api.smith.langchain.com", case.inputs)
    response = requests.Response()
    response.status_code, response.raw = 302, io.BytesIO(b"{}"); calls = []
    def send(request, **kwargs):
        calls.append(kwargs)
        assert kwargs["allow_redirects"] is False
        return response
    session.send = send
    with pytest.raises(m.LiveRefused, match="http_status_refused"):
        session.get(session.origin + "/info")
    assert len(calls) == 1


def test_total_bytes_pages_runs_and_repeated_cursor_are_fail_closed(case):
    session = m.ScopedSession("https://api.smith.langchain.com", case.inputs)
    session._run(case.rows[0], root=True)
    page = {"runs": [], "cursors": {"next": "opaque-next"}}
    session._response_guard("/runs/query", page)
    with pytest.raises(m.LiveRefused, match="cursor_repeated"):
        session._response_guard("/runs/query", page)
    session.run_rows = m.MAX_RUNS
    with pytest.raises(m.LiveRefused, match="run_count_limit"):
        session._run(case.rows[1])
    body = {"is_root": False, "trace": session.root_id, "select": list(m._SELECT),
            "session_id": session.session_id, "cursor": session.cursor}
    session.pages = m.MAX_PAGES
    with pytest.raises(m.LiveRefused, match="query_scope_refused"):
        session._request_guard("POST", session.origin + "/runs/query", {"data": json.dumps(body)})
    session.total_bytes = m.CASE_BYTES
    response = requests.Response(); response.status_code = 200
    response.raw, response.headers = io.BytesIO(b"{}"), {}
    session.send = lambda *a, **kw: response
    with pytest.raises(m.LiveRefused, match="response_size_limit"):
        session.get(session.origin + "/info")


@pytest.mark.parametrize("which,change", [
    ("driver", {"git_head": "b" * 40}), ("driver", {"git_dirty": True}),
    ("driver", {"tool_sources_sha256": {}}), ("grade", {"job_id": str(UUID(int=999))}),
    ("grade", {"reply_message_id": "another-reply"}), ("grade", {"commit": "b" * 40}),
    ("grade", {"dataset_sha256": "b" * 64}), ("grade", {"reply_text_sha256": "b" * 64}),
])
def test_artifact_bindings_refuse_before_network(case, which, change):
    value = copy.deepcopy(getattr(case, which)); value.update(change)
    key = "driver_manifest" if which == "driver" else "evaluation"
    case.spec[key] = case.save("changed.json", value)
    manifest = case.save("changed-inputs.json", case.spec)
    with pytest.raises(m.LiveRefused):
        m.load_inputs(Path(manifest["path"]), manifest["sha256"], "a" * 40)


def test_two_jobs_with_same_question_cannot_share_one_case(case):
    row = copy.deepcopy(case.quality["questions"][0]); row["job_id"] = str(UUID(int=999))
    case.quality["questions"].append(row)
    case.spec["quality_report"] = case.save("changed-quality.json", case.quality)
    manifest = case.save("changed-inputs.json", case.spec)
    with pytest.raises(m.LiveRefused, match="case_ambiguous"):
        m.load_inputs(Path(manifest["path"]), manifest["sha256"], "a" * 40)


@pytest.mark.parametrize("change", ["rehearsal_sources", "rehearsal_schema", "unknown_schema"])
def test_existing_simulator_manifest_cannot_be_relabelled_or_extended(case, change):
    spec = copy.deepcopy(case.spec)
    if change == "rehearsal_sources":
        spec["evidence_sources"] = {}
    else:
        spec["schema"] = "raven-langsmith-rehearsal-inputs/1" if change == "rehearsal_schema" else "unknown/1"
    manifest = case.save("wrong-profile.json", spec)
    with pytest.raises((m.LiveRefused, linkage.LinkageRefused)):
        m.load_inputs(Path(manifest["path"]), manifest["sha256"], "a" * 40)


def test_default_cli_validates_without_reading_key_or_starting_child(case, monkeypatch, capsys):
    monkeypatch.setattr(m, "_key_bytes", lambda *args: pytest.fail("key read"))
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("child started"))
    result = m.main(["--input-manifest", case.manifest["path"], "--input-sha256", case.manifest["sha256"],
        "--commit", "a" * 40, "--api-origin", "https://api.smith.langchain.com", "--output-directory", str(case.directory)])
    assert result == 0
    assert json.loads(capsys.readouterr().out)["code"] == "inputs_validated_no_network"


def args_for(case):
    return SimpleNamespace(output_directory=case.directory, api_origin="https://api.smith.langchain.com",
        input_manifest=Path(case.manifest["path"]), input_sha256=case.manifest["sha256"],
        commit="a" * 40, api_key_file=case.directory / "synthetic-key")


def test_parent_timeout_stops_only_its_new_process_group_with_sanitized_environment(case, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "DO_NOT_FORWARD_CANARY")
    monkeypatch.setenv("LANGSMITH_API_KEY", "DO_NOT_FORWARD_CANARY")
    monkeypatch.setenv("PYTHONPATH", "DO_NOT_FORWARD_CANARY")
    monkeypatch.setattr(m, "_key_bytes", lambda path: b"SYNTHETIC_KEY_CANARY")
    captured, stopped = {}, []
    class Process:
        pid = 987654321
        def communicate(self, *, input, timeout):
            assert input == b"SYNTHETIC_KEY_CANARY" and timeout == 180
            raise subprocess.TimeoutExpired("fixed", timeout)
    def popen(command, **kwargs):
        captured.update(command=command, **kwargs)
        return Process()
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(m, "_group_alive", lambda pid: pid == Process.pid)
    monkeypatch.setattr(m, "stop_owned", lambda process: stopped.append(process.pid))
    with pytest.raises(m.LiveRefused, match="child_deadline"):
        m.execute(args_for(case), case.inputs)
    assert stopped == [Process.pid]
    assert captured["start_new_session"] is True
    assert captured["stdout"] == captured["stderr"] == subprocess.DEVNULL
    assert set(captured["env"]) <= {"PATH", "HOME", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "PYTHON_DOTENV_DISABLED"}
    assert "CANARY" not in repr(captured)
    assert captured["command"][1] == "-I"


def test_parent_termination_enters_same_owned_cleanup(case, monkeypatch):
    monkeypatch.setattr(m, "_key_bytes", lambda path: b"SYNTHETIC_KEY_CANARY")
    stopped = []
    original = signal.getsignal(signal.SIGTERM)
    class Process:
        pid = 987654321
        def communicate(self, **kwargs):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(m, "_group_alive", lambda pid: True)
    monkeypatch.setattr(m, "stop_owned", lambda process: stopped.append(process.pid))
    with pytest.raises(KeyboardInterrupt):
        m.execute(args_for(case), case.inputs)
    assert stopped == [Process.pid]
    assert signal.getsignal(signal.SIGTERM) == original


def test_owned_cleanup_is_bounded_and_refuses_if_group_survives(monkeypatch):
    sent, waits = [], []
    ticks = iter(range(0, 1000, 6))
    monkeypatch.setattr(m.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(m.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(m, "_group_alive", lambda pid: True)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: sent.append((pid, sig)))
    process = SimpleNamespace(pid=987654321, poll=lambda: None, wait=lambda **kw: waits.append(kw))
    before = signal.getsignal(signal.SIGINT)
    with pytest.raises(m.LiveRefused, match="child_not_quiescent"):
        m.stop_owned(process)
    assert sent == [(process.pid, signal.SIGINT), (process.pid, signal.SIGTERM), (process.pid, signal.SIGKILL)]
    assert signal.getsignal(signal.SIGINT) == before


def test_owned_cleanup_does_not_signal_an_already_quiescent_group(monkeypatch):
    monkeypatch.setattr(m, "_group_alive", lambda pid: False)
    monkeypatch.setattr(os, "killpg", lambda *args: pytest.fail("no owned process remains"))
    waits = []
    m.stop_owned(SimpleNamespace(pid=987654321, wait=lambda **kwargs: waits.append(kwargs)))
    assert waits == [{"timeout": 1}]


def test_ambient_profile_or_proxy_rejected_without_loading_sdk(case, monkeypatch):
    monkeypatch.setattr(os, "environ", {"LANGSMITH_API_KEY": "AMBIENT_CANARY"})
    with pytest.raises(m.LiveRefused, match="ambient_configuration_refused"):
        m.create_client("https://api.smith.langchain.com", "SYNTHETIC_KEY", case.inputs, case.directory / "absent")


def test_zero_exit_does_not_imply_verification_success(case, monkeypatch):
    monkeypatch.setattr(m, "_key_bytes", lambda path: b"SYNTHETIC_KEY_CANARY")
    process = SimpleNamespace(pid=987654321, returncode=0, communicate=lambda **kw: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: process)
    monkeypatch.setattr(m, "_group_alive", lambda pid: False)
    with pytest.raises(FileNotFoundError):
        m.execute(args_for(case), case.inputs)


def test_changed_rubric_or_manifest_hash_refuses_before_client(case):
    rubric = Path(case.spec["rubric"]["path"])
    rubric.write_bytes(b"CHANGED_SYNTHETIC_RUBRIC")
    with pytest.raises(linkage.LinkageRefused, match="artifact_digest_mismatch"):
        m.load_inputs(Path(case.manifest["path"]), case.manifest["sha256"], "a" * 40)
    with pytest.raises(linkage.LinkageRefused, match="artifact_digest_mismatch"):
        m.load_inputs(Path(case.manifest["path"]), "b" * 64, "a" * 40)


def test_forged_feedback_body_cannot_reach_transport(case):
    session = m.ScopedSession("https://api.smith.langchain.com", case.inputs)
    session.session_id = str(UUID(int=12))
    session.send = lambda *a, **kw: pytest.fail("unreviewed feedback reached transport")
    with pytest.raises(m.LiveRefused, match="feedback_scope_refused"):
        session.request("POST", session.origin + "/feedback", data=json.dumps({"run_id": str(UUID(int=999)), "value": "CANARY"}))
    assert session.post_attempted is False


def test_successful_feedback_empty_response_still_requires_get_readback(case, sdk_factory, monkeypatch):
    client, session, transport = sdk_factory(case)
    original = transport.send
    def empty(request, **kwargs):
        response = original(request, **kwargs)
        if request.method == "POST" and request.path_url == "/feedback":
            response.raw = io.BytesIO(b"")
        return response
    monkeypatch.setattr(transport, "send", empty)
    result = linkage.verify_linkage(case.inputs.request, client=client, policy=linkage.ReadPolicy(attempts=1))
    assert result["complete"]
    assert any(method == "GET" and path.startswith("/feedback/") for method, path, _, _ in transport.calls)
