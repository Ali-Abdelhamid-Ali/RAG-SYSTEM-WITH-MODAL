"""The simulation scenario: wake, ask every question as the student, then always tear down.

``run_simulation`` is the only path that can wake Modal or spend ledger units,
and it reaches that path only after ``guard.preflight`` passed and an exclusive
run lock (``.cache/student-simulation/.run.lock``) was taken, so two runs never
share the ledger deltas or stop Modal under each other.  From that moment a
``try/finally`` (plus a SIGTERM handler that raises) guarantees ``teardown``,
during which SIGINT and SIGTERM are ignored.  The teardown stops Modal FIRST:
the live app is stopped by its fixed name, the harness waits for zero
containers, and ``tools/check_modal_runtime_cost.py`` must then answer exit 0.
Only then are the memory facts this run created deleted, every opened
conversation given a ``close`` event and every answer job still running polled
until it settles (bounded), so the final ledger snapshot is taken after them;
a job still running then makes the cost receipt ``provisional``.  Each step is its own guarded unit, so no
failure or interrupt in one can skip the stop or the check.  Exit 2 from that
tool is *not* an all-clear -- a container may be billing -- so the run exits 4.

Every request is signed exactly as the bridge signs it, with the bridge-side
keyrings and the purpose of the route family.  The question text leaves this
process only on the bench probe's stdin.  Answers, titles and memory-fact
contents are parsed for identifiers and counts and dropped on the spot; the
reports are written through ``reports.write_text_free_json`` only.  One thing
derived from a title is kept: each displayed citation's title is reduced to
``reports.title_digest`` (SHA-256 of the whitespace-, case- and NFC-normalised
title) and reported as ``displayed_title_sha256``, so the answer evaluator can
match expected sources without any title text.  The digest is unsalted: a short
title can be recovered by a dictionary guess, which is acceptable only because
the simulation is synthetic-only (see ``reports.title_digest``).
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Mapping
from uuid import uuid4, uuid5

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from scr.gpu_modal.account_names import LIVE_APP
from scr.integrations.model_gateway_readiness import classify_readiness_response
from scr.integrations.raven_job_contract import deterministic_reply_id
from scr.integrations.raven_persistence import RAVEN_PERSISTENCE_NAMESPACE
from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose, sign_service_request
from tools.check_modal_runtime_cost import EXIT_OK, EXIT_WARN, ModalLookupError, collect
from tools.student_simulation import gateway_probe
from tools.student_simulation.guard import (
    API_BASE_URL,
    DOCKER_TIMEOUT_SECONDS,
    HTTP_TIMEOUT_SECONDS,
    QUIESCENCE_MAX_SECONDS,
    REFUSAL_CODES,
    REPO_ROOT,
    SERVICE_AUTHORITY,
    SITE,
    WARNING_CODES,
    Deps,
    PreflightOptions,
    PreflightRefused,
    PreflightResult,
    ProbeFailed,
    cost_micro_usd,
    preflight,
    probe_source,
    question_budget_seconds,
    require_opt_in,
    run_bench_probe,
    run_ledger_probe,
    tool_sources_sha256,
    window_remaining_seconds,
)
from tools.student_simulation.questions import Conversation, Question, question_fragments
from tools.student_simulation.reports import (
    QuestionObservation,
    REPLY_TEXT_CONTRACT,
    ReportDirectoryRefused,
    ReportNotTextFree,
    build_cost_receipt,
    build_latency_report,
    build_quality_report,
    build_run_manifest,
    modal_estimate,
    parse_stage_metrics,
    prepare_report_base,
    question_quality,
    report_base,
    resolve_report_directory,
    title_digest,
    write_text_free_json,
)
from tools.student_simulation.stream import StreamWorker, connect_factory

EXIT_OK_RUN = 0
EXIT_REFUSED = 2
EXIT_STAGE_FAILED = 3
EXIT_TEARDOWN_UNCONFIRMED = 4

MODAL_STOP_ARGV = ("app", "stop", LIVE_APP, "--yes")
MANUAL_STOP_COMMAND = f".venv/bin/modal app stop {LIVE_APP} --yes"
CHECK_TOOL_EXIT_TWO = "exit 2 is not an all-clear: a container may be billing now"

WAKE_POLL_SECONDS = 15
JOB_VISIBLE_POLL_SECONDS = 0.5
JOB_VISIBLE_TIMEOUT_SECONDS = 30
STATUS_POLL_SECONDS = 2
QUIESCENCE_POLL_SECONDS = 2
QUIESCENCE_STABLE_SECONDS = 10
ZERO_CONTAINER_POLL_SECONDS = 10
ZERO_CONTAINER_TIMEOUT_SECONDS = 180
#: How long the teardown polls answer jobs that were still running, before the final ledger snapshot.
OUTSTANDING_SETTLE_SECONDS = 60
#: Every terminal *public* job state ``/v1/raven/jobs/status`` reports
#: (``raven_metadata_service._public_job_state``): ``stale`` is a failed job
#: whose source changed (``failure_kind == "stale_source"``).  Pinned against
#: that function by ``test_driver.py``.
TERMINAL_JOB_STATES = frozenset({"delivered", "failed", "cancelled", "stale"})
FAILED_HANDOFF_STATES = frozenset({"failed", "refused"})
RUN_LOCK_NAME = ".run.lock"

STAGE_NAMES = frozenset({
    "preflight", "wake", "ledger_before", "send", "job_visible", "stream", "open", "job_status", "reply",
    "terminal", "citations", "relevance", "feedback", "memory", "quiescence", "logs", "history", "question",
    "scenario", "memory_cleanup", "close_events", "outstanding_jobs", "ledger_final", "modal_stop", "zero_containers",
    "check_tool", "reports",
})
STAGE_CODES = frozenset({
    "bench_output_invalid", "bench_failed", "handoff", "no_job_id", "no_thread", "no_reply", "http_error",
    "unexpected_response", "question_timeout", "job_failed", "job_cancelled", "job_uncertain", "job_stale",
    "jobs_outstanding",
    "gateway_circuit_open", "wake_timeout", "probe_failed", "stream_error", "stream_exhausted",
    "history_mismatch", "interrupted", "unexpected_error", "stop_failed", "containers_remain",
    "modal_runtime_warning", "modal_cannot_look", "report_not_text_free", "skipped_no_thread",
    "ledger_unavailable", "wake_unverified", "window_exhausted",
}) | {f"http_{code}" for code in range(400, 600)}


class StageFailed(Exception):
    """One stage of one question (or of the run) failed with a closed code."""

    def __init__(self, code: str) -> None:
        if code not in STAGE_CODES:
            code = "unexpected_error"
        self.code = code
        super().__init__(code)


class SimulationInterrupted(BaseException):
    """Raised by the SIGTERM handler so ``finally`` still tears down."""


@dataclass(frozen=True)
class RunOptions:
    preflight: PreflightOptions
    prewake: bool = True
    report_dir: str | None = None
    strict_quality: bool = False


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class BenchAsk(_Closed):
    sent_at_utc: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
    client_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    source_message_id: str = Field(pattern=r"^[A-Za-z0-9._@:-]{1,140}$")


class BotReply(_Closed):
    name: str | None = Field(pattern=r"^[A-Za-z0-9._@:-]{1,140}$")
    creation_utc: str | None
    chars: int = Field(ge=0)
    arabic_letters: int = Field(ge=0)
    latin_letters: int = Field(ge=0)
    cite_markers_total: int = Field(ge=0)
    cite_labels: list[int]
    # Optional for older probes: absent evidence never means an empty answer.
    reply_text_contract: str | None = Field(default=None, max_length=64, repr=False)
    reply_text_complete: bool = False
    reply_text_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reply_text_utf8_bytes: int | None = Field(default=None, ge=0)


class BenchStatus(_Closed):
    handoff_state: str | None = Field(pattern=r"^[A-Za-z0-9._@:-]{1,140}$")
    job_id: str | None = Field(pattern=r"^[A-Za-z0-9._@:-]{1,140}$")
    attempts: int | None
    thread: str | None = Field(pattern=r"^[A-Za-z0-9._@:-]{1,140}$")
    bot_replies: list[BotReply] = Field(max_length=64)


class GatewayReadiness(_Closed):
    status_code: int
    verified: bool
    pools: dict[str, dict[str, str]]


def chat_id_for_thread(thread: str) -> str:
    """The API's stable chat id for a Raven conversation channel (``chat_id_for_channel``)."""

    return str(uuid5(RAVEN_PERSISTENCE_NAMESPACE, json.dumps(["raven-chat-v1", SITE, thread], ensure_ascii=False, separators=(",", ":"))))


