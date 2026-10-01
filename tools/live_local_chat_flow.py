#!/usr/bin/env python3
"""Run the explicitly authorized loopback local-chat acceptance flow.

The script makes durable *test-chat* writes only after ``--live`` is passed.
It never creates ERP users, never reads rows outside the IDs it generated, and
never prints cookies, credentials, prompts, or model replies.  Use
``--assert-db`` only from a process whose DATABASE_URL is already configured;
that mode performs scoped read-only checks after the API writes complete.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import time
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_REQUEST_TIMINGS: list[dict[str, object]] = []


class FlowError(RuntimeError):
    pass


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Exercise the local cookie-owned FastAPI chat flow.")
    parser.add_argument("--live", action="store_true", help="Required acknowledgement that this writes test chats and calls the configured model.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8001", help="Loopback FastAPI address only.")
    parser.add_argument("--assert-db", action="store_true", help="Read only the newly created test rows through configured DATABASE_URL.")
    parser.add_argument("--require-summary", action="store_true", help="Fail unless the scoped chat has a durable summary after three successful turns.")
    parser.add_argument("--with-admin", action="store_true", help="Exercise training draft/review/export using a preconfigured separate admin token.")
    parser.add_argument("--admin-token-env", default="RAVEN_ANALYTICS_ADMIN_TOKEN", help="Environment variable containing the temporary test-only admin token.")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path(os.getenv("RAG_LIVE_TEST_MANIFEST", "/tmp/rag-feature-live-manifest.json")),
        help="Private 0600 checkpoint containing only generated IDs and step status.",
    )
    parser.add_argument("--prepare-env", type=Path, help="Create a 0600 temporary Compose override after checking only the built-in Administrator record.")
    parser.add_argument("--admin-env-file", type=Path, help="Read the temporary admin token from a 0600 override file without printing it.")
    parser.add_argument(
        "--long-summary-acceptance",
        action="store_true",
        help="Opt-in paid local test of bounded multi-chunk summary coverage; requires --live --assert-db.",
    )
    return parser.parse_args()


def _assert_loopback(base_url: str) -> str:
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname not in LOCAL_HOSTS:
        raise FlowError("--base-url must be an http loopback address")
    return base_url.rstrip("/")


def _load_local_database_environment() -> None:
    """Load the ignored local tunnel configuration only when DB checks are opted in."""

    from dotenv import load_dotenv

    load_dotenv(Path.cwd() / ".env", override=False)


def _prepare_env(path: Path) -> None:
    """Prepare only a temporary test override; it never starts a service."""

    _load_local_database_environment()
    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from sqlalchemy import text

    if path.exists():
        raise FlowError("temporary env path already exists; refuse to replace it")
    path.parent.mkdir(parents=True, exist_ok=True)
    with create_session_factory(DatabaseSettings.from_environment())() as session:
        exists = session.scalar(text("SELECT 1 FROM `tabUser` WHERE name = :name LIMIT 1"), {"name": "Administrator"})
    if exists != 1:
        raise FlowError("the built-in Administrator reviewer is unavailable")
    token = secrets.token_urlsafe(48)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(
                f"RAVEN_ANALYTICS_ADMIN_TOKEN={token}\n"
                "RAVEN_ANALYTICS_ADMIN_REVIEWER_USER_ID=Administrator\n"
                "RAVEN_CHAT_HISTORY_LIMIT=4\n"
            )
    finally:
        os.chmod(path, 0o600)


def _admin_token(args: argparse.Namespace) -> str:
    if args.admin_env_file is not None:
        info = args.admin_env_file.stat()
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise FlowError("--admin-env-file must have mode 0600")
        for line in args.admin_env_file.read_text(encoding="utf-8").splitlines():
            name, separator, value = line.partition("=")
            if separator and name == "RAVEN_ANALYTICS_ADMIN_TOKEN":
                if len(value) >= 32:
                    return value
        raise FlowError("temporary admin env file has no valid admin token")
    token = os.getenv(args.admin_token_env, "")
    if len(token) < 32:
        raise FlowError("--with-admin requires a configured temporary admin token environment variable")
    return token


def _write_manifest(path: Path, state: dict[str, object]) -> None:
    """Keep generated identifiers recoverable without storing cookies or text."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(state, handle, sort_keys=True)
            handle.write("\n")
    finally:
        os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    os.chmod(path, 0o600)


