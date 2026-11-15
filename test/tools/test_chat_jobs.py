"""``python -m tools.chat_jobs`` (M13, F4): unstick an ``uncertain`` answer.

The pure half drives the command line with no database at all (every refusal
must happen before one is opened).  The MariaDB half makes a real
``uncertain`` answer with a second question waiting behind it, lists it
without student text, and resolves it into the existing failure notice.
"""
from __future__ import annotations

import ast
import io
import json
from datetime import UTC, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

import tools.chat_jobs.__main__ as chat_jobs_main
from scr.DB.crud.jobs import (
    OPERATOR_UNCERTAIN_MIN_AGE_SECONDS,
    RagChatJobRepository,
    UncertainAnswerJob,
    UncertainResolution,
)
from scr.DB.models import RagChatJob
from scr.DB.models.base import utc_now
from scr.integrations.raven_job_contract import FAILURE_NOTICE_GENERAL, failure_notice_text
from scr.stores.access.backend_client import StudentAccessContext
from scr.shared.account_identity_epoch import identity_epoch_digest
from tools.chat_jobs.__main__ import EXIT_FAILED, EXIT_OK, EXIT_REFUSED, EXIT_UNKNOWN, main, thread_pseudonym

_REPO = Path(__file__).resolve().parents[2]


def _no_database():
    raise AssertionError("this command must not open the database")