class SignedApi:
    """Bridge-signed calls to the isolated API through its published loopback port."""

    def __init__(self, settings: ServiceAuthSettings, transport: httpx.BaseTransport | None) -> None:
        self._settings = settings
        # ``trust_env=False``: an HTTP(S)_PROXY/ALL_PROXY in the environment must
        # never carry bridge-signed requests (and the replies they return) off
        # the host; the relay stream sets ``proxy=None`` for the same reason.
        self._client = httpx.Client(transport=transport, timeout=float(HTTP_TIMEOUT_SECONDS), trust_env=False)

    def call(
        self,
        method: str,
        path: str,
        *,
        purpose: ServicePurpose,
        owner: str,
        channel: str,
        payload: Mapping[str, Any] | None = None,
        query: str = "",
    ) -> httpx.Response:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        url = f"{API_BASE_URL}{path}" + (f"?{query}" if query else "")
        headers = sign_service_request(
            settings=self._settings,
            purpose=purpose,
            site=SITE,
            method=method,
            transport_url=url,
            body=body,
            owner_user_id=owner,
            channel_id=channel,
            effective_authority=SERVICE_AUTHORITY,
        )
        return self._client.request(method, url, content=body, headers=headers)

    def json(self, response: httpx.Response, *expected: int) -> Any:
        if response.status_code not in (expected or (200,)):
            raise StageFailed(f"http_{response.status_code}" if 400 <= response.status_code < 600 else "http_error")
        try:
            return response.json()
        except ValueError:
            raise StageFailed("unexpected_response") from None

    def close(self) -> None:
        self._client.close()


@dataclass
class RunState:
    run_id: str
    started_at: datetime
    ui_session_id: str = field(default_factory=lambda: str(uuid4()))
    opened: list[tuple[str, str]] = field(default_factory=list)
    facts: list[tuple[str, str, str]] = field(default_factory=list)
    observations: list[QuestionObservation] = field(default_factory=list)
    conversations: list[dict[str, Any]] = field(default_factory=list)
    stages: list[dict[str, Any]] = field(default_factory=list)
    wake_requested_at: datetime | None = None
    ready_at: datetime | None = None
    #: ``False`` only when the live app was seen at zero containers before the
    #: run; ``True`` when it was already warm; ``None`` when Modal could not be read.
    warm_at_start: bool | None = None
    cold_start_seconds: float | None = None
    container_started_at: datetime | None = None
    first_send_at: datetime | None = None
    ledger_initial: dict[str, Any] | None = None

    def stage(self, name: str, status: str, code: str | None = None) -> None:
        self.stages.append({"name": name, "status": status, "code": code})


@dataclass
class TeardownResult:
    memory_cleanup: str = "not_needed"
    close_events: int = 0
    final_ledger: dict[str, Any] | None = None
    modal_stop_exit: int | None = None
    zero_containers_at: datetime | None = None
    check_tool_exit: int | None = None
    check_tool_no_stray: bool | None = None
    #: Answer jobs not yet terminal at the final ledger snapshot; ``None`` when not determined.
    outstanding_jobs: int | None = None
    interrupted: bool = False
    manual_stop_printed: bool = False

    @property
    def confirmed(self) -> bool:
        return (
            self.modal_stop_exit == 0
            and self.zero_containers_at is not None
            and self.check_tool_exit == EXIT_OK
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "memory_cleanup": self.memory_cleanup,
            "close_events": self.close_events,
            "modal_stop_exit": self.modal_stop_exit,
            "zero_containers_at": _iso(self.zero_containers_at),
            "check_tool_exit": self.check_tool_exit,
            "check_tool_no_stray": self.check_tool_no_stray,
            "outstanding_jobs": self.outstanding_jobs,
            "interrupted": self.interrupted,
            "confirmed": self.confirmed,
        }


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Small I/O steps
# ---------------------------------------------------------------------------


def _snapshot(deps: Deps, dispatcher: str) -> dict[str, Any] | None:
    try:
        return run_ledger_probe(deps, dispatcher, "snapshot")
    except ProbeFailed:
        return None


def _bench_status(deps: Deps, source_message_id: str) -> BenchStatus:
    try:
        payload = run_bench_probe(deps, "status", {"site": SITE, "source_message_id": source_message_id})
        return BenchStatus.model_validate(payload)
    except ProbeFailed:
        raise StageFailed("bench_failed") from None
    except ValidationError:
        # The value is never printed: an extra key could be reply text.
        raise StageFailed("bench_output_invalid") from None


def _live_container_count(deps: Deps) -> int | None:
    """Read-only: the live app's containers right now, or ``None`` when Modal could not be read."""

    try:
        _apps, containers = collect(deps.modal_runner)
    except ModalLookupError:
        return None
    return sum(1 for row in containers if row.app_name == LIVE_APP)


def _verified_ready(readiness: GatewayReadiness) -> bool:
    """A 200 counts only when the gateway really probed Modal and every pool answered ``ready``.

    ``classify_readiness_response`` calls every 200 ``ready``, including the
    gateway's ``unverified`` answer from breaker state alone (probing not
    permitted): that 200 never contacted Modal, so it proves no wake.
    """

    return (
        readiness.status_code == 200
        and readiness.verified is True
        and bool(readiness.pools)
        and all(pool.get("upstream") == "ready" for pool in readiness.pools.values())
    )