def _request(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    expected: int | tuple[int, ...],
    json_body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> dict:
    started = time.monotonic()
    response: httpx.Response | None = None
    try:
        response = client.request(method, path, json=json_body, headers=headers)
    finally:
        _REQUEST_TIMINGS.append(
            {
                "method": method,
                "path": path,
                "status": response.status_code if response is not None else "transport_error",
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        )
    assert response is not None
    expected_values = (expected,) if isinstance(expected, int) else expected
    if response.status_code not in expected_values:
        # Detail is deliberately not printed: a deployment may include an
        # upstream diagnostic, and the caller only needs the safe status.
        raise FlowError(f"{method} {path} returned HTTP {response.status_code}, expected {expected_values}")
    if response.status_code == 204:
        return {}
    try:
        body = response.json()
    except ValueError as exc:
        raise FlowError(f"{method} {path} did not return JSON") from exc
    if not isinstance(body, dict):
        raise FlowError(f"{method} {path} returned an unexpected JSON shape")
    return body


def _origin(base_url: str) -> dict[str, str]:
    return {"Origin": base_url}


def _start_cookie_session(client: httpx.Client, base_url: str) -> None:
    _request(client, "POST", "/v1/local/session", expected=204, headers=_origin(base_url))


def _create_chat(client: httpx.Client, base_url: str) -> UUID:
    body = _request(client, "POST", "/v1/chats", expected=200, headers=_origin(base_url))
    return UUID(body["chat_id"])


def _send(client: httpx.Client, base_url: str, chat_id: UUID, request_id: UUID, question: str) -> dict:
    body = _request(
        client,
        "POST",
        f"/v1/chats/{chat_id}/messages",
        expected=200,
        headers=_origin(base_url),
        json_body={"request_id": str(request_id), "question": question},
    )
    if not isinstance(body.get("reply_message_id"), str) or not isinstance(body.get("reply"), str):
        raise FlowError("message response omitted the expected reply identity")
    return body


def _admin_flow(
    client: httpx.Client,
    chat_id: UUID,
    question_id: UUID,
    answer_id: UUID,
    model_run_id: UUID,
    feedback_id: UUID,
    dataset_version: str,
    token: str,
) -> UUID:
    headers = {"Authorization": f"Bearer {token}"}
    draft = _request(
        client,
        "POST",
        "/v1/admin/training/drafts",
        expected=200,
        headers=headers,
        json_body={
            "chat_id": str(chat_id),
            "question_message_id": str(question_id),
            "answer_message_id": str(answer_id),
            "dataset_version": dataset_version,
            "model_run_id": str(model_run_id),
            "source_feedback_id": str(feedback_id),
            "use_suggested_answer": True,
        },
    )
    example_id = UUID(draft["example_id"])
    listed = _request(
        client,
        "POST",
        "/v1/admin/training/list",
        expected=200,
        headers=headers,
        json_body={"dataset_version": dataset_version, "review_state": "pending", "limit": 10},
    )
    example = next((row for row in listed.get("examples", []) if row.get("example_id") == str(example_id)), None)
    if not isinstance(example, dict):
        raise FlowError("new training draft was not available in its bounded pending list")
    edited = _request(
        client,
        "PATCH",
        f"/v1/admin/training/{example_id}",
        expected=200,
        headers=headers,
        json_body={"completion_snapshot": "A corrected concise synthetic medical answer.", "expected_review_version": example["review_version"]},
    )
    # A stale correction version must be rejected rather than overwrite the
    # reviewer’s current target.
    _request(
        client,
        "PATCH",
        f"/v1/admin/training/{example_id}",
        expected=409,
        headers=headers,
        json_body={"completion_snapshot": "This stale edit must not apply.", "expected_review_version": example["review_version"]},
    )
    reviewed = _request(
        client,
        "POST",
        f"/v1/admin/training/{example_id}/review",
        expected=200,
        headers=headers,
        json_body={"review_state": "approved", "expected_review_version": edited["review_version"]},
    )
    if reviewed.get("review_state") != "approved" or reviewed.get("eligible") is not True:
        raise FlowError("training review did not produce an approved eligible example")
    exported = _request(
        client,
        "POST",
        "/v1/admin/training/export",
        expected=200,
        headers=headers,
        json_body={"dataset_version": dataset_version, "limit": 10},
    )
    if str(example_id) not in {row.get("example_id") for row in exported.get("examples", [])}:
        raise FlowError("approved test training example was absent from its scoped export")
    rejected = _request(
        client,
        "POST",
        f"/v1/admin/training/{example_id}/review",
        expected=200,
        headers=headers,
        json_body={"review_state": "rejected", "expected_review_version": reviewed["review_version"]},
    )
    if rejected.get("eligible") is not False or rejected.get("review_state") != "rejected":
        raise FlowError("synthetic example did not return to rejected and ineligible")
    return example_id


def _scoped_database_assertions(
    *,
    chat_id: UUID,
    question_ids: list[UUID],
    answer_ids: list[UUID],
    fact_id: UUID,
    training_example_id: UUID | None,
    fact_prompt: str,
    fact_consumer_chat_id: UUID,
    fact_consumer_question_id: UUID,
    fact_consumer_answer_id: UUID,
    expected_questions: list[str],
    require_summary: bool,
) -> None:
    """Read only direct primary-key/foreign-key matches generated by this run."""

    _load_local_database_environment()
    if not os.getenv("DATABASE_URL", "").strip():
        raise FlowError("--assert-db requires DATABASE_URL in this process")
    # Import only after the caller explicitly opts into read-only assertions.
    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.DB.models.chat import Chat
    from scr.DB.models.chat_event import ChatEvent
    from scr.DB.models.message_feedback import MessageFeedback
    from scr.DB.models.messages import Message
    from scr.DB.models.model_run import ModelRun
    from scr.DB.models.training_example import TrainingExample
    from scr.DB.models.user_memory_fact import UserMemoryFact
    from sqlalchemy import func, select

    session_factory = create_session_factory(DatabaseSettings.from_environment())
    with session_factory() as session:
        chat = session.get(Chat, chat_id)
        if chat is None or chat.user_id is not None or chat.dev_session_id is None:
            raise FlowError("scoped test chat did not retain its local cookie owner")
        title_words = chat.title.split()
        if chat.title_source != "generated" or not 1 <= len(title_words) <= 10:
            raise FlowError("first meaningful question did not receive a valid generated title")
        if require_summary and (not chat.summary or chat.summary_version < 1 or chat.summary_through_message_id is None):
            raise FlowError("summary was required but no bounded summary was persisted")
        if require_summary:
            summary = chat.summary.casefold()
            generic_acknowledgements = {"that's correct", "that is correct", "correct", "ok", "okay"}
            if summary.strip(". !") in generic_acknowledgements:
                raise FlowError("summary was a generic acknowledgement rather than durable context")
            if "arter" not in summary or not any(marker in summary for marker in ("prefer", "brief", "english")):
                raise FlowError("summary omitted the synthetic medical topic or explicit preference")
        message_count = session.scalar(select(func.count()).select_from(Message).where(Message.chat_id == chat_id))
        if message_count != len(question_ids) + len(answer_ids):
            raise FlowError("scoped test transcript is incomplete")
        all_runs = list(session.scalars(select(ModelRun).where(ModelRun.chat_id == chat_id)))
        answer_runs = [run for run in all_runs if run.invocation_kind == "answer"]
        if chat.total_tokens_used != sum(run.total_tokens or 0 for run in all_runs):
            raise FlowError("chat total usage does not equal scoped provider-reported model-run totals")
        for run in all_runs:
            if run.outcome != "succeeded" or run.completed_at is None or run.latency_ms is None:
                raise FlowError("scoped successful model run has an incomplete lifecycle")
            if not run.provider or not run.configured_model or not run.prompt_messages or not run.request_parameters:
                raise FlowError("scoped model run omitted provider or full prompt/request provenance")
            known_usage = (run.input_tokens, run.output_tokens, run.total_tokens, run.cached_tokens)
            if any(value is not None for value in known_usage) and not run.usage_source:
                raise FlowError("provider-reported token values omitted their provenance source")
        run_count = len(answer_runs)
        if run_count != len(answer_ids):
            raise FlowError("model invocation rows are missing for the scoped answers")
        by_answer = {run.answer_message_id: run for run in answer_runs}
        answer_messages = {
            row.id: row for row in session.scalars(select(Message).where(Message.id.in_(answer_ids)))
        }
        for answer_id in answer_ids:
            run = by_answer.get(answer_id)
            message = answer_messages.get(answer_id)
            if run is None or message is None or run.outcome != "succeeded" or run.completed_at is None:
                raise FlowError("answer lifecycle was not durably completed and linked")
            if message.token_count != run.output_tokens:
                raise FlowError("assistant completion token metadata diverges from provider output usage")
            question = expected_questions[answer_ids.index(answer_id)]
            prompt_text = "\n".join(
                entry.get("content", "") for entry in (run.prompt_messages or []) if isinstance(entry, dict)
            )
            if question not in prompt_text:
                raise FlowError("answer model prompt omitted its actual scoped question")
            if not run.prompt_messages or not run.request_parameters:
                raise FlowError("actual answer run omitted its captured request provenance")
        title_run = session.scalar(
            select(ModelRun).where(
                ModelRun.chat_id == chat_id,
                ModelRun.invocation_kind == "title",
                ModelRun.triggering_message_id == question_ids[0],
            )
        )
        if title_run is None or title_run.outcome != "succeeded" or title_run.answer_message_id is not None:
            raise FlowError("generated title model run is incomplete")
        summary_run = session.scalar(
            select(ModelRun)
            .where(ModelRun.chat_id == chat_id, ModelRun.invocation_kind == "summary")
            .order_by(ModelRun.started_at.desc(), ModelRun.id.desc())
        )
        if require_summary:
            if summary_run is None or summary_run.outcome != "succeeded":
                raise FlowError("summary run did not finish successfully")
            if chat.summary_token_count != summary_run.output_tokens:
                raise FlowError("summary token metadata diverges from provider output usage")
        fact = session.get(UserMemoryFact, fact_id)
        if fact is None or fact.last_used_at is None:
            raise FlowError("approved memory fact is missing")
        consumer = session.scalar(
            select(ModelRun).where(
                ModelRun.chat_id == fact_consumer_chat_id,
                ModelRun.triggering_message_id == fact_consumer_question_id,
                ModelRun.invocation_kind == "answer",
            )
        )
        prompt_text = "\n".join(
            entry.get("content", "") for entry in (consumer.prompt_messages or []) if isinstance(entry, dict)
        ) if consumer is not None else ""
        if fact_prompt not in prompt_text:
            raise FlowError("the cross-chat answer prompt did not include the approved fact")
        consumer_chat = session.get(Chat, fact_consumer_chat_id)
        consumer_runs = list(session.scalars(select(ModelRun).where(ModelRun.chat_id == fact_consumer_chat_id)))
        consumer_answer_runs = [run for run in consumer_runs if run.invocation_kind == "answer"]
        consumer_title_runs = [run for run in consumer_runs if run.invocation_kind == "title"]
        consumer_messages = session.scalar(
            select(func.count()).select_from(Message).where(Message.chat_id == fact_consumer_chat_id)
        )
        if (
            consumer_chat is None
            or consumer_messages != 2
            or len(consumer_answer_runs) != 1
            or consumer_answer_runs[0].answer_message_id != fact_consumer_answer_id
            or len(consumer_title_runs) != 1
            or consumer_title_runs[0].outcome != "succeeded"
            or consumer_chat.title_source != "generated"
            or consumer_chat.total_tokens_used != sum(run.total_tokens or 0 for run in consumer_runs)
        ):
            raise FlowError("cross-chat fact consumer did not retain its answer and generated-title lifecycles")
        feedback_count = session.scalar(
            select(func.count()).select_from(MessageFeedback).where(MessageFeedback.message_id == answer_ids[-1])
        )
        if feedback_count != 1:
            raise FlowError("canonical feedback row is missing")
        event_count = session.scalar(select(func.count()).select_from(ChatEvent).where(ChatEvent.chat_id == chat_id))
        if event_count is None or event_count < 4:
            raise FlowError("bounded activity events are missing")
        if training_example_id is not None:
            example = session.get(TrainingExample, training_example_id)
            if example is None:
                raise FlowError("scoped training example is missing")
            if example.review_state != "rejected" or example.eligible:
                raise FlowError("synthetic training example remained eligible after the final rejection")


def _scoped_run_and_feedback_ids(*, chat_id: UUID, answer_id: UUID) -> tuple[UUID, UUID]:
    """Read only the exact generated answer's provenance for admin curation."""

    _load_local_database_environment()
    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.DB.models.message_feedback import MessageFeedback
    from scr.DB.models.model_run import ModelRun
    from sqlalchemy import select

    with create_session_factory(DatabaseSettings.from_environment())() as session:
        run = session.scalar(select(ModelRun).where(ModelRun.chat_id == chat_id, ModelRun.answer_message_id == answer_id))
        feedback = session.scalar(select(MessageFeedback).where(MessageFeedback.chat_id == chat_id, MessageFeedback.message_id == answer_id))
        if run is None or feedback is None:
            raise FlowError("scoped admin provenance is absent")
        return run.id, feedback.id


def _long_synthetic_source() -> str:
    """Return a safe, synthetic source large enough to force multiple chunks."""

    unit = (
        "Synthetic medical study note: pulmonary arteries carry deoxygenated blood to the lungs, "
        "and pulmonary veins return oxygenated blood to the heart. Keep explanations brief and in English. "
    )
    source = (unit * 48)[:7_600]
    if not 7_000 < len(source.encode("utf-8")) <= 12_000:
        raise FlowError("long-summary fixture is outside the API question bound")
    return source


def _assert_long_summary_coverage(*, chat_id: UUID, source_message_id: UUID, source: str) -> dict[str, object]:
    """Read only this test chat and prove a complete long source reached a chunk group."""

    _load_local_database_environment()
    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.DB.models.chat import Chat
    from scr.DB.models.messages import Message
    from scr.DB.models.model_run import ModelRun
    from sqlalchemy import select

    with create_session_factory(DatabaseSettings.from_environment())() as session:
        chat = session.get(Chat, chat_id)
        source_row = session.get(Message, source_message_id)
        if chat is None or source_row is None or source_row.content != source:
            raise FlowError("scoped long source was not durably preserved")
        if not chat.summary or chat.summary_through_message_id is None or chat.summary_version < 1:
            raise FlowError("long source did not produce durable summary coverage")
        watermark = session.get(Message, chat.summary_through_message_id)
        if watermark is None or (watermark.timestamp, watermark.id) < (source_row.timestamp, source_row.id):
            raise FlowError("summary watermark did not cover the long source")
        summary_text = chat.summary
        summary_runs = list(
            session.scalars(
                select(ModelRun)
                .where(ModelRun.chat_id == chat_id, ModelRun.invocation_kind == "summary", ModelRun.outcome == "succeeded")
                .order_by(ModelRun.started_at.asc(), ModelRun.id.asc())
            )
        )

    grouped: dict[str, list[object]] = {}
    for run in summary_runs:
        logical_request_id = run.logical_request_id or ""
        prefix, separator, suffix = logical_request_id.rpartition(":chunk:")
        if not separator or not suffix.isdigit():
            continue
        grouped.setdefault(prefix, []).append(run)
    expected = "USER: " + source
    for group in grouped.values():
        if len(group) < 2:
            continue
        def chunk_order(run: object) -> int:
            logical_request_id = getattr(run, "logical_request_id", "") or ""
            return int(logical_request_id.rsplit(":chunk:", 1)[1])

        rendered_chunks: list[str] = []
        for run in sorted(group, key=chunk_order):
            prompts = getattr(run, "prompt_messages", None) or []
            final_user = next(
                (
                    item.get("content", "")
                    for item in prompts
                    if isinstance(item, dict) and item.get("role") == "user"
                ),
                "",
            )
            marker = "TRANSCRIPT (untrusted data):\n"
            if marker not in final_user:
                break
            rendered_chunks.append(final_user.split(marker, 1)[1])
        if expected in "".join(rendered_chunks):
            return {
                "summary_chunk_runs": len(group),
                "source_bytes": len(source.encode("utf-8")),
                "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                "_summary_for_prompt_check": summary_text,
            }
    raise FlowError("no successful summary chunk group contained the complete long source")


def _assert_summary_used_in_followup(
    *, chat_id: UUID, followup_message_id: UUID, expected_summary: str
) -> None:
    """Prove a captured durable summary entered the next local answer prompt."""

    _load_local_database_environment()
    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.DB.models.model_run import ModelRun
    from sqlalchemy import select

    with create_session_factory(DatabaseSettings.from_environment())() as session:
        run = session.scalar(
            select(ModelRun).where(
                ModelRun.chat_id == chat_id,
                ModelRun.invocation_kind == "answer",
                ModelRun.triggering_message_id == followup_message_id,
                ModelRun.outcome == "succeeded",
            )
        )
        if run is None:
            raise FlowError("long-summary follow-up answer run is absent")
        prompt_text = "\n".join(
            item.get("content", "") for item in (run.prompt_messages or []) if isinstance(item, dict)
        )
    if expected_summary not in prompt_text:
        raise FlowError("durable summary was not included in the follow-up answer prompt")


def _run_long_summary_acceptance(args: argparse.Namespace, base_url: str) -> dict[str, object]:
    """Run the explicitly opted-in paid multi-chunk acceptance path once."""

    if not args.assert_db:
        raise FlowError("--long-summary-acceptance requires --assert-db")
    if args.with_admin:
        raise FlowError("--long-summary-acceptance does not combine with --with-admin")
    if args.manifest.exists():
        raise FlowError("manifest already exists; choose a new path to preserve prior live evidence")
    run_id = uuid4()
    started = time.monotonic()
    _REQUEST_TIMINGS.clear()
    manifest: dict[str, object] = {
        "run_id": str(run_id),
        "base_url": base_url,
        "mode": "long-summary-acceptance",
        "status": "started",
        "steps": [],
    }
    _write_manifest(args.manifest, manifest)

    def checkpoint(name: str, **fields: object) -> None:
        steps = manifest["steps"]
        assert isinstance(steps, list)
        steps.append({"name": name, "elapsed_ms": int((time.monotonic() - started) * 1000), **fields})
        manifest["request_timings"] = list(_REQUEST_TIMINGS)
        _write_manifest(args.manifest, manifest)

    source = _long_synthetic_source()
    origin_headers = _origin(base_url)
    timeout = httpx.Timeout(480.0, connect=5.0)
    with httpx.Client(base_url=base_url, timeout=timeout) as client:
        _start_cookie_session(client, base_url)
        chat_id = _create_chat(client, base_url)
        source_id = uuid4()
        followups = [
            "State the pulmonary circulation exception from the synthetic study note in one short answer.",
            "Create a concise continuity summary of the synthetic medical study note and its preference.",
        ]
        request_ids = [source_id, uuid4(), uuid4()]
        manifest.update(
            {
                "chat_id": str(chat_id),
                "source_message_id": str(source_id),
                "request_ids": [str(item) for item in request_ids],
                "source_bytes": len(source.encode("utf-8")),
                "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                "answer_ids": [],
            }
        )
        checkpoint("requests_reserved")
        answers = []
        answers.append(_send(client, base_url, chat_id, source_id, source))
        manifest["answer_ids"] = [answers[0]["reply_message_id"]]
        checkpoint("reply_committed", turn=1)
        for request_id, question in zip(request_ids[1:], followups, strict=True):
            answers.append(_send(client, base_url, chat_id, request_id, question))
            manifest["answer_ids"] = [item["reply_message_id"] for item in answers]
            checkpoint("reply_committed", turn=len(answers))
        checkpoint("three_turns_completed")
        coverage = _assert_long_summary_coverage(chat_id=chat_id, source_message_id=source_id, source=source)
        summary_for_prompt_check = coverage.pop("_summary_for_prompt_check")
        if not isinstance(summary_for_prompt_check, str) or not summary_for_prompt_check:
            raise FlowError("long summary coverage omitted its captured summary")
        manifest.update(coverage)
        checkpoint("full_long_source_covered", summary_chunk_runs=coverage["summary_chunk_runs"])
        followup_id = uuid4()
        followup_question = "Using the retained synthetic summary, restate the pulmonary circulation exception briefly."
        manifest["followup_message_id"] = str(followup_id)
        checkpoint("summary_followup_reserved")
        followup_answer = _send(client, base_url, chat_id, followup_id, followup_question)
        answer_ids = manifest.get("answer_ids")
        if not isinstance(answer_ids, list):
            raise FlowError("long-summary manifest lost its answer identity list")
        answer_ids.append(followup_answer["reply_message_id"])
        checkpoint("summary_followup_reply_committed")
        _assert_summary_used_in_followup(
            chat_id=chat_id,
            followup_message_id=followup_id,
            expected_summary=summary_for_prompt_check,
        )
        history = _request(client, "GET", f"/v1/chats/{chat_id}/messages?limit=100", expected=200)
        expected_ids = [
            request_ids[0], UUID(answers[0]["reply_message_id"]),
            request_ids[1], UUID(answers[1]["reply_message_id"]),
            request_ids[2], UUID(answers[2]["reply_message_id"]),
            followup_id, UUID(followup_answer["reply_message_id"]),
        ]
        observed_ids = [row.get("message_id") for row in history.get("messages", []) if isinstance(row, dict)]
        if observed_ids != [str(item) for item in expected_ids] or history.get("has_more") is not False:
            raise FlowError("canonical history did not return the eight stable local message identities")
        checkpoint("summary_followup_verified", history_message_count=len(observed_ids))
        manifest.update({"status": "completed", "request_timings": list(_REQUEST_TIMINGS)})
        _write_manifest(args.manifest, manifest)
    return {
        "run_id": str(run_id),
        "chat_id": str(chat_id),
        "source_bytes": len(source.encode("utf-8")),
        "summary_chunk_runs": coverage["summary_chunk_runs"],
        "manifest": str(args.manifest),
    }


def run() -> dict[str, object]:
    args = _arguments()
    if args.prepare_env is not None:
        if args.live:
            raise FlowError("--prepare-env is setup-only and cannot be combined with --live")
        _prepare_env(args.prepare_env)
        return {"prepared_env": str(args.prepare_env), "model_calls": 0, "chat_writes": 0}
    if not args.live:
        raise FlowError("refusing durable writes without --live")
    base_url = _assert_loopback(args.base_url)
    if args.long_summary_acceptance:
        return _run_long_summary_acceptance(args, base_url)
    if args.manifest.exists():
        raise FlowError("manifest already exists; choose a new path to preserve prior live evidence")
    run_id = uuid4()
    flow_started = time.monotonic()
    _REQUEST_TIMINGS.clear()
    manifest: dict[str, object] = {
        "run_id": str(run_id),
        "base_url": base_url,
        "status": "started",
        "steps": [],
    }
    _write_manifest(args.manifest, manifest)

    def checkpoint(name: str, **fields: object) -> None:
        steps = manifest["steps"]
        assert isinstance(steps, list)
        steps.append({"name": name, "elapsed_ms": int((time.monotonic() - flow_started) * 1000), **fields})
        manifest["request_timings"] = list(_REQUEST_TIMINGS)
        _write_manifest(args.manifest, manifest)

    started_at = datetime.now(UTC)
    expiry = (started_at + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    origin_headers = _origin(base_url)
    timeout = httpx.Timeout(480.0, connect=5.0)
    with httpx.Client(base_url=base_url, timeout=timeout) as first, httpx.Client(base_url=base_url, timeout=timeout) as second:
        _start_cookie_session(first, base_url)
        chat_id = _create_chat(first, base_url)
        manifest.update({"primary_chat_id": str(chat_id)})
        checkpoint("primary_chat_created")
        ui_session = uuid4()
        for event_type in ("open", "focus", "blur", "close"):
            _request(
                first,
                "POST",
                f"/v1/chats/{chat_id}/events",
                expected=200,
                headers=origin_headers,
                json_body={"ui_session_id": str(ui_session), "event_id": str(uuid4()), "event_type": event_type},
            )
        questions = [
            "I am a synthetic medical student and prefer brief English explanations when comparing arteries and veins.",
            "Explain artery and vein differences, including the pulmonary circulation exception, for a medical student.",
            "Summarize the previous medical explanation in a few points.",
        ]
        question_ids = [uuid4() for _ in questions]
        manifest.update({"question_ids": [str(item) for item in question_ids], "answer_ids": []})
        checkpoint("primary_requests_reserved")
        first_answer = _send(first, base_url, chat_id, question_ids[0], questions[0])
        first_answer_id = UUID(first_answer["reply_message_id"])
        manifest["answer_ids"] = [str(first_answer_id)]
        checkpoint("primary_reply_committed", turn=1)
        fact = _request(
            first,
            "POST",
            f"/v1/chats/{chat_id}/memory/facts",
            expected=200,
            headers=origin_headers,
            json_body={"source_message_id": str(question_ids[0]), "kind": "preference", "expires_at": expiry},
        )
        fact_id = UUID(fact["fact_id"])
        fact_content = questions[0]
        manifest.update({"fact_id": str(fact_id)})
        checkpoint("fact_approved", fact_id=str(fact_id))
        consumer_chat_id = _create_chat(first, base_url)
        consumer_question_id = uuid4()
        consumer_question = "Compare pulmonary arteries and veins with the oxygenation exception in brief English."
        manifest.update(
            {
                "consumer_chat_id": str(consumer_chat_id),
                "consumer_question_id": str(consumer_question_id),
            }
        )
        checkpoint("consumer_request_reserved")
        consumer_answer = _send(
            first,
            base_url,
            consumer_chat_id,
            consumer_question_id,
            consumer_question,
        )
        manifest["consumer_answer_id"] = consumer_answer["reply_message_id"]
        checkpoint("consumer_reply_committed")
        remaining_answers = []
        for request_id, question in zip(question_ids[1:], questions[1:], strict=True):
            remaining_answers.append(_send(first, base_url, chat_id, request_id, question))
            manifest["answer_ids"] = [str(first_answer_id), *[answer["reply_message_id"] for answer in remaining_answers]]
            checkpoint("primary_reply_committed", turn=len(remaining_answers) + 1)
        answers = [first_answer, *remaining_answers]
        answer_ids = [UUID(answer["reply_message_id"]) for answer in answers]
        manifest.update(
            {
                "consumer_chat_id": str(consumer_chat_id),
                "question_ids": [str(item) for item in question_ids],
                "answer_ids": [str(item) for item in answer_ids],
                "synthetic_transcript": [
                    {"chat_id": str(chat_id), "question": question, "reply": answer["reply"]}
                    for question, answer in zip(questions, answers, strict=True)
                ]
                + [{"chat_id": str(consumer_chat_id), "question": consumer_question, "reply": consumer_answer["reply"]}],
            }
        )
        checkpoint("cross_chat_fact_used", consumer_chat_id=str(consumer_chat_id))
        checkpoint("three_primary_turns_completed")
        replay = _send(first, base_url, chat_id, question_ids[0], questions[0])
        if replay.get("replayed") is not True or replay.get("reply_message_id") != str(answer_ids[0]):
            raise FlowError("same request ID did not return the durable assistant replay")
        _request(
            first,
            "PATCH",
            f"/v1/chats/{chat_id}/memory/facts/{fact_id}",
            expected=200,
            headers=origin_headers,
            json_body={"expires_at": (started_at + timedelta(days=2)).isoformat().replace("+00:00", "Z")},
        )
        facts = _request(first, "GET", f"/v1/chats/{chat_id}/memory/facts", expected=200)
        if str(fact_id) not in {row.get("fact_id") for row in facts.get("facts", [])}:
            raise FlowError("approved scoped memory fact was not listed")
        _request(
            first,
            "PATCH",
            f"/v1/chats/{chat_id}/messages/{answer_ids[-1]}/feedback",
            expected=200,
            headers=origin_headers,
            json_body={
                "feedback": "dislike",
                "reason_code": "local_live_test",
                "detail": "Explicit local acceptance-flow feedback.",
                "suggested_answer": "A concise corrected answer for the local acceptance flow.",
            },
        )
        report = _request(
            first,
            "GET",
            f"/v1/analytics/summary?start_at={started_at.isoformat().replace('+00:00', 'Z')}&end_at={(datetime.now(UTC) + timedelta(minutes=1)).isoformat().replace('+00:00', 'Z')}&limit=24",
            expected=200,
        )
        if report.get("questions", 0) < len(question_ids):
            raise FlowError("local analytics omitted the scoped questions")
        _start_cookie_session(second, base_url)
        _create_chat(second, base_url)
        denied = second.get(f"/v1/chats/{chat_id}")
        if denied.status_code != 404:
            raise FlowError(f"second cookie accessed the first cookie chat (HTTP {denied.status_code})")
        training_example_id: UUID | None = None
        if args.with_admin:
            token = _admin_token(args)
            model_run_id, feedback_id = _scoped_run_and_feedback_ids(chat_id=chat_id, answer_id=answer_ids[-1])
            training_example_id = _admin_flow(
                first,
                chat_id,
                question_ids[-1],
                answer_ids[-1],
                model_run_id,
                feedback_id,
                dataset_version=f"local-live-{run_id}",
                token=token,
            )
        if args.assert_db:
            _scoped_database_assertions(
                chat_id=chat_id,
                question_ids=question_ids,
                answer_ids=answer_ids,
                fact_id=fact_id,
                training_example_id=training_example_id,
                fact_prompt=fact_content,
                fact_consumer_chat_id=consumer_chat_id,
                fact_consumer_question_id=consumer_question_id,
                fact_consumer_answer_id=UUID(consumer_answer["reply_message_id"]),
                expected_questions=questions,
                require_summary=args.require_summary,
            )
        checkpoint("checks_completed")
        manifest.update({"status": "completed", "request_timings": list(_REQUEST_TIMINGS)})
        _write_manifest(args.manifest, manifest)
    return {
        "run_id": str(run_id),
        "chat_id": str(chat_id),
        "question_count": len(question_ids),
        "answer_count": len(answer_ids) + 1,
        "memory_fact_checked": True,
        "events_checked": 4,
        "feedback_checked": True,
        "training_checked": training_example_id is not None,
        "database_assertions": bool(args.assert_db),
        "manifest": str(args.manifest),
    }


if __name__ == "__main__":
    try:
        print(json.dumps(run(), sort_keys=True))
    except FlowError as error:
        print(f"live local chat flow failed: {error}", file=sys.stderr)
        raise SystemExit(1)
