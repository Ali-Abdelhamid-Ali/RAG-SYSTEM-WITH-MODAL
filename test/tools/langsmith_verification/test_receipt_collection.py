"""Real private filesystem writes plus injected, text-free runtime receipts."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from uuid import UUID

import pytest

from tools.langsmith_verification import receipt_collection as module

NOW = datetime(2026, 10, 14, 12, tzinfo=timezone.utc)
JOB = str(UUID(int=1))
ROOT = str(UUID(int=2))
INV = str(UUID(int=3))
MODEL = str(UUID(int=4))


def summary(text):
    return {"characters": len(text), "utf8_bytes": len(text.encode()), "sha256": module.sha(text.encode())}


def receipt(*, job=JOB, root=ROOT, root_name="rag_answer_job", incomplete=False):
    def row(identity, parent, name, inv=None, kind=None):
        order = "20261014T120000000000Z" + identity
        return {"id": identity, "trace_id": root, "parent_run_id": parent, "name": name,
            "dotted_order": order if parent is None else "20261014T120000000000Z" + root + "." + order,
            "invocation_id": inv, "invocation_kind": kind, "inputs_sha256": "a" * 64, "outputs_sha256": "b" * 64}
    rows = [row(root, None, root_name)]
    expected = None
    if not incomplete:
        rows.append(row(MODEL, root, "generation", INV, "answer"))
        context = {"source_count": 0, "part_count": 0, "text_utf8_bytes": 0,
            "ordered_text_sha256": module.sha(module.canonical([])), "items": []}
        expected = {"lifecycle_started": True, "loss_detected": False, "expected_final_invocation_id": INV,
            "final_binding_id": INV, "no_answer_reason": None, "question": summary("PRIVATEQUESTION"),
            "final_answer": summary("PRIVATEANSWER"), "starts": [{"run_id": INV, "kind": "answer",
                "prompt_snapshot_complete": True, "prompt": [{"role": "user", **summary("PRIVATEQUESTION")}], "context": context}],
            "completions": [{"run_id": INV, "kind": "answer", "outcome": "succeeded", "raw_completion": summary("PRIVATEANSWER")}]}
    return {"schema": "raven-langsmith-export-attempt/1", "verification_scope": module.SCOPE, "state": "prepared",
        "root_run_id": root, "job_id": job, "redaction_mode": "full", "runs": rows,
        "payloads_sha256": module.sha(module.canonical(rows)),
        "completeness": {"complete": not incomplete, "reasons": ["expectation_missing"] if incomplete else [], "expected": expected}}


def named(data):
    data["payloads_sha256"] = module.sha(module.canonical(data["runs"]))
    return f"{data['root_run_id']}.{data['payloads_sha256']}.json", module.canonical(data)


class Source:
    def __init__(self, dispatcher, files):
        self.dispatcher, self.files = dispatcher, dict(files)
        self.snapshots = self.listings = self.reads = 0
        self.snapshot_hook = lambda data, number: None
        self.list_hook = lambda data, number: None
        self.read_hook = lambda data, number: data

    def snapshot(self):
        self.snapshots += 1
        data = {"schema": "raven-rehearsal-receipt-source/1", "observed_at": NOW.isoformat(),
            "container": copy.deepcopy(self.dispatcher), "directory": module.DIRECTORY,
            "filesystem": "tmpfs", "uid": 10001, "mode": 0o700}
        self.snapshot_hook(data, self.snapshots)
        return module.canonical(data)

    def list_receipts(self):
        self.listings += 1
        data = [{"name": name, "size": len(raw), "uid": 10001, "mode": 0o600, "kind": "regular"} for name, raw in sorted(self.files.items())]
        self.list_hook(data, self.listings)
        return data

    def read_receipt(self, name, *, max_bytes):
        self.reads += 1
        assert max_bytes == 4 * 1024 * 1024
        return self.read_hook(self.files[name], self.reads)


@pytest.fixture
def harness(tmp_path):
    # Resolve pytest's platform temp root before testing deliberate symlinks.
    tmp_path = tmp_path.resolve()
    destination = tmp_path / "private"
    destination.mkdir(mode=0o700)
    dispatcher = {"id": "f" * 64, "image": "sha256:" + "b" * 64, "image_ref": "rag-assistant-app:unit",
        "started_at": "2026-10-14T10:00:00Z", "running": True,
        "labels": {"com.docker.compose.project": "rag-assistant", "com.docker.compose.service": "dispatcher"}}
    observation = {"schema": "raven-rehearsal-observation/1", "evidence_scope": "local-fixture-operator-attested",
        "job_id": JOB, "job_status": "delivered", "reply_text_complete": True, "reply_text_contract": module.CONTRACT,
        "observed_at": NOW.isoformat(), "containers": {"api": {}, "dispatcher": dispatcher},
        "question_sha256": summary("PRIVATEQUESTION")["sha256"]}
    raw = module.canonical(observation)
    path = tmp_path / "observer.json"
    path.write_bytes(raw)
    proof = module.Artifact(path, module.sha(raw))
    source = Source(dispatcher, [named(receipt())])
    return source, proof, destination


def collect(harness, **kwargs):
    source, observation, destination = harness
    return module.collect_receipt(source=source, observation=observation, destination=destination,
                                  utcnow=lambda: NOW, **kwargs)


def test_collects_exact_private_receipt_without_text_or_persistence_claim(harness, capsys):
    result = collect(harness)
    path = Path(result["export_receipt"]["path"])
    assert path.stat().st_mode & 0o777 == 0o600
    assert module.sha(path.read_bytes()) == result["export_receipt"]["sha256"]
    assert result["state"] == "collected_prepared_not_persisted" and result["remote_persistence_verified"] is False
    assert result["matching_receipts"] == 1
    assert "PRIVATEQUESTION" not in path.read_text() and "PRIVATEANSWER" not in json.dumps(result)
    assert capsys.readouterr() == ("", "")


def test_unrelated_auxiliary_and_failed_receipts_do_not_block_matching_answer(harness):
    source, _, destination = harness
    for i, name in enumerate(("rag_title_job", "rag_summary_job", "rag_answer_job", "library_ingestion_job"), 10):
        other = receipt(job=str(UUID(int=i)), root=str(UUID(int=i + 100)), root_name=name, incomplete=True)
        if i % 2 == 0:
            other["redaction_mode"] = "identifiers_only"
        source.files.update([named(other)])
    result = collect(harness)
    assert result["job_id"] == JOB
    assert len(list(destination.iterdir())) == 1


@pytest.mark.parametrize("change", ["missing", "duplicate", "incomplete", "question", "text_key", "bad_envelope", "wrong_name", "identifiers_only"])
def test_missing_ambiguous_or_invalid_target_never_publishes(harness, change):
    source, _, destination = harness
    if change == "missing": source.files = dict([named(receipt(job=str(UUID(int=10))))])
    elif change == "duplicate": source.files.update([named(receipt(root=str(UUID(int=20))))])
    else:
        data = receipt(incomplete=change == "incomplete")
        if change == "question": data["completeness"]["expected"]["question"] = summary("different")
        elif change == "text_key": data["completeness"]["expected"]["question"]["text"] = "PRIVATEQUESTION"
        elif change == "bad_envelope": data["unknown"] = "PRIVATESECRET"
        elif change == "identifiers_only": data["redaction_mode"] = "identifiers_only"
        pair = named(data)
        source.files = {("bad.json" if change == "wrong_name" else pair[0]): pair[1]}
    with pytest.raises(module.EvidenceRefused) as caught: collect(harness)
    assert "PRIVATE" not in str(caught.value) and not list(destination.iterdir())


@pytest.mark.parametrize("change", ["id", "started", "stale", "mount", "mode", "symlink", "listing", "contents", "bound"])
def test_source_identity_epoch_listing_and_read_changes_are_refused(harness, change):
    source, _, destination = harness
    def snapshot(data, number):
        if change == "id" and number == 2: data["container"]["id"] = "a" * 64
        elif change == "started" and number == 2: data["container"]["started_at"] = "2026-10-14T11:00:00Z"
        elif change == "stale": data["observed_at"] = "2026-10-14T11:54:59Z"
        elif change == "mount": data["filesystem"] = "bind"
    def listing(data, number):
        if change == "mode": data[0]["mode"] = 0o644
        elif change == "symlink": data[0]["kind"] = "symlink"
        elif change == "listing" and number == 2: data.clear()
        elif change == "bound": data[0]["size"] = module.MAX_BYTES + 1
    source.snapshot_hook, source.list_hook = snapshot, listing
    if change == "contents": source.read_hook = lambda raw, number: raw if number == 1 else raw + b" "
    with pytest.raises(module.EvidenceRefused): collect(harness)
    assert not list(destination.iterdir())


def test_existing_target_unchanged_and_no_own_temp_left(harness):
    result = collect(harness)
    path = Path(result["export_receipt"]["path"])
    before = path.stat().st_ino, path.read_bytes()
    with pytest.raises(module.EvidenceRefused): collect(harness)
    assert (path.stat().st_ino, path.read_bytes()) == before
    assert len(list(harness[2].iterdir())) == 1


@pytest.mark.parametrize("kind", ["parent", "leaf", "world_readable"])
def test_private_destination_refuses_symlink_or_public_directory(harness, kind):
    source, proof, directory = harness
    if kind == "parent":
        link = directory.parent / "linked"
        link.symlink_to(directory, target_is_directory=True)
        harness = source, proof, link
    elif kind == "leaf":
        marker = directory.parent / "preserved"
        marker.write_bytes(b"unchanged")
        (directory / next(iter(source.files))).symlink_to(marker)
    else: directory.chmod(0o755)
    with pytest.raises(module.EvidenceRefused): collect(harness)
    if kind == "leaf": assert marker.read_bytes() == b"unchanged"
    assert not list(directory.glob(".owned-*"))


def test_owned_temp_is_removed_on_publication_failure(harness, monkeypatch):
    directory = harness[2]
    untouched = directory / ".owned-receipt-other"
    untouched.write_bytes(b"preserved")
    def fail(*args, **kwargs): raise OSError("PRIVATE-PATH")
    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(module.EvidenceRefused) as caught: collect(harness)
    assert caught.value.__context__ is None
    assert list(directory.iterdir()) == [untouched] and untouched.read_bytes() == b"preserved"


def test_adapter_error_and_deadline_are_fixed_refusals(harness):
    source, _, directory = harness
    def fail(): raise RuntimeError("PRIVATE-SOURCE")
    source.snapshot = fail
    with pytest.raises(module.EvidenceRefused) as caught: collect(harness)
    assert caught.value.__context__ is None and "PRIVATE" not in str(caught.value)
    times = iter((0, 181))
    with pytest.raises(module.EvidenceRefused, match="collection_deadline"):
        collect(harness, monotonic=lambda: next(times))
    assert not list(directory.iterdir())


@pytest.mark.parametrize("raw", [b'{"a":NaN}', b'{"a":Infinity}', b'{"a":-Infinity}', b'{"a":1,"a":2}'])
def test_nonstandard_or_duplicate_json_is_rejected(raw):
    with pytest.raises(module.EvidenceRefused): module.parse_json(raw)


def test_receipt_run_cap_accepts_1024_and_refuses_1025():
    data = receipt()
    base_order = data["runs"][0]["dotted_order"]
    for i in range(1022):
        row = copy.deepcopy(data["runs"][0])
        row.update(id=str(UUID(int=i + 100)), parent_run_id=ROOT, name="delivery",
            dotted_order=base_order + ".20261014T120000000000Z" + str(UUID(int=i + 100)))
        data["runs"].append(row)
    name, raw = named(data)
    assert len(module.validate_export_receipt(raw, name)["runs"]) == 1024
    row = copy.deepcopy(data["runs"][-1]); row["id"] = str(UUID(int=9999))
    row["dotted_order"] = base_order + ".20261014T120000000000Z" + row["id"]
    data["runs"].append(row)
    name, raw = named(data)
    with pytest.raises(module.EvidenceRefused, match="run_bound"): module.validate_export_receipt(raw, name)