def prewake(state: RunState, deps: Deps, gateway: str, wake_timeout: int) -> None:
    """Wake the scale-to-zero app through the gateway's own ``/readyz?probe=upstream``.

    The cold start is recorded only when the app was seen at zero containers
    before the wake (``state.warm_at_start is False``); otherwise the elapsed
    time is not a cold start and stays ``None``.
    """

    state.wake_requested_at = deps.utcnow()
    start = deps.monotonic()
    source = probe_source(gateway_probe)
    while True:
        result = deps.docker(["exec", "-i", gateway, "python", "-c", source], None, DOCKER_TIMEOUT_SECONDS)
        verdict = "unknown"
        try:
            lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
            readiness = GatewayReadiness.model_validate(json.loads(lines[-1])) if result.returncode == 0 and lines else None
        except (ValueError, ValidationError):
            readiness = None
        if readiness is not None and readiness.status_code:
            verdict = classify_readiness_response(readiness.status_code, {"pools": readiness.pools})
        if verdict == "ready":
            if not _verified_ready(readiness):
                raise StageFailed("wake_unverified")
            state.ready_at = deps.utcnow()
            elapsed = round(deps.monotonic() - start, 3)
            state.cold_start_seconds = elapsed if state.warm_at_start is False else None
            break
        if verdict == "unavailable":
            raise StageFailed("gateway_circuit_open")
        if deps.monotonic() - start >= wake_timeout:
            raise StageFailed("wake_timeout")
        deps.sleep(WAKE_POLL_SECONDS)
    try:
        _apps, containers = collect(deps.modal_runner)
    except ModalLookupError:
        return
    started = [row.started_at for row in containers if row.app_name == LIVE_APP and row.started_at is not None]
    state.container_started_at = min(started) if started else None


def _quiesce(deps: Deps, dispatcher: str) -> dict[str, Any] | None:
    """Wait until the ledger stops moving (title/summary land after delivery)."""

    last = _snapshot(deps, dispatcher)
    start = stable_since = deps.monotonic()
    while deps.monotonic() - start < QUIESCENCE_MAX_SECONDS:
        if deps.monotonic() - stable_since >= QUIESCENCE_STABLE_SECONDS:
            return last
        deps.sleep(QUIESCENCE_POLL_SECONDS)
        current = _snapshot(deps, dispatcher)
        if current != last:
            last, stable_since = current, deps.monotonic()
    return last


