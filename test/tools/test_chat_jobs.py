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

from scr.DB.crud.jobs import OPERATOR_UNCERTAIN_MIN_AGE_SECONDS, RagChatJobRepository
from scr.DB.models import RagChatJob
from scr.DB.models.base import utc_now
from scr.integrations.raven_job_contract import FAILURE_NOTICE_GENERAL, failure_notice_text
from scr.stores.access.backend_client import StudentAccessContext
from tools.chat_jobs.__main__ import EXIT_FAILED, EXIT_OK, EXIT_REFUSED, main, thread_pseudonym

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
    access = StudentAccessContext("synthetic.f4.student@example.invalid", "student", ())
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
    rows = [row for row in json.loads(out[out.index("\n[") + 1:]) if row["job_id"] == str(stuck_id)]
    assert rows == [{
        "job_id": str(stuck_id), "thread": thread_pseudonym(b"k" * 32, site, channel),
        "failure_kind": "invalid_model_answer", "uncertain_minutes": 3, "accepted_minutes_ago": 3,
        "waiting_jobs": 1, "resolvable": False,
    }]
    code, out, _ = _cli(["list-uncertain", "--json"], sessions=factory, now=t0_utc + timedelta(minutes=10))
    assert code == EXIT_OK and out.lstrip().startswith("[")
    assert [row["resolvable"] for row in json.loads(out) if row["job_id"] == str(stuck_id)] == [True]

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
