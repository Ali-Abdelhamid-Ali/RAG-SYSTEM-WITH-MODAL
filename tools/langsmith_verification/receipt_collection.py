"""Collect one text-free export receipt through an explicitly injected adapter.

No Docker, network, credential loader, polling, or runtime discovery is provided.
Source identity/mount metadata is an authorized operator's attestation; the
caller must supply it from the owned dispatcher before it is restarted.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Protocol
from uuid import UUID, uuid4

MAX_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_RUNS = 1024
DIRECTORY = "/run/rag-trace-receipts"
SCOPE = "final_answer_with_prompt_context"
CONTRACT = "raven-bridge-reply-text/1"
_NAMES = {"rag_answer_job", "queue_wait", "retrieval", "embedding", "qdrant_search", "rerank",
          "neighbor_lookup", "prompt_build", "delivery", "feedback", "generation", "query_rewrite",
          "model_run:title", "model_run:summary"}
_KINDS = {"answer", "query_rewrite", "title", "summary"}


class EvidenceRefused(ValueError):
    """Only fixed codes; never response text or nested transport exceptions."""


def require(ok, code):
    if not ok:
        raise EvidenceRefused(code)


def guarded_call(function, *args, **kwargs):
    """Do not attach arbitrary adapter/OS exception messages to evidence errors."""
    failed = False
    result = None
    try:
        result = function(*args, **kwargs)
    except EvidenceRefused:
        raise
    except Exception:
        failed = True
    require(not failed, "adapter_or_io_failed")
    return result


def keys(value, expected):
    require(type(value) is dict and set(value) == set(expected), "shape_invalid")
    return value


def digest(value):
    require(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None, "digest_invalid")
    return value


def uuid_text(value, nullable=False):
    if value is None and nullable:
        return None
    require(type(value) is str, "uuid_invalid")
    valid = False
    try:
        valid = str(UUID(value)) == value
    except ValueError:
        pass
    require(valid, "uuid_invalid")
    return value


def uint(value, maximum=2_147_483_647):
    require(type(value) is int and 0 <= value <= maximum, "count_invalid")
    return value


def moment(value):
    require(type(value) is str and len(value) <= 40, "time_invalid")
    parsed = None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    require(parsed is not None and parsed.tzinfo is not None, "time_invalid")
    return parsed.astimezone(timezone.utc)


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def sha(value):
    return hashlib.sha256(value).hexdigest()


def _pairs(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result, "duplicate_key")
        result[name] = value
    return result


def parse_json(raw):
    require(type(raw) is bytes and len(raw) <= MAX_BYTES, "json_bound")
    value = None
    try:
        def reject_constant(_value):
            raise ValueError
        value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=reject_constant)
    except (ValueError, UnicodeError, RecursionError):
        pass
    require(type(value) is dict, "json_invalid")
    return value


@dataclass(frozen=True, repr=False)
class Artifact:
    path: Path = field(repr=False)
    sha256: str


def _directory_fd(path, private=False):
    path = Path(path)
    require(path.is_absolute() and ".." not in path.parts, "path_invalid")
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if private:
            require(info.st_uid == os.getuid() and not stat.S_IMODE(info.st_mode) & 0o077, "directory_not_private")
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_artifact(artifact):
    return guarded_call(_read_artifact, artifact)


def _read_artifact(artifact):
    digest(artifact.sha256)
    parent = _directory_fd(artifact.path.parent)
    try:
        fd = os.open(artifact.path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode) and before.st_size <= MAX_BYTES, "artifact_invalid")
            raw = stream.read(MAX_BYTES + 1)
            after = os.fstat(stream.fileno())
        require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) ==
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                and len(raw) == before.st_size and sha(raw) == artifact.sha256, "artifact_changed")
        return raw
    finally:
        os.close(parent)


def write_private(directory, name, raw):
    return guarded_call(_write_private, directory, name, raw)


def _write_private(directory, name, raw):
    require(type(name) is str and re.fullmatch(r"[a-zA-Z0-9._-]{1,180}", name) is not None,
            "filename_invalid")
    require(type(raw) is bytes and len(raw) <= MAX_BYTES, "output_bound")
    fd = _directory_fd(directory, private=True)
    temporary = ".owned-receipt-" + uuid4().hex
    created = False
    try:
        out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        created = True
        with os.fdopen(out, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        if created:
            os.unlink(temporary, dir_fd=fd)
        os.close(fd)
    return Artifact(Path(directory) / name, sha(raw))


def _text_summary(value):
    keys(value, {"characters", "utf8_bytes", "sha256"})
    chars, size = uint(value["characters"], 32768), uint(value["utf8_bytes"], 65535)
    require(chars <= size <= chars * 4, "text_summary_invalid")
    digest(value["sha256"])


def _context(value):
    keys(value, {"source_count", "part_count", "text_utf8_bytes", "ordered_text_sha256", "items"})
    items = value["items"]
    require(type(items) is list and len(items) <= 20, "context_bound")
    total_parts = total_bytes = 0
    for rank, item in enumerate(items, 1):
        keys(item, {"rank", "label", "characters", "utf8_bytes", "sha256", "parts", "pages_count", "source_spans_count"})
        require(type(item["rank"]) is int and item["rank"] == rank and item["label"] == f"S{rank}", "context_order")
        _text_summary({key: item[key] for key in ("characters", "utf8_bytes", "sha256")})
        uint(item["pages_count"], 256); uint(item["source_spans_count"], 256)
        require(type(item["parts"]) is list and 1 <= len(item["parts"]) <= 3, "context_bound")
        last_end, last_chunk = 0, -1
        for part in item["parts"]:
            keys(part, {"chunk_index", "start", "end", "characters", "utf8_bytes", "sha256"})
            _text_summary({key: part[key] for key in ("characters", "utf8_bytes", "sha256")})
            start, end, chunk = (uint(part[key]) for key in ("start", "end", "chunk_index"))
            require(last_end <= start < end <= item["characters"] and chunk > last_chunk
                    and end - start == part["characters"], "context_order")
            last_end, last_chunk = end, chunk
        total_parts += len(item["parts"])
        total_bytes += item["utf8_bytes"]
    require(uint(value["source_count"], 20) == len(items)
            and uint(value["part_count"], 60) == total_parts
            and uint(value["text_utf8_bytes"], 65535) == total_bytes
            and digest(value["ordered_text_sha256"]) == sha(canonical(items)), "context_summary_mismatch")


def validate_export_envelope(raw, name):
    """Bound and bind every candidate before inspecting its job. Non-target
    receipt contents remain in memory and are neither copied nor reported.
    """
    data = parse_json(raw)
    keys(data, {"schema", "verification_scope", "state", "root_run_id", "job_id", "payloads_sha256",
                "redaction_mode", "completeness", "runs"})
    require(data["schema"] == "raven-langsmith-export-attempt/1" and data["verification_scope"] == SCOPE
            and data["state"] == "prepared" and data["redaction_mode"] in {"full", "identifiers_only"}, "receipt_contract")
    root = uuid_text(data["root_run_id"])
    uuid_text(data["job_id"])
    require(name == f"{root}.{digest(data['payloads_sha256'])}.json", "receipt_filename")
    rows = data["runs"]
    require(type(rows) is list and 1 <= len(rows) <= MAX_RUNS, "run_bound")
    require(sha(canonical(rows)) == data["payloads_sha256"], "payload_digest")
    seen, invocations = {}, {}
    for index, row in enumerate(rows):
        keys(row, {"id", "trace_id", "parent_run_id", "name", "dotted_order", "invocation_id",
                   "invocation_kind", "inputs_sha256", "outputs_sha256"})
        rid, parent = uuid_text(row["id"]), uuid_text(row["parent_run_id"], True)
        require(rid not in seen and row["trace_id"] == root and type(row["name"]) is str
                and re.fullmatch(r"[a-z][a-z0-9_:]{0,63}", row["name"])
                and ((index == 0 and rid == root and parent is None)
                     or (index > 0 and parent in seen)), "receipt_graph")
        prefix = "" if parent is None else seen[parent]["dotted_order"] + "."
        order = row["dotted_order"]
        require(type(order) is str and len(order) <= 4096 and order.startswith(prefix)
                and re.fullmatch(r"[0-9]{8}T[0-9]{12}Z" + re.escape(rid), order[len(prefix):]) is not None,
                "receipt_graph")
        inv = uuid_text(row["invocation_id"], True)
        model_names = {"answer": "generation", "query_rewrite": "query_rewrite", "title": "model_run:title", "summary": "model_run:summary"}
        require((inv is None and row["invocation_kind"] is None and row["name"] not in model_names.values())
                or (inv is not None and row["invocation_kind"] in _KINDS
                    and model_names[row["invocation_kind"]] == row["name"] and inv not in invocations), "invocation_binding")
        if inv is not None:
            invocations[inv] = row["invocation_kind"]
        digest(row["inputs_sha256"]); digest(row["outputs_sha256"])
        seen[rid] = row
    complete = keys(data["completeness"], {"complete", "reasons", "expected"})
    require(type(complete["complete"]) is bool and type(complete["reasons"]) is list
            and len(complete["reasons"]) <= 32 and all(type(reason) is str
                and re.fullmatch(r"[a-z_]{1,64}", reason) for reason in complete["reasons"])
            and (complete["expected"] is None or type(complete["expected"]) is dict), "receipt_contract")
    return data


def validate_export_receipt(raw, name):
    """Allowlist every field copied to disk for the selected answer job."""
    data = validate_export_envelope(raw, name)
    require(data["redaction_mode"] == "full" and data["runs"][0]["name"] == "rag_answer_job", "receipt_contract")
    require(all(row["name"] in _NAMES for row in data["runs"]), "receipt_contract")
    invocations = {row["invocation_id"]: row["invocation_kind"] for row in data["runs"] if row["invocation_id"] is not None}
    complete = data["completeness"]
    require(complete["complete"] is True and complete["reasons"] == [], "receipt_incomplete")
    raw_expected = complete["expected"]
    # ``rejected_answer_ids`` (2026-11-08) is optional so older receipts verify.
    optional = {"rejected_answer_ids"} if type(raw_expected) is dict and "rejected_answer_ids" in raw_expected else set()
    expected = keys(raw_expected, {"lifecycle_started", "loss_detected", "expected_final_invocation_id",
        "final_binding_id", "no_answer_reason", "question", "final_answer", "starts", "completions"} | optional)
    rejected_ids = expected.get("rejected_answer_ids") or []
    require(type(rejected_ids) is list and len(rejected_ids) <= 2, "rejected_bound")
    rejected = {uuid_text(rid) for rid in rejected_ids}
    require(expected["lifecycle_started"] is True and expected["loss_detected"] is False, "lifecycle_incomplete")
    _text_summary(expected["question"]); _text_summary(expected["final_answer"])
    starts, finishes = {}, {}
    require(type(expected["starts"]) is list and len(expected["starts"]) <= 16
            and type(expected["completions"]) is list and len(expected["completions"]) <= 16, "invocation_bound")
    for row in expected["starts"]:
        keys(row, {"run_id", "kind", "prompt_snapshot_complete", "prompt", "context"})
        rid = uuid_text(row["run_id"])
        require(rid not in starts and row["kind"] in _KINDS and type(row["prompt_snapshot_complete"]) is bool, "start_invalid")
        if row["prompt"] is not None:
            require(row["prompt_snapshot_complete"] is True and type(row["prompt"]) is list and len(row["prompt"]) <= 64, "prompt_bound")
            total = 0
            for message in row["prompt"]:
                keys(message, {"role", "characters", "utf8_bytes", "sha256"})
                require(message["role"] in {"system", "user", "assistant"}, "prompt_role")
                _text_summary({key: message[key] for key in ("characters", "utf8_bytes", "sha256")})
                total += message["utf8_bytes"]
            require(total <= 65535, "prompt_bound")
        if row["context"] is not None:
            _context(row["context"])
        starts[rid] = row
    for row in expected["completions"]:
        keys(row, {"run_id", "kind", "outcome", "raw_completion"})
        rid = uuid_text(row["run_id"])
        require(rid not in finishes and row["kind"] in _KINDS
                and row["outcome"] in {"succeeded", "failed", "cancelled", "uncertain"}, "finish_invalid")
        if row["raw_completion"] is not None:
            require(row["kind"] == "answer", "raw_scope")
            _text_summary(row["raw_completion"])
        finishes[rid] = row
    require(set(starts) == set(finishes) == set(invocations)
            and all(starts[rid]["kind"] == finishes[rid]["kind"] == invocations[rid] for rid in starts), "invocations_missing")
    final, binding = uuid_text(expected["expected_final_invocation_id"], True), uuid_text(expected["final_binding_id"], True)
    answers = {rid for rid, row in starts.items() if row["kind"] == "answer"}
    if final is None:
        require(binding is None and not answers and expected["no_answer_reason"] in {"clarification", "course_choice"}, "no_answer_unproven")
    else:
        require(binding == final and final in answers and expected["no_answer_reason"] is None
                and starts[final]["prompt"] is not None and starts[final]["context"] is not None
                and finishes[final]["raw_completion"] is not None and finishes[final]["outcome"] == "succeeded"
                and all(finishes[rid]["outcome"] == "failed" or rid in rejected for rid in answers - {final}), "final_binding")
    return data


class ReceiptSource(Protocol):
    def snapshot(self) -> bytes: ...
    def list_receipts(self) -> list[dict]: ...
    def read_receipt(self, name: str, *, max_bytes: int) -> bytes: ...


def _source_snapshot(raw, dispatcher, now):
    data = keys(parse_json(raw), {"schema", "observed_at", "container", "directory", "filesystem", "uid", "mode"})
    require(data["schema"] == "raven-rehearsal-receipt-source/1" and data["container"] == dispatcher
            and data["directory"] == DIRECTORY and data["filesystem"] == "tmpfs"
            and type(data["uid"]) is int and data["uid"] == 10001
            and type(data["mode"]) is int and data["mode"] == 0o700, "receipt_source_binding")
    require(0 <= (now - moment(data["observed_at"])).total_seconds() <= 300, "receipt_source_stale")
    return data


def collect_receipt(*, source: ReceiptSource, observation: Artifact, destination: Path,
                    utcnow=lambda: datetime.now(timezone.utc), monotonic=time.monotonic) -> dict:
    """No deletion/retry. Calls are checked against 180s between operations;
    the executor must also enforce a hard outer deadline on its adapter calls.
    The pinned observation, rather than free-form job/container arguments,
    binds the source to the runtime epoch observed for this exact question.
    """
    deadline = monotonic() + 180
    def call(function, *args, **kwargs):
        require(monotonic() < deadline, "collection_deadline")
        value = guarded_call(function, *args, **kwargs)
        require(monotonic() < deadline, "collection_deadline")
        return value

    observed = parse_json(read_artifact(observation))
    require(observed.get("schema") == "raven-rehearsal-observation/1"
            and observed.get("evidence_scope") == "local-fixture-operator-attested"
            and observed.get("job_status") == "delivered"
            and observed.get("reply_text_complete") is True
            and observed.get("reply_text_contract") == CONTRACT, "observation_contract")
    job_id = uuid_text(observed.get("job_id"))
    require(0 <= (utcnow() - moment(observed.get("observed_at"))).total_seconds() <= 300, "observation_stale")
    containers = keys(observed.get("containers"), {"api", "dispatcher"})
    dispatcher = keys(containers["dispatcher"], {"id", "image", "image_ref", "started_at", "running", "labels"})
    digest(dispatcher["id"]); moment(dispatcher["started_at"])
    require(type(dispatcher["image"]) is str and re.fullmatch(r"sha256:[0-9a-f]{64}", dispatcher["image"])
            and type(dispatcher["image_ref"]) is str
            and re.fullmatch(r"rag-assistant-app:[A-Za-z0-9._-]{1,128}", dispatcher["image_ref"])
            and dispatcher["running"] is True and dispatcher["labels"] == {
                "com.docker.compose.project": "rag-assistant", "com.docker.compose.service": "dispatcher"}, "dispatcher_invalid")
    before = call(source.snapshot)
    _source_snapshot(before, dispatcher, utcnow())
    entries = call(source.list_receipts)
    require(type(entries) is list and len(entries) <= MAX_RUNS, "receipt_listing_bound")
    names, found, total = set(), [], 0
    for entry in entries:
        keys(entry, {"name", "size", "mode", "uid", "kind"})
        name = entry["name"]
        require(type(name) is str and re.fullmatch(r"[0-9a-f-]{36}\.[0-9a-f]{64}\.json", name) is not None
                and name not in names and entry["kind"] == "regular"
                and type(entry["mode"]) is int and entry["mode"] == 0o600
                and type(entry["uid"]) is int and entry["uid"] == 10001, "receipt_entry_refused")
        names.add(name)
        size = uint(entry["size"], MAX_BYTES)
        total += size
        require(total <= MAX_TOTAL_BYTES, "collection_bound")
        raw = call(source.read_receipt, name, max_bytes=MAX_BYTES)
        require(type(raw) is bytes and len(raw) == size, "receipt_changed")
        parsed = validate_export_envelope(raw, name)
        if parsed["job_id"] == job_id:
            parsed = validate_export_receipt(raw, name)
            found.append((name, raw, parsed))
    require(len(found) == 1, "receipt_missing_or_ambiguous")
    name, raw, receipt = found[0]
    # Re-read the exact selected file before publishing; no dangling changing source.
    require(call(source.read_receipt, name, max_bytes=MAX_BYTES) == raw, "receipt_changed")
    require(call(source.list_receipts) == entries, "receipt_listing_changed")
    after = call(source.snapshot)
    _source_snapshot(after, dispatcher, utcnow())
    require(moment(parse_json(after)["observed_at"]) >= moment(parse_json(before)["observed_at"]), "receipt_source_changed")
    require(receipt["completeness"]["expected"]["question"]["sha256"] == observed.get("question_sha256"), "receipt_question_binding")
    read_artifact(observation)
    require(monotonic() < deadline, "collection_deadline")
    stored = write_private(destination, name, raw)
    return {"schema": "raven-rehearsal-receipt-collection/1", "job_id": job_id,
            "root_run_id": receipt["root_run_id"], "payloads_sha256": receipt["payloads_sha256"],
            "export_receipt": {"path": str(stored.path), "sha256": stored.sha256},
            "observer_sha256": observation.sha256, "source_before_sha256": sha(before),
            "source_after_sha256": sha(after), "dispatcher": dispatcher, "matching_receipts": 1,
            "state": "collected_prepared_not_persisted", "remote_persistence_verified": False}