def _dispatcher_metrics(deps: Deps, dispatcher: str, since: datetime, job_id: str):
    stamp = (since - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = deps.docker(["logs", "--since", stamp, dispatcher], None, DOCKER_TIMEOUT_SECONDS)
    if result.returncode != 0:
        return None
    return parse_stage_metrics((result.stdout or "").splitlines(), job_id)


# ---------------------------------------------------------------------------
# One question
# ---------------------------------------------------------------------------


def expected_reply_name(thread: str, source_message_id: str) -> str:
    """The Raven message name the bridge gives this question's reply (or its failure notice).

    ``deterministic_reply_id`` is the id the dispatcher sends in the delivery
    callback, and the bridge inserts the reply under exactly that name.
    """

    return str(deterministic_reply_id(SITE, thread, source_message_id))


def _pick_reply(status: BenchStatus, expected: str, streamed: str | None) -> BotReply | None:
    """This question's own reply, matched by name -- never "the oldest unknown bot reply".

    A late reply to an earlier question (or its failure notice, delivered up to
    an hour later) sits in the same thread; falling back to it would attribute
    feedback and quality to the wrong answer, so no match is no reply.
    """

    for wanted in (expected, streamed):
        if wanted is None:
            continue
        for reply in status.bot_replies:
            if reply.name == wanted:
                return reply
    return None


def _record_reply_text(observation: QuestionObservation, reply: BotReply) -> None:
    """Attach optional evidence only to the selected, observed reply ID.

    This does not change the simulation's best-effort success policy. A trace
    verifier must separately require complete evidence and compare both the
    reply ID and digest with the actual exported final answer.
    """

    observation.reply_text_contract = None
    observation.reply_text_complete = False
    observation.reply_text_sha256 = None
    observation.reply_text_utf8_bytes = None
    if not reply.name or reply.name != observation.reply_message_id or reply.reply_text_contract != REPLY_TEXT_CONTRACT:
        return
    observation.reply_text_contract = REPLY_TEXT_CONTRACT
    digest = reply.reply_text_sha256
    length = reply.reply_text_utf8_bytes
    if (
        reply.reply_text_complete is not True
        or not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
        or type(length) is not int or length < 0
    ):
        return
    observation.reply_text_complete = True
    observation.reply_text_sha256 = digest
    observation.reply_text_utf8_bytes = length


def _ask_question(
    *,
    deps: Deps,
    pre: PreflightResult,
    api: SignedApi,
    state: RunState,
    question: Question,
    observation: QuestionObservation,
    thread: str | None,
    question_timeout: int,
) -> str | None:
    """Ask one question; record into ``observation``.  Returns the conversation thread."""

    owner = pre.loaded.file.student.owner_user_id
    parent = pre.loaded.file.student.parent_channel_id
    dispatcher = pre.containers["dispatcher"]
    first = thread is None

    observation.ledger_before = _snapshot(deps, dispatcher)
    observation.stage("ledger_before", "ok" if observation.ledger_before is not None else "failed",
                      None if observation.ledger_before is not None else "ledger_unavailable")

    sent_wall = deps.utcnow()
    observation.t_send = deps.monotonic()
    if state.first_send_at is None:
        state.first_send_at = sent_wall
    try:
        sent = BenchAsk.model_validate(run_bench_probe(deps, "ask", {
            "site": SITE,
            "owner_user_id": owner,
            "channel_id": parent if first else thread,
            "selection_channel_id": parent,
            "question": question.text,
        }))
    except ProbeFailed:
        raise StageFailed("bench_failed") from None
    except ValidationError:
        raise StageFailed("bench_output_invalid") from None
    observation.source_message_id = sent.source_message_id
    observation.stage("send", "ok")

    # The job id (and, for a first question, the new AI thread) appears once
    # the bridge's after-commit handoff has run.
    status = None
    deadline = observation.t_send + JOB_VISIBLE_TIMEOUT_SECONDS
    while True:
        status = _bench_status(deps, sent.source_message_id)
        if status.handoff_state in FAILED_HANDOFF_STATES:
            raise StageFailed("handoff")
        if status.job_id is not None and status.thread is not None:
            break
        if deps.monotonic() >= deadline:
            raise StageFailed("no_job_id" if status.job_id is None else "no_thread")
        deps.sleep(JOB_VISIBLE_POLL_SECONDS)
    observation.t_job_visible = deps.monotonic()
    observation.job_id = status.job_id
    thread = status.thread
    observation.thread_id = thread
    observation.stage("job_visible", "ok")
    chat_id = chat_id_for_thread(thread)

    worker = StreamWorker(
        status.job_id, open_connection=connect_factory(pre.stream_settings, deps.stream_connector), clock=deps.monotonic,
    ).start()
    try:
        if first:
            opened = api.json(api.call(
                "POST", f"/v1/chats/{chat_id}/events", purpose=ServicePurpose.CHAT_METADATA, owner=owner, channel=thread,
                payload={"ui_session_id": state.ui_session_id, "event_id": str(uuid4()), "event_type": "open"},
            ))
            if opened != {"status": "recorded"}:
                raise StageFailed("unexpected_response")
            state.opened.append((chat_id, thread))
            observation.stage("open", "ok")

        status_body = {"owner_user_id": owner, "channel_id": thread,
                       "question_message_id": sent.source_message_id, "source_revision": 0}
        job_deadline = observation.t_send + question_timeout
        terminal = None
        while True:
            job = api.json(api.call("POST", "/v1/raven/jobs/status", purpose=ServicePurpose.JOBS,
                                    owner=owner, channel=thread, payload=status_body))
            job_status = job.get("status") if isinstance(job, dict) else None
            observation.job_status = job_status if isinstance(job_status, str) and len(job_status) <= 32 else None
            if observation.job_status in TERMINAL_JOB_STATES:
                observation.t_delivered_poll = deps.monotonic()
                terminal = job.get("terminal") if isinstance(job.get("terminal"), dict) else None
                break
            if deps.monotonic() >= job_deadline:
                raise StageFailed("job_uncertain" if observation.job_status == "uncertain" else "question_timeout")
            deps.sleep(STATUS_POLL_SECONDS)
        if terminal is not None:
            observation.outcome = terminal.get("outcome")
            observation.finish_reason = terminal.get("finish_reason")
            observation.fallback_status = terminal.get("fallback_status")
        observation.stage("job_status", "ok" if observation.job_status == "delivered" else "failed",
                          None if observation.job_status == "delivered" else f"job_{observation.job_status}")
    finally:
        timeline = worker.finish()
    _fold_stream(observation, timeline, worker.error_type)

    final = _bench_status(deps, sent.source_message_id)
    reply = _pick_reply(final, expected_reply_name(thread, sent.source_message_id),
                        timeline.reply_message_id if timeline else None)
    if reply is None:
        if observation.job_status == "delivered":
            raise StageFailed("no_reply")
        return thread
    observation.reply_message_id = reply.name
    _record_reply_text(observation, reply)
    observation.answer_chars = reply.chars
    observation.arabic_letters = reply.arabic_letters
    observation.latin_letters = reply.latin_letters
    observation.cite_markers_total = reply.cite_markers_total
    observation.cited_labels = sorted(set(reply.cite_labels))
    observation.stage("reply", "ok")

    # The reply-scoped routes (terminal, citations, relevance, feedback and the
    # memory fact) describe a delivered answer.  A failed job's reply is its
    # closed failure notice (CLAUDE.md §5.14): it is counted as this question's
    # reply above, but feedback or a memory fact on it would be attributed to an
    # answer that does not exist.
    if observation.job_status == "delivered":
        reply_body = {"owner_user_id": owner, "channel_id": thread, "reply_message_id": reply.name}
        terminal_reply = api.json(api.call("POST", "/v1/raven/jobs/terminal/reply", purpose=ServicePurpose.JOBS,
                                           owner=owner, channel=thread, payload=reply_body))
        if isinstance(terminal_reply, dict) and isinstance(terminal_reply.get("terminal"), dict):
            observation.outcome = terminal_reply["terminal"].get("outcome")
            observation.finish_reason = terminal_reply["terminal"].get("finish_reason")
            observation.fallback_status = terminal_reply["terminal"].get("fallback_status")
        observation.stage("terminal", "ok")

        citations = api.json(api.call("POST", "/v1/raven/jobs/citations/reply", purpose=ServicePurpose.JOBS,
                                      owner=owner, channel=thread, payload=reply_body))
        items = citations.get("citations") if isinstance(citations, dict) else None
        state_value = citations.get("state") if isinstance(citations, dict) else None
        observation.citations_state = state_value if isinstance(state_value, str) and len(state_value) <= 32 else None
        if isinstance(items, list):
            # ``title`` is dropped here: only label, scope, rank and the title's
            # SHA-256 digest (``reports.title_digest``) are kept.  The digests are
            # parallel to the labels: an item without a string title keeps its
            # place as ``None``, so ``question_quality`` can pair them.
            observation.displayed_labels = [str(item.get("label")) for item in items if isinstance(item, dict)]
            observation.displayed_title_sha256 = [
                title_digest(item["title"]) if isinstance(item.get("title"), str) else None
                for item in items if isinstance(item, dict)
            ]
            observation.citation_scopes = [str(item.get("scope")) for item in items if isinstance(item, dict)]
            observation.citation_ranks = [item.get("rank") for item in items
                                          if isinstance(item, dict) and type(item.get("rank")) is int]
        del items, citations
        observation.stage("citations", "ok")

        relevance = api.json(api.call("POST", "/v1/raven/jobs/relevance/reply", purpose=ServicePurpose.JOBS,
                                      owner=owner, channel=thread, payload=reply_body))
        sources = relevance.get("sources") if isinstance(relevance, dict) else None
        if isinstance(sources, list):
            observation.reranker_relevance = {
                str(item["label"]): float(item["reranker_relevance"])
                for item in sources
                if isinstance(item, dict) and isinstance(item.get("label"), str)
                and isinstance(item.get("reranker_relevance"), (int, float))
            }
        observation.stage("relevance", "ok")

        if question.feedback is not None:
            payload: dict[str, Any] = {"feedback": question.feedback}
            if question.reason_code is not None:
                payload["reason_code"] = question.reason_code
            result = api.json(api.call("PATCH", f"/v1/chats/{chat_id}/messages/{reply.name}/feedback",
                                       purpose=ServicePurpose.CHAT_METADATA, owner=owner, channel=thread, payload=payload))
            observation.feedback_status = "updated" if result == {"status": "updated"} else "failed"
            observation.stage("feedback", "ok" if observation.feedback_status == "updated" else "failed",
                              None if observation.feedback_status == "updated" else "unexpected_response")

        if question.approve_memory:
            expires = (deps.utcnow() + timedelta(days=1)).replace(microsecond=0)
            created = api.json(api.call(
                "POST", f"/v1/chats/{chat_id}/memory/facts", purpose=ServicePurpose.CHAT_METADATA, owner=owner,
                channel=thread, payload={"source": "native", "native_source_message_id": sent.source_message_id,
                                         "kind": "preference", "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ")},
            ))
            # The response carries ``content`` (the question).  Only ``fact_id`` is kept.
            fact_id = created.get("fact_id") if isinstance(created, dict) else None
            del created
            if not isinstance(fact_id, str) or len(fact_id) > 64:
                raise StageFailed("unexpected_response")
            state.facts.append((chat_id, thread, fact_id))
            listed = api.json(api.call("GET", f"/v1/chats/{chat_id}/memory/facts", purpose=ServicePurpose.CHAT_METADATA,
                                       owner=owner, channel=thread))
            ids = _fact_ids(listed) or set()
            del listed
            observation.memory_fact_id = fact_id
            observation.memory_status = "listed" if fact_id in ids else "not_listed"
            observation.stage("memory", "ok" if fact_id in ids else "failed", None if fact_id in ids else "unexpected_response")

    observation.ledger_after = _quiesce(deps, dispatcher)
    observation.stage("quiescence", "ok" if observation.ledger_after is not None else "failed",
                      None if observation.ledger_after is not None else "ledger_unavailable")
    observation.log_metrics = _dispatcher_metrics(deps, dispatcher, sent_wall, status.job_id)
    observation.stage("logs", "ok" if observation.log_metrics is not None else "failed",
                      None if observation.log_metrics is not None else "probe_failed")
    return thread