def _cli(argv, *, sessions=None, now=None, key=b"k" * 32):
    out, err = io.StringIO(), io.StringIO()
    code = main(
        argv,
        session_factory_factory=(lambda: sessions) if sessions is not None else _no_database,
        now=(lambda: now) if now is not None else None,
        pseudonym_key=key,
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------
# Refusals before any database
# --------------------------------------------------------------------------


def test_resolve_without_yes_refuses_and_opens_no_database() -> None:
    code, out, err = _cli(["resolve-uncertain", str(uuid4())])
    assert code == EXIT_REFUSED and out == ""
    assert "--yes" in err and "ما اتغيرش حاجة" in err


@pytest.mark.parametrize("argv", [
    ["resolve-uncertain", "not-a-uuid", "--yes"],
    ["resolve-uncertain", str(uuid4()), "--yes", "--min-age-minutes", "9"],
    ["resolve-uncertain", str(uuid4()), "--yes", "--min-age-minutes", "0"],
    ["list-uncertain", "--min-age-minutes", "5"],
    ["list-uncertain", "--limit", "0"],
    ["list-uncertain", "--limit", "501"],
    ["list-uncertain", "--limit", "many"],
    ["cancel", str(uuid4())],
    [],
])
def test_bad_arguments_are_refused_before_the_database(argv) -> None:
    code, out, err = _cli(argv)
    assert code == EXIT_REFUSED and out == "" and err.startswith("usage error:")


def test_a_database_failure_is_reported_without_details() -> None:
    def broken():
        raise OperationalError("SELECT 1", {}, Exception("secret detail"))

    code, out, err = _cli(["list-uncertain"], sessions=broken)
    assert code == EXIT_FAILED and out == "" and "OperationalError" in err and "secret detail" not in err


def test_the_thread_pseudonym_is_keyed_and_never_the_channel() -> None:
    first = thread_pseudonym(b"a" * 32, "site.test", "3k24otvlhd")
    assert first == thread_pseudonym(b"a" * 32, "site.test", "3k24otvlhd")
    assert first != thread_pseudonym(b"b" * 32, "site.test", "3k24otvlhd")
    assert first != thread_pseudonym(b"a" * 32, "other.test", "3k24otvlhd")
    assert "3k24otvlhd" not in first and first.startswith("thread-") and len(first) == len("thread-") + 12


# --------------------------------------------------------------------------
# Truncation, commit uncertainty and the outcome texts (fake repository)
# --------------------------------------------------------------------------


class _FakeTransaction:
    def __init__(self, log, *, commit_error=None):
        self._log, self._commit_error = log, commit_error

    def commit(self):
        self._log.append("commit")
        if self._commit_error is not None:
            raise self._commit_error

    def rollback(self):
        self._log.append("rollback")


class _FakeSession:
    def __init__(self, log, **kwargs):
        self._log, self._kwargs = log, kwargs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._log.append("close")
        return False

    def begin(self):
        self._log.append("begin")
        return _FakeTransaction(self._log, **self._kwargs)


def _fake_repository(monkeypatch, *, jobs=(), resolution=None, error=None):
    calls = []

    class Repository:
        def __init__(self, session):
            pass

        def list_uncertain_answers(self, *, limit):
            calls.append(limit)
            return list(jobs)[:limit]

        def resolve_uncertain_answer_by_operator(self, **kwargs):
            if error is not None:
                raise error
            return resolution

    monkeypatch.setattr(chat_jobs_main, "RagChatJobRepository", Repository)
    return calls


def _uncertain(index, now):
    return UncertainAnswerJob(
        job_id=uuid4(), site="site.test", channel_id=f"channel-{index}", failure_kind="invalid_model_answer",
        accepted_at=now - timedelta(hours=1), uncertain_since=now - timedelta(minutes=30), waiting_jobs=0,
    )


def test_a_cut_listing_says_it_is_cut(monkeypatch) -> None:
    now = utc_now().replace(tzinfo=UTC)
    calls = _fake_repository(monkeypatch, jobs=[_uncertain(i, now) for i in range(3)])
    log = []
    code, out, _ = _cli(["list-uncertain", "--limit", "2"], sessions=lambda: _FakeSession(log), now=now)
    assert code == EXIT_OK and calls == [3]
    listing = json.loads(out[out.index("\n{") + 1:])
    assert (len(listing["jobs"]), listing["truncated"], listing["limit"]) == (2, True, 2)
    assert "متقصوصة" in out and "أول 2 بس" in out
    code, out, _ = _cli(["list-uncertain", "--limit", "3", "--json"], sessions=lambda: _FakeSession(log), now=now)
    listing = json.loads(out)
    assert (len(listing["jobs"]), listing["truncated"]) == (3, False) and calls == [3, 4]
    code, out, _ = _cli(["list-uncertain"], sessions=lambda: _FakeSession(log), now=now)
    assert calls[-1] == 101 and "متقصوصة" not in out


def test_a_failed_commit_is_reported_as_unknown_not_as_unchanged(monkeypatch) -> None:
    job_id = uuid4()
    _fake_repository(monkeypatch, resolution=UncertainResolution(
        outcome="resolved", job_id=job_id, failure_kind="invalid_model_answer", notice_due=True,
    ))
    log = []
    code, out, err = _cli(
        ["resolve-uncertain", str(job_id), "--yes"],
        sessions=lambda: _FakeSession(log, commit_error=OperationalError("COMMIT", {}, Exception("secret"))),
    )
    assert code == EXIT_UNKNOWN and out == "" and log == ["begin", "commit", "close"]
    assert "مش مؤكدة" in err and "list-uncertain" in err and "ما اتغيرش حاجة" not in err and "secret" not in err


def test_a_failure_before_the_commit_rolls_back_and_says_nothing_changed(monkeypatch) -> None:
    _fake_repository(monkeypatch, error=OperationalError("SELECT", {}, Exception("secret")))
    log = []
    code, out, err = _cli(["resolve-uncertain", str(uuid4()), "--yes"], sessions=lambda: _FakeSession(log))
    assert code == EXIT_FAILED and out == "" and log == ["begin", "rollback", "close"]
    assert "ما اتغيرش حاجة" in err and "secret" not in err


def test_a_refusal_is_rolled_back_and_never_committed(monkeypatch) -> None:
    job_id = uuid4()
    _fake_repository(monkeypatch, resolution=UncertainResolution(outcome="too_recent", job_id=job_id))
    log = []
    code, _, err = _cli(["resolve-uncertain", str(job_id), "--yes"], sessions=lambda: _FakeSession(log))
    assert code == EXIT_REFUSED and log == ["begin", "rollback", "close"] and "ما اتغيرش حاجة" in err


@pytest.mark.parametrize(("resolution", "expected", "absent"), [
    (dict(outcome="resolved", failure_kind="invalid_model_answer", notice_due=False),
     "مش هياخد رسالة فشل", "الترتيب مش مضمون"),
    (dict(outcome="resolved", failure_kind="invalid_model_answer", notice_due=True),
     "الترتيب مش مضمون", "مش هياخد رسالة فشل"),
    (dict(outcome="answer_recovered", failure_kind="generation_lease_expired"),
     "هيسلّم الإجابة المتسجلة", "رسالة الفشل العربية للطالب"),
])
def test_each_written_outcome_tells_the_operator_what_follows(monkeypatch, resolution, expected, absent) -> None:
    job_id = uuid4()
    _fake_repository(monkeypatch, resolution=UncertainResolution(job_id=job_id, **resolution))
    log = []
    code, out, _ = _cli(["resolve-uncertain", str(job_id), "--yes"], sessions=lambda: _FakeSession(log))
    assert code == EXIT_OK and log == ["begin", "commit", "close"]
    assert str(job_id) in out and expected in out and absent not in out


def test_the_documented_container_commands_name_real_services() -> None:
    import yaml

    doc = chat_jobs_main.__doc__
    isolated = yaml.safe_load((_REPO / "infrastructure/raven_isolated/api.compose.yml").read_text())["services"]
    production = yaml.safe_load((_REPO / "infrastructure/production/compose.yml").read_text())["services"]
    assert "exec rag-chat-native-dispatcher python -m tools.chat_jobs" in doc
    assert "rag-chat-native-dispatcher" in isolated
    assert "dc exec dispatcher python -m tools.chat_jobs" in doc and "dispatcher" in production
    assert "<dispatcher>" not in (_REPO / "infrastructure/raven_isolated/api.Dockerfile").read_text()
    runbook = (_REPO / "infrastructure/production/RUNBOOK.md").read_text()
    assert "dc exec dispatcher python -m tools.chat_jobs resolve-uncertain <job_id> --yes" in runbook
    # The production dispatcher runs the API image, which ships the tool.  M13
    # P2: the server never builds, so the image is RAG_APP_IMAGE, which the
    # local build overlay (and tools/production/build_release.sh) builds from
    # the API Dockerfile.
    assert production["dispatcher"]["image"] == production["api"]["image"]
    assert production["api"]["image"].startswith("${RAG_APP_IMAGE:?")
    overlay = yaml.safe_load((_REPO / "infrastructure/production/compose.build.yml").read_text())["services"]
    assert overlay["api"]["build"]["dockerfile"] == "infrastructure/raven_isolated/api.Dockerfile"


# --------------------------------------------------------------------------
# The image ships the tool
# --------------------------------------------------------------------------


def test_the_api_image_ships_the_tool() -> None:
    dockerfile = (_REPO / "infrastructure/raven_isolated/api.Dockerfile").read_text().splitlines()
    ignore = (_REPO / "infrastructure/raven_isolated/api.Dockerfile.dockerignore").read_text().splitlines()
    assert "COPY --chown=appuser:appuser tools/chat_jobs /app/tools/chat_jobs" in dockerfile
    assert ignore[ignore.index("*") + 1:].count("!tools/chat_jobs/") == 1
    assert "!tools/chat_jobs/**" in ignore and "!tools/" not in ignore and "!tools/**" not in ignore


def test_the_shipped_tool_imports_nothing_first_party_the_image_lacks() -> None:
    modules = sorted((_REPO / "tools" / "chat_jobs").glob("*.py"))
    assert len(modules) >= 2
    first_party = set()
    for module in modules:
        for node in ast.walk(ast.parse(module.read_text(), filename=str(module))):
            if isinstance(node, ast.Import):
                first_party.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                first_party.add(node.module)
    ours = {name for name in first_party if name.split(".")[0] in {"scr", "tools", "test", "infrastructure"}}
    assert ours and all(name.startswith("scr.") or name.startswith("tools.chat_jobs") for name in ours), ours


# --------------------------------------------------------------------------
# MariaDB: list, refuse while young, resolve, notice, thread moves
# --------------------------------------------------------------------------


@pytest.mark.non_rag_mariadb
def test_list_and_resolve_an_uncertain_answer_end_to_end(migrated_native_schema) -> None:
    access = StudentAccessContext("synthetic.f4.student@example.invalid", "student", (), identity_epoch=identity_epoch_digest(owner_user_id="synthetic.f4.student@example.invalid", created="2025-01-01 00:00:00"))
    site, channel = "synthetic-f4.test", f"thread-f4-{uuid4().hex[:8]}"
    stuck_id, waiting_id = uuid4(), uuid4()
    questions = {}
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        for job_id in (stuck_id, waiting_id):
            question = f"Synthetic private question {job_id.hex}"
            questions[job_id] = question
            repository.accept_native_answer_in_transaction(
                access=access, job_id=job_id, site=site, channel_id=channel,
                question_message_id=f"source-{job_id.hex}", source_revision=0, question=question,
                question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
                global_queue_limit=100, owner_queue_limit=100,
            )
        t0 = (utc_now() + timedelta(seconds=1)).replace(microsecond=0)
        claim = repository.claim_next_generation(lease_seconds=30, now=t0, native_only=True)
        assert claim is not None and claim.id == stuck_id
        repository.mark_generation_started(job_id=stuck_id, lease_fence=claim.lease_fence, now=t0)
        repository.mark_ambiguous_failure(
            job_id=stuck_id, lease_fence=claim.lease_fence, failure_kind="invalid_model_answer", now=t0,
        )
        session.commit()
    t0_utc = t0.replace(tzinfo=UTC)

    # The listing: ids, pseudonym, ages and counts only.
    code, out, err = _cli(["list-uncertain"], sessions=factory, now=t0_utc + timedelta(minutes=3))
    assert code == EXIT_OK and err == ""
    for secret in (*questions.values(), access.user_id, channel, site):
        assert secret not in out
    listing = json.loads(out[out.index("\n{") + 1:])
    assert listing["limit"] == 100 and isinstance(listing["truncated"], bool)
    rows = [row for row in listing["jobs"] if row["job_id"] == str(stuck_id)]
    assert rows == [{
        "job_id": str(stuck_id), "thread": thread_pseudonym(b"k" * 32, site, channel),
        "failure_kind": "invalid_model_answer", "uncertain_minutes": 3, "accepted_minutes_ago": 3,
        "waiting_jobs": 1, "resolvable": False,
    }]
    code, out, _ = _cli(["list-uncertain", "--json"], sessions=factory, now=t0_utc + timedelta(minutes=10))
    assert code == EXIT_OK and out.lstrip().startswith("{")
    assert [row["resolvable"] for row in json.loads(out)["jobs"] if row["job_id"] == str(stuck_id)] == [True]

    # Too young: refused, nothing written.
    code, out, err = _cli(["resolve-uncertain", str(stuck_id), "--yes"], sessions=factory,
                          now=t0_utc + timedelta(seconds=OPERATOR_UNCERTAIN_MIN_AGE_SECONDS - 1))
    assert code == EXIT_REFUSED and out == "" and "ما اتغيرش حاجة" in err
    code, _, _ = _cli(["resolve-uncertain", str(stuck_id), "--yes", "--min-age-minutes", "30"], sessions=factory,
                      now=t0_utc + timedelta(minutes=20))
    assert code == EXIT_REFUSED
    with Session(migrated_native_schema) as session:
        assert session.get(RagChatJob, stuck_id).state == "uncertain"

    resolved_at = t0_utc + timedelta(minutes=20)
    code, out, err = _cli(["resolve-uncertain", str(stuck_id), "--yes"], sessions=factory, now=resolved_at)
    assert code == EXIT_OK and str(stuck_id) in out and "رسالة الفشل" in out
    assert "الترتيب مش مضمون" in out
    for secret in (*questions.values(), access.user_id, channel):
        assert secret not in out + err
    # A second run finds nothing to do.
    code, _, err = _cli(["resolve-uncertain", str(stuck_id), "--yes"], sessions=factory,
                        now=resolved_at + timedelta(minutes=1))
    assert code == EXIT_REFUSED and "مش uncertain" in err
    code, _, err = _cli(["resolve-uncertain", str(uuid4()), "--yes"], sessions=factory, now=resolved_at)
    assert code == EXIT_REFUSED and "مفيش answer job" in err

    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        job = session.get(RagChatJob, stuck_id)
        assert (job.state, job.failure_kind, job.completed_at) == (
            "failed", "invalid_model_answer", resolved_at.replace(tzinfo=None),
        )
        later = resolved_at.replace(tzinfo=None) + timedelta(seconds=1)
        notice = repository.claim_next_failure_notice(lease_seconds=30, now=later)
        assert notice is not None and notice.id == stuck_id
        assert failure_notice_text(notice.failure_kind) == FAILURE_NOTICE_GENERAL
        following = repository.claim_next_generation(lease_seconds=30, now=later, native_only=True)
        assert following is not None and following.id == waiting_id
        session.commit()