def _may_still_spend(observation: QuestionObservation) -> bool:
    """A sent question whose answer job was not seen terminal (a refused handoff created no job)."""

    return (
        observation.source_message_id is not None
        and observation.job_status not in TERMINAL_JOB_STATES
        and not any(item["code"] == "handoff" for item in observation.stages)
    )


def _fact_ids(listed: Any) -> set[Any] | None:
    """The ``fact_id``s of a memory listing, or ``None`` for any other shape (``{"facts": null}``)."""

    facts = listed.get("facts") if isinstance(listed, dict) else None
    if not isinstance(facts, list):
        return None
    return {item.get("fact_id") for item in facts if isinstance(item, dict)}


def _fold_stream(observation: QuestionObservation, timeline, error_type: str | None) -> None:
    if timeline is None:
        observation.stage("stream", "failed", "stream_error")
        return
    observation.stream_first_frame = timeline.first_frame
    observation.stream_first_started = timeline.first_started
    observation.stream_first_delta = timeline.first_delta_nonempty
    observation.stream_generation_finished = timeline.generation_finished
    observation.stream_committed = timeline.committed
    observation.stream_deltas = timeline.deltas
    observation.stream_chars = timeline.streamed_chars
    observation.stream_reconnects = timeline.reconnects
    if observation.outcome is None and timeline.answer_outcome is not None:
        observation.outcome = timeline.answer_outcome
        observation.finish_reason = timeline.finish_reason
        observation.fallback_status = timeline.fallback_status
    if timeline.exhausted:
        observation.stage("stream", "failed", "stream_exhausted")
    elif error_type is not None:
        observation.stage("stream", "failed", "stream_error")
    else:
        observation.stage("stream", "ok")


def _read_history(pre: PreflightResult, api: SignedApi, state: RunState, conversation: Conversation,
                  thread: str, asked: list[QuestionObservation]) -> None:
    owner = pre.loaded.file.student.owner_user_id
    chat_id = chat_id_for_thread(thread)
    record: dict[str, Any] = {"conversation_id": conversation.id, "chat_id": chat_id, "thread_id": thread,
                              "history_ok": None, "title_generated": None}
    try:
        header = api.json(api.call("GET", f"/v1/chats/{chat_id}", purpose=ServicePurpose.CHAT_METADATA,
                                   owner=owner, channel=thread))
        # Only whether a generated title exists is kept; the title is dropped.
        record["title_generated"] = isinstance(header, dict) and header.get("title_source") == "generated"
        del header
        page = api.json(api.call("GET", f"/v1/chats/{chat_id}/messages", purpose=ServicePurpose.CHAT_METADATA,
                                 owner=owner, channel=thread, query="limit=100"))
        roles: dict[str, str] = {}
        messages = page.get("messages") if isinstance(page, dict) else None
        if not isinstance(messages, list):
            raise StageFailed("unexpected_response")
        for item in messages:
            native = item.get("native_message") if isinstance(item, dict) else None
            if isinstance(native, dict) and isinstance(native.get("message_id"), str):
                roles[native["message_id"]] = str(item.get("role"))
        del page
        sources = {item.source_message_id for item in asked if item.source_message_id}
        replies = {item.reply_message_id for item in asked if item.reply_message_id}
        record["history_ok"] = (
            all(roles.get(identifier) == "user" for identifier in sources)
            and all(roles.get(identifier) == "assistant" for identifier in replies)
            and set(roles) == sources | replies
        )
        state.stage("history", "ok" if record["history_ok"] else "failed", None if record["history_ok"] else "history_mismatch")
    except StageFailed as failure:
        state.stage("history", "failed", failure.code)
    except httpx.HTTPError:
        state.stage("history", "failed", "http_error")
    state.conversations.append(record)


def run_scenario(state: RunState, pre: PreflightResult, api: SignedApi, deps: Deps, options: RunOptions) -> None:
    # Read-only, before anything can wake the app: a cold start is only a cold
    # start when the app was seen at zero containers.
    live = _live_container_count(deps)
    state.warm_at_start = None if live is None else live > 0
    question_budget = question_budget_seconds(options.preflight.question_timeout)
    if options.prewake:
        try:
            prewake(state, deps, pre.containers["gateway"], options.preflight.wake_timeout)
            state.stage("wake", "ok")
        except StageFailed as failure:
            state.stage("wake", "failed", failure.code)
            return
    else:
        state.stage("wake", "skipped")
    for conversation in pre.loaded.file.conversations:
        thread: str | None = None
        asked: list[QuestionObservation] = []
        for question in conversation.questions:
            observation = QuestionObservation(
                question_id=question.id, conversation_id=conversation.id, language=question.language,
                kind=question.kind, expect=question.expect, feedback=question.feedback,
            )
            state.observations.append(observation)
            if thread is None and question.kind == "follow_up":
                observation.stage("question", "failed", "skipped_no_thread")
                continue
            if thread is None and asked:
                observation.stage("question", "failed", "skipped_no_thread")
                continue
            # A question that could outlive the envelope window would fail as
            # ``ledger_expired`` and look like a stack failure: do not send it.
            if window_remaining_seconds(pre.envelope, deps.utcnow()) < question_budget:
                observation.stage("question", "failed", "window_exhausted")
                continue
            try:
                thread = _ask_question(
                    deps=deps, pre=pre, api=api, state=state, question=question,
                    observation=observation, thread=thread,
                    question_timeout=options.preflight.question_timeout,
                )
            except StageFailed as failure:
                observation.stage("question", "failed", failure.code)
            except httpx.HTTPError:
                observation.stage("question", "failed", "http_error")
            # A stage that failed after the thread appeared must not orphan the
            # rest of the conversation.
            thread = thread or observation.thread_id
            asked.append(observation)
            _print_question(deps, observation)
        if thread is not None:
            _read_history(pre, api, state, conversation, thread, asked)


def _print_question(deps: Deps, observation: QuestionObservation) -> None:
    quality = question_quality(observation)
    latency_delivered = None
    delivered_at = observation.stream_committed or observation.t_delivered_poll
    if delivered_at is not None and observation.t_send is not None:
        latency_delivered = delivered_at - observation.t_send
    ttft = (observation.stream_first_delta - observation.t_send
            if observation.stream_first_delta is not None and observation.t_send is not None else None)
    cost = None
    if observation.ledger_before is not None and observation.ledger_after is not None:
        cost = (observation.ledger_after["committed_micro_usd"] - observation.ledger_before["committed_micro_usd"]) / 1e6
    cited = len(quality["cited_labels"]) if quality["cited_labels"] is not None else "-"
    displayed = len(quality["displayed_labels"]) if quality["displayed_labels"] is not None else "-"
    failed = ",".join(item["code"] or item["name"] for item in observation.failed_stages) or "-"
    print(
        f"{observation.question_id} {observation.job_status or 'no_status'}"
        f" e2e={'-' if latency_delivered is None else f'{latency_delivered:.1f}s'}"
        f" ttft={'-' if ttft is None else f'{ttft:.1f}s'}"
        f" cited={cited}/{displayed}"
        f" cost={'-' if cost is None else f'${cost:.2f}'}"
        f" failed={failed}",
        file=deps.stdout,
    )


# ---------------------------------------------------------------------------
# Teardown
# ---------------------------------------------------------------------------


_STEP_INTERRUPTS = (KeyboardInterrupt, SimulationInterrupted)


def _guarded_step(state: RunState, result: TeardownResult, name: str, step) -> None:
    """Run one teardown step; nothing it raises may skip the steps after it.

    An interrupt (a programmatic ``KeyboardInterrupt`` or ``SimulationInterrupted``;
    real SIGINT/SIGTERM are ignored for the whole teardown) or any other
    exception is recorded by code only, and the teardown goes on.
    """

    try:
        step()
    except _STEP_INTERRUPTS:
        result.interrupted = True
        state.stage(name, "failed", "interrupted")
    except Exception:  # noqa: BLE001 - recorded by code only; the next step must still run
        state.stage(name, "failed", "unexpected_error")


def teardown(state: RunState, pre: PreflightResult, api: SignedApi | None, deps: Deps,
             result: TeardownResult | None = None) -> TeardownResult:
    """Always runs once preflight passed.  Modal is stopped and checked first; each step is guarded.

    Order: ``modal app stop`` -> wait for zero containers -> the runtime check
    tool -> delete this run's memory facts -> ``close`` events -> poll answer
    jobs still running -> the final ledger snapshot.  The Modal steps come first so that no failure in the
    API clean-up (a malformed listing, an interrupt, a dead API) can leave the
    app deployed and unchecked.
    """

    result = result if result is not None else TeardownResult()
    owner = pre.loaded.file.student.owner_user_id

    def _stop() -> None:
        # The stop target is the fixed live app name -- never an id from a
        # listing, a glob or "all".  There is no flag that skips this.
        try:
            stopped = deps.modal_runner(MODAL_STOP_ARGV)
            result.modal_stop_exit = stopped.returncode
        except ModalLookupError:
            result.modal_stop_exit = None
        if result.modal_stop_exit != 0:
            state.stage("modal_stop", "failed", "stop_failed")
            print(f"modal app stop FAILED; stop it by hand now: {MANUAL_STOP_COMMAND}", file=deps.stdout)
            result.manual_stop_printed = True
        else:
            state.stage("modal_stop", "ok")

    def _zero_containers() -> None:
        if result.modal_stop_exit != 0:
            return
        start = deps.monotonic()
        while True:
            try:
                apps, containers = collect(deps.modal_runner)
                if not any(row.app_name == LIVE_APP for row in containers) and not any(
                    app.description == LIVE_APP and app.is_live for app in apps
                ):
                    result.zero_containers_at = deps.utcnow()
                    break
            except ModalLookupError:
                pass
            if deps.monotonic() - start >= ZERO_CONTAINER_TIMEOUT_SECONDS:
                break
            deps.sleep(ZERO_CONTAINER_POLL_SECONDS)
        state.stage("zero_containers", "ok" if result.zero_containers_at else "failed",
                    None if result.zero_containers_at else "containers_remain")

    def _check_tool() -> None:
        verdict = deps.check_tool()
        result.check_tool_exit = verdict.exit_code
        result.check_tool_no_stray = verdict.no_stray
        if verdict.exit_code == EXIT_OK:
            state.stage("check_tool", "ok")
        elif verdict.exit_code == EXIT_WARN:
            state.stage("check_tool", "failed", "modal_runtime_warning")
        else:
            state.stage("check_tool", "failed", "modal_cannot_look")
            print(f"check_modal_runtime_cost.py exit {verdict.exit_code}: {CHECK_TOOL_EXIT_TWO}", file=deps.stdout)

    def _memory_cleanup() -> None:
        if not state.facts or api is None:
            return
        result.memory_cleanup = "failed"
        ok = True
        for chat_id, thread, fact_id in state.facts:
            try:
                deleted = api.json(api.call("DELETE", f"/v1/chats/{chat_id}/memory/facts/{fact_id}",
                                            purpose=ServicePurpose.CHAT_METADATA, owner=owner, channel=thread))
                listed = api.json(api.call("GET", f"/v1/chats/{chat_id}/memory/facts",
                                           purpose=ServicePurpose.CHAT_METADATA, owner=owner, channel=thread))
                remaining = _fact_ids(listed)
                del listed
                # A listing in any other shape (``{"facts": null}``) proves nothing: not ok.
                ok = ok and deleted == {"status": "deleted"} and remaining is not None and fact_id not in remaining
            except Exception:  # noqa: BLE001 - one fact's failure must not skip the others
                ok = False
        result.memory_cleanup = "ok" if ok else "failed"
        state.stage("memory_cleanup", "ok" if ok else "failed", None if ok else "unexpected_response")

    def _close_events() -> None:
        if api is None:
            return
        for chat_id, thread in state.opened:
            try:
                api.json(api.call("POST", f"/v1/chats/{chat_id}/events", purpose=ServicePurpose.CHAT_METADATA,
                                  owner=owner, channel=thread,
                                  payload={"ui_session_id": state.ui_session_id, "event_id": str(uuid4()),
                                           "event_type": "close"}))
                result.close_events += 1
            except Exception:  # noqa: BLE001 - one conversation's failure must not skip the others
                state.stage("close_events", "failed", "http_error")

    settled_late: list[bool] = []

    def _settle_outstanding() -> None:
        # A job that outlived its question (timeout, interrupt) can still reserve
        # ledger units (a retry, a late title or summary); a reservation is
        # never refunded.  Poll each one, bounded, before the final snapshot.
        pending = [item for item in state.observations if _may_still_spend(item)]
        settled_late.append(bool(pending))
        start = deps.monotonic()
        while pending:
            still: list[QuestionObservation] = []
            for item in pending:
                if api is None or item.thread_id is None:
                    still.append(item)  # cannot be polled: still counted
                    continue
                try:
                    job = api.json(api.call(
                        "POST", "/v1/raven/jobs/status", purpose=ServicePurpose.JOBS, owner=owner,
                        channel=item.thread_id,
                        payload={"owner_user_id": owner, "channel_id": item.thread_id,
                                 "question_message_id": item.source_message_id, "source_revision": 0},
                    ))
                    status = job.get("status") if isinstance(job, dict) else None
                except Exception:  # noqa: BLE001 - one job's failure must not skip the others
                    status = None
                if status not in TERMINAL_JOB_STATES:
                    still.append(item)
            pending = still
            pollable = [item for item in pending if api is not None and item.thread_id is not None]
            if not pollable or deps.monotonic() - start >= OUTSTANDING_SETTLE_SECONDS:
                break
            deps.sleep(STATUS_POLL_SECONDS)
        result.outstanding_jobs = len(pending)
        state.stage("outstanding_jobs", "ok" if not pending else "failed", None if not pending else "jobs_outstanding")

    def _final_ledger() -> None:
        dispatcher = pre.containers["dispatcher"]
        # After a late settle, a title or summary may still land: wait for the ledger to stop moving.
        result.final_ledger = _quiesce(deps, dispatcher) if any(settled_late) else _snapshot(deps, dispatcher)
        state.stage("ledger_final", "ok" if result.final_ledger is not None else "failed",
                    None if result.final_ledger is not None else "ledger_unavailable")

    for name, step in (
        ("modal_stop", _stop),
        ("zero_containers", _zero_containers),
        ("check_tool", _check_tool),
        ("memory_cleanup", _memory_cleanup),
        ("close_events", _close_events),
        ("outstanding_jobs", _settle_outstanding),
        ("ledger_final", _final_ledger),
    ):
        _guarded_step(state, result, name, step)
    return result


# ---------------------------------------------------------------------------
# Reports and the run
# ---------------------------------------------------------------------------


def _git_facts(deps: Deps) -> tuple[str | None, bool | None]:
    head = deps.git(["rev-parse", "HEAD"])
    dirty = deps.git(["status", "--porcelain", "--untracked-files=no"])
    head_value = head.stdout.strip() if head.returncode == 0 and head.stdout.strip().isalnum() else None
    return head_value, (bool(dirty.stdout.strip()) if dirty.returncode == 0 else None)


def _display_path(path, deps: Deps) -> str:
    """A repo-relative path for the manifest (absolute paths may hold spaces or a user name)."""

    resolved = path.resolve()
    for root in (deps.repo_root.resolve(), REPO_ROOT):
        if resolved.is_relative_to(root):
            return resolved.relative_to(root).as_posix()
    return resolved.name


def write_reports(state: RunState, pre: PreflightResult, teardown_result: TeardownResult, deps: Deps,
                  options: RunOptions, exit_code: int) -> tuple[Any, list[str]]:
    texts = [question.text for question in pre.loaded.file.questions]
    fragments = question_fragments(texts)
    questions_path = _display_path(options.preflight.questions_path, deps)
    exempt = STAGE_NAMES | STAGE_CODES | REFUSAL_CODES | WARNING_CODES | {
        pre.envelope["allocation_id"], questions_path, "listed", "not_listed",
    }
    modal = modal_estimate(
        wake_requested_at=state.wake_requested_at, first_send_at=state.first_send_at,
        container_started_at=state.container_started_at, zero_containers_at=teardown_result.zero_containers_at,
        cold_start_seconds=state.cold_start_seconds, prewake=options.prewake,
    )
    git_head, git_dirty = _git_facts(deps)
    all_stages = list(state.stages) + [
        {"name": "question", "status": "failed" if item.failed_stages else "ok", "code": item.question_id}
        for item in state.observations
    ]
    documents = {
        "cost-receipt.json": build_cost_receipt(
            envelope=pre.envelope, envelope_digest=pre.digest, before=state.ledger_initial,
            after=teardown_result.final_ledger, observations=state.observations, planned=pre.planned, modal=modal,
            outstanding_jobs=teardown_result.outstanding_jobs,
        ),
        "quality-report.json": build_quality_report(state.observations, conversations=state.conversations),
        "latency-report.json": build_latency_report(
            state.observations, cold_start_seconds=state.cold_start_seconds, prewake=options.prewake,
            warm_at_start=state.warm_at_start,
        ),
    }

    def manifest(final_exit: int) -> dict[str, Any]:
        return build_run_manifest(
            run_id=state.run_id, started_at=state.started_at, finished_at=deps.utcnow(), git_head=git_head,
            git_dirty=git_dirty, questions_path=questions_path, questions_id=pre.loaded.file.id,
            questions_sha256=pre.loaded.sha256, tool_sources_sha256=tool_sources_sha256(), stages=all_stages,
            warnings=pre.warnings, exit_code=final_exit, teardown=teardown_result.as_dict(),
            options={"prewake": options.prewake, "strict_quality": options.strict_quality,
                     "question_timeout_seconds": options.preflight.question_timeout,
                     "wake_timeout_seconds": options.preflight.wake_timeout},
        )

    directory = resolve_report_directory(deps.repo_root, options.report_dir, started_at=state.started_at, run_id=state.run_id)
    refused: list[str] = []
    exempt_here = set(exempt) | {item.question_id for item in state.observations}
    for name, document in documents.items():
        try:
            write_text_free_json(directory / name, document, fragments=fragments, exempt=exempt_here)
        except ReportNotTextFree as error:
            refused.append(f"{name}:{error.key_path}")
    # The manifest is written last, so its exit code already includes a refused report.
    final_exit = max(exit_code, EXIT_STAGE_FAILED) if refused else exit_code
    try:
        write_text_free_json(directory / "run-manifest.json", manifest(final_exit), fragments=fragments,
                             exempt=exempt_here)
    except ReportNotTextFree as error:
        refused.append(f"run-manifest.json:{error.key_path}")
    return directory, refused


def _signals_installable(deps: Deps) -> bool:
    return deps.install_signal_handlers and threading.current_thread() is threading.main_thread()


def _install_sigterm(deps: Deps):
    if not _signals_installable(deps):
        return None

    def _raise(_signum, _frame):
        raise SimulationInterrupted()

    return signal.signal(signal.SIGTERM, _raise)


def _mask_teardown_signals(deps: Deps) -> dict[int, Any] | None:
    """Ignore SIGINT and SIGTERM for the teardown; returns the handlers to restore.

    A second Ctrl-C (an operator tired of waiting for zero containers) or a
    second SIGTERM must not abort the stop and the runtime check it is waiting
    for.  ``kill -9`` still works; the teardown then cannot help, which is why
    the manual stop command is printed before the teardown starts.
    """

    if not _signals_installable(deps):
        return None
    previous: dict[int, Any] = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, signal.SIG_IGN)
    return previous


def _restore_signals(previous: dict[int, Any] | None) -> None:
    for signum, handler in (previous or {}).items():
        signal.signal(signum, handler if handler is not None else signal.SIG_DFL)


def _acquire_run_lock(deps: Deps) -> int:
    """An exclusive, non-blocking lock held from preflight to the end of the teardown.

    Two concurrent runs would spend one envelope (mixing each other's per-question
    ledger deltas) and the first teardown would stop Modal under the second.
    The lock is ``flock`` on ``<repo>/.cache/student-simulation/.run.lock``
    (0600, never followed through a symlink); the kernel releases it if the
    process dies.  The file is left in place: unlinking a lock file races.
    """

    base = report_base(deps.repo_root, None)  # created and checked private by ``prepare_report_base``
    try:
        descriptor = os.open(base / RUN_LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise PreflightRefused("run_in_progress", "the run lock could not be opened") from None
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        raise PreflightRefused("run_in_progress", "another simulation run holds the lock") from None
    return descriptor


def _release_run_lock(descriptor: int) -> None:
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def run_simulation(options: RunOptions, deps: Deps) -> int:
    """Opt-in, the run lock, preflight, the scenario, teardown -- always -- then the reports."""

    try:
        # The opt-in comes first, so a refused run creates nothing (not even the lock file).
        require_opt_in(deps.environ)
        # The report directory is checked (and created 0700) before the lock and
        # preflight: a directory that would refuse the reports must refuse the
        # run before anything wakes or spends, not lose its receipt at the end.
        prepare_report_base(deps.repo_root, options.report_dir)
        lock = _acquire_run_lock(deps)
    except (PreflightRefused, ReportDirectoryRefused) as refusal:
        print(f"REFUSED {refusal}", file=deps.stdout)
        return EXIT_REFUSED
    try:
        return _run_locked(options, deps)
    finally:
        _release_run_lock(lock)


def _run_locked(options: RunOptions, deps: Deps) -> int:
    # ``RunOptions.prewake`` is the one source: the planned worst case depends on it.
    options = replace(options, preflight=replace(options.preflight, prewake=options.prewake))
    try:
        pre = preflight(options.preflight, deps)
    except PreflightRefused as refusal:
        print(f"REFUSED {refusal}", file=deps.stdout)
        return EXIT_REFUSED
    state = RunState(run_id=uuid4().hex, started_at=deps.utcnow())
    state.stage("preflight", "ok")
    state.ledger_initial = pre.ledger
    planned_expected = cost_micro_usd({c: v["expected"] for c, v in pre.planned.items()}, pre.envelope["estimated_micro_usd_per_call"])
    planned_worst = cost_micro_usd({c: v["worst"] for c, v in pre.planned.items()}, pre.envelope["estimated_micro_usd_per_call"])
    remaining = int(pre.envelope["max_estimated_micro_usd"]) - int(pre.ledger["committed_micro_usd"])
    print(
        f"preflight ok: questions={pre.loaded.file.question_count} conversations={len(pre.loaded.file.conversations)}"
        f" expected=${planned_expected / 1e6:.2f} worst=${planned_worst / 1e6:.2f} remaining_cap=${remaining / 1e6:.2f}",
        file=deps.stdout,
    )
    for warning in pre.warnings:
        print(f"WARNING {warning}", file=deps.stdout)

    previous = _install_sigterm(deps)
    api: SignedApi | None = None
    interrupted = False
    teardown_result = TeardownResult()
    try:
        api = SignedApi(pre.outbound_settings, deps.http_transport)
        run_scenario(state, pre, api, deps, options)
        state.stage("scenario", "ok")
    except (KeyboardInterrupt, SimulationInterrupted):
        interrupted = True
        state.stage("scenario", "failed", "interrupted")
    except Exception:  # noqa: BLE001 - any failure still tears down; recorded by code only
        state.stage("scenario", "failed", "unexpected_error")
    finally:
        # Masked before anything else in the teardown: a second Ctrl-C or
        # SIGTERM must not abort ``modal app stop`` or the runtime check.
        masked = _mask_teardown_signals(deps)
        try:
            print(f"teardown: stopping {LIVE_APP}; Ctrl-C is ignored until the stop and the runtime check finish"
                  f" (if this process is killed, stop it by hand: {MANUAL_STOP_COMMAND})", file=deps.stdout)
            teardown(state, pre, api, deps, teardown_result)
        except BaseException:  # noqa: BLE001 - teardown guards each step; this is the last net
            teardown_result.interrupted = True
        finally:
            try:
                if api is not None:
                    api.close()
            finally:
                _restore_signals(masked)
                if previous is not None:
                    signal.signal(signal.SIGTERM, previous)

    interrupted = interrupted or teardown_result.interrupted
    if not teardown_result.confirmed and not teardown_result.manual_stop_printed:
        print(f"teardown NOT confirmed; check and stop it by hand now: {MANUAL_STOP_COMMAND}", file=deps.stdout)
    if teardown_result.outstanding_jobs != 0:
        outstanding = "unknown" if teardown_result.outstanding_jobs is None else teardown_result.outstanding_jobs
        print(f"cost receipt PROVISIONAL: answer jobs not settled at the final ledger snapshot: {outstanding};"
              " the ledger may still move (reservations are never refunded)", file=deps.stdout)

    stage_failed = any(item["status"] == "failed" for item in state.stages) or any(
        item.failed_stages for item in state.observations
    )
    if options.strict_quality:
        stage_failed = stage_failed or any(
            verdict == "fail" for item in state.observations for verdict in question_quality(item)["expectations"].values()
        )
    exit_code = (
        EXIT_TEARDOWN_UNCONFIRMED if not teardown_result.confirmed
        else EXIT_STAGE_FAILED if stage_failed or interrupted
        else EXIT_OK_RUN
    )
    try:
        directory, refused = write_reports(state, pre, teardown_result, deps, options, exit_code)
    except Exception:  # noqa: BLE001 - reports never mask the teardown verdict
        directory, refused = None, ["reports:unwritable"]
    if refused:
        exit_code = max(exit_code, EXIT_STAGE_FAILED)
        for item in refused:
            print(f"REPORT NOT WRITTEN {item}", file=deps.stdout)
    verdict = {EXIT_OK_RUN: "PASS", EXIT_STAGE_FAILED: "STAGE_FAILED", EXIT_TEARDOWN_UNCONFIRMED: "TEARDOWN_UNCONFIRMED"}
    print(
        f"teardown modal_stop_exit={teardown_result.modal_stop_exit}"
        f" zero_containers={'yes' if teardown_result.zero_containers_at else 'no'}"
        f" check_tool_exit={teardown_result.check_tool_exit}",
        file=deps.stdout,
    )
    if directory is not None:
        print(f"reports {directory}", file=deps.stdout)
    print(f"verdict {verdict[exit_code]} exit={exit_code}", file=deps.stdout)
    return exit_code
