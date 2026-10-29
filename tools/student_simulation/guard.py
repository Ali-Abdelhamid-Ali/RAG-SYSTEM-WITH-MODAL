"""Every gate a simulation run must pass before anything can wake Modal or spend.

The order is fixed and the first refusal stops: nothing here wakes the
gateway, sends a question or stops a Modal app.  Each refusal carries one code
from the closed ``REFUSAL_CODES`` set (exit code 2), plus -- for a serving
ledger refusal -- the ledger's own ``PaidCallRefused.code``.  No refusal ever
prints a question, a keyring value or an envelope value other than its
allocation id.

The envelope is only *read* here, with ``approved_envelope`` (read-only).  The
harness never calls ``ledger_state`` on the host: that opens
``<envelope>.state.json.lock`` with ``O_CREAT`` as the host user, which can
break the containers' own locking through the bind mount.  The ledger snapshot
is taken inside the API and dispatcher containers by ``ledger_probe`` instead,
and their digests must equal the host's, which proves the stack spends the
very envelope this run's receipt reads.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess  # noqa: S404 - fixed argv lists only, never a shell
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TextIO

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from scr.gpu_modal.account_names import LIVE_APP
from scr.model_cost_ledger import (
    MAX_LEDGER_MICRO_USD,
    MAX_LEDGER_WINDOW_SECONDS,
    PAID_CATEGORIES,
    PAID_CATEGORY_CEILINGS,
    PaidCallRefused,
    approved_envelope,
)
from scr.model_cost_ledger import REFUSAL_CODES as LEDGER_REFUSAL_CODES
from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose
from scr.stores.library.evaluation_budget import V3_WHO_RATES
from tools.check_modal_runtime_cost import (
    EXIT_CANNOT_LOOK,
    EXIT_OK,
    EXIT_WARN,
    CommandResult,
    ModalLookupError,
    Runner,
    collect,
    default_runner,
)
from tools.student_simulation import bench_probe, gateway_probe, ledger_probe
from tools.student_simulation.questions import LoadedQuestions, QuestionFile, QuestionFileError, load_question_file
from tools.student_simulation.stream import Connector, stream_handshake_ok, websockets_connector

REPO_ROOT = Path(__file__).resolve().parents[2]
OPT_IN_ENV = "RAVEN_LIVE_STUDENT_E2E"
SITE = "raven.localhost"
SERVICE_AUTHORITY = "rag-chat-api:8080"
API_BASE_URL = "http://127.0.0.1:18081"
REPLAY_REDIS_URL = "redis://raven-service-auth-replay:6379/0"
COMPOSE_PROJECT = "raven-isolated-api"
API_SERVICE = "raven-isolated-api"
DISPATCHER_SERVICE = "rag-chat-native-dispatcher"
GATEWAY_SERVICE = "raven-isolated-gateway"
BENCH_CONTAINER = "raven-isolated-bench-1"
BENCH_SITES = "/home/frappe/frappe-bench/sites"
BENCH_PYTHON = "/home/frappe/frappe-bench/env/bin/python"
API_IMAGE = "raven-isolated-api:latest"
SERVING_LEDGER_DIRECTORY = Path(".cache") / "serving-ledger"
KEYRING_DIRECTORY = Path("infrastructure") / "raven_isolated" / ".service-auth"
#: The harness plays the bridge and its relay, so it holds the bridge-side keys.
KEYRINGS: Mapping[str, frozenset[str]] = {
    "bridge-outbound.json": frozenset({"jobs", "chat-metadata"}),
    "bridge-stream.json": frozenset({"stream-relay"}),
}
TEARDOWN_BUDGET_SECONDS = 300
DEFAULT_QUESTION_TIMEOUT_SECONDS = 600
MAX_QUESTION_TIMEOUT_SECONDS = 900
DEFAULT_WAKE_TIMEOUT_SECONDS = 480
MAX_WAKE_TIMEOUT_SECONDS = 600
DOCKER_TIMEOUT_SECONDS = 60
CHECK_TOOL_TIMEOUT_SECONDS = 180
#: Every signed API request (``SignedApi``) has this client timeout.
HTTP_TIMEOUT_SECONDS = 30
#: The driver waits at most this long for the ledger to stop moving after a delivery.
QUIESCENCE_MAX_SECONDS = 90
#: Worst-case wall time one question can take *beyond* ``--question-timeout``,
#: which bounds only the job-status loop measured from the send.  Each term is
#: one bounded call the driver makes outside that loop:
#:
#: * the ``ledger_before`` snapshot (docker, before the send);
#: * the last status poll overrunning the deadline (one HTTP timeout);
#: * the ``open`` event, then terminal, citations, relevance, feedback and the
#:   memory POST + GET after delivery (seven HTTP timeouts);
#: * the final bench status (docker);
#: * quiescence, plus its last snapshot overrunning it (docker);
#: * the dispatcher log read (docker).
PER_QUESTION_OVERHEAD_SECONDS = (
    DOCKER_TIMEOUT_SECONDS
    + HTTP_TIMEOUT_SECONDS
    + 7 * HTTP_TIMEOUT_SECONDS
    + DOCKER_TIMEOUT_SECONDS
    + QUIESCENCE_MAX_SECONDS + DOCKER_TIMEOUT_SECONDS
    + DOCKER_TIMEOUT_SECONDS
)
#: The history read after each conversation: the chat header and one message page.
PER_CONVERSATION_OVERHEAD_SECONDS = 2 * HTTP_TIMEOUT_SECONDS
DEPLOY_HINT = "deploy only through `python -m scr.gpu_modal.prepare2 run --yes`; this tool never deploys"

TOOL_REFUSAL_CODES = frozenset({
    "opt_in_missing",
    "questions_invalid",
    "plan_exceeds_ledger_cap",
    "plan_exceeds_category_ceiling",
    "plan_exceeds_ledger_window",
    "envelope_path_refused",
    "allocation_not_confirmed",
    "envelope_window_too_short",
    "keyring_unavailable",
    "stack_not_running",
    "api_not_ready",
    "stack_ledger_mismatch",
    "budget_insufficient",
    "bench_fixture_missing",
    "stream_unavailable",
    "modal_stray_runtime",
    "modal_cannot_look",
    "live_app_not_deployed",
    "run_in_progress",
})
REFUSAL_CODES = TOOL_REFUSAL_CODES | LEDGER_REFUSAL_CODES
WARNING_CODES = frozenset({
    "worst_case_exceeds_remaining_budget",
    "api_image_older_than_head",
    "api_image_age_unknown",
})


class PreflightRefused(Exception):
    """A gate refused.  ``code`` is closed-vocabulary; ``detail`` never carries a value."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        if code not in REFUSAL_CODES:
            raise ValueError("unknown refusal code")
        self.code = code
        self.detail = detail
        super().__init__(code if detail is None else f"{code}: {detail}")


@dataclass(frozen=True)
class CheckToolResult:
    """``tools/check_modal_runtime_cost.py``: its exit code and whether it said all-clear."""

    exit_code: int
    no_stray: bool


DockerRunner = Callable[[Sequence[str], "str | None", float], CommandResult]


@dataclass
class Deps:
    """Every side effect the harness can have, injectable for tests."""

    docker: DockerRunner
    modal_runner: Runner
    check_tool: Callable[[], CheckToolResult]
    http_transport: httpx.BaseTransport | None
    stream_connector: Connector
    git: Callable[[Sequence[str]], CommandResult]
    utcnow: Callable[[], datetime]
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]
    environ: Mapping[str, str]
    repo_root: Path
    keyring_dir: Path
    stdout: TextIO
    install_signal_handlers: bool = True


def _docker_runner(argv: Sequence[str], stdin: str | None, timeout: float) -> CommandResult:
    # ``docker logs`` replays the container's stderr on stderr, and the
    # dispatcher's ``rag_metric`` lines are written to stderr; only for that
    # command is stderr folded into stdout (and then parsed, never stored).
    folded = subprocess.STDOUT if list(argv[:1]) == ["logs"] else subprocess.PIPE
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            # An empty stdin, never the terminal's: ``exec -i`` must not read the operator's keys.
            ["docker", *argv], input=stdin if stdin is not None else "", stdout=subprocess.PIPE, stderr=folded, text=True,
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(124, "")
    except OSError:
        return CommandResult(127, "")
    # stderr is dropped: Docker and the probes may echo arguments or content.
    return CommandResult(completed.returncode, completed.stdout)


def _git_runner(argv: Sequence[str]) -> CommandResult:
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            ["git", *argv], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30, check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return CommandResult(127, "")
    return CommandResult(completed.returncode, completed.stdout)


def _check_tool() -> CheckToolResult:
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            [sys.executable, "tools/check_modal_runtime_cost.py"],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=CHECK_TOOL_TIMEOUT_SECONDS, check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return CheckToolResult(EXIT_CANNOT_LOOK, False)
    # Only the verdict line is consulted; the raw output is never stored.
    return CheckToolResult(completed.returncode, "verdict: no stray runtime found" in completed.stdout)


def default_deps() -> Deps:
    return Deps(
        docker=_docker_runner,
        modal_runner=default_runner(),
        check_tool=_check_tool,
        http_transport=None,
        stream_connector=websockets_connector,
        git=_git_runner,
        utcnow=lambda: datetime.now(timezone.utc),
        monotonic=time.monotonic,
        sleep=time.sleep,
        environ=os.environ,
        repo_root=REPO_ROOT,
        keyring_dir=REPO_ROOT / KEYRING_DIRECTORY,
        stdout=sys.stdout,
    )


@dataclass(frozen=True)
class PreflightOptions:
    questions_path: Path
    envelope_path: str | None
    confirm_allocation: str | None
    question_timeout: int = DEFAULT_QUESTION_TIMEOUT_SECONDS
    wake_timeout: int = DEFAULT_WAKE_TIMEOUT_SECONDS
    #: Only the planned worst case depends on it (the embedding retry margin);
    #: ``run_simulation`` overrides it with ``RunOptions.prewake``.
    prewake: bool = True


@dataclass
class PreflightResult:
    loaded: LoadedQuestions
    envelope: dict[str, Any]
    digest: str
    outbound_settings: ServiceAuthSettings
    stream_settings: ServiceAuthSettings
    containers: dict[str, str]
    ledger: dict[str, Any]
    planned: dict[str, dict[str, int]]
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Planning arithmetic (offline)
# ---------------------------------------------------------------------------


def embedding_retry_margin(questions: QuestionFile, *, prewake: bool = True) -> int:
    """Query-embedding units reserved for the dispatcher's transient retry.

    When the query-embedding transport fails before MedMo is reached, the
    dispatcher reschedules the job (``NATIVE_LIBRARY_TRANSIENT_RETRY_DELAY_SECONDS``
    in ``scr/integrations/raven_job_service.py``), and every dispatch reserves
    an embedding unit that is never refunded.  With the explicit wake, one
    retry per conversation is planned (its first question meets the app
    least warm); with ``--no-prewake`` every question may meet a cold app, so
    one retry per question.  Retries beyond this margin are NOT planned: the
    ledger then refuses them fail-closed (``ledger_category_exhausted``).
    """

    return len(questions.conversations) if prewake else questions.question_count


def planned_paid_calls(questions: QuestionFile, *, prewake: bool = True) -> dict[str, dict[str, int]]:
    """Expected and worst-case paid calls per ledger category.

    Every question is one query embedding, one rerank and one answer.  Each
    conversation gets one title (``auxiliary``).  The query rewrite is off in
    the isolated hybrid policy.  At worst each question is also followed by a
    conversation summary (``auxiliary``), which runs only when the
    unsummarized history needs compaction, and the query embedding carries
    the retry margin of ``embedding_retry_margin``.
    """

    questions_count = questions.question_count
    conversations = len(questions.conversations)
    retries = embedding_retry_margin(questions, prewake=prewake)
    return {
        "answer": {"expected": questions_count, "worst": questions_count},
        "auxiliary": {"expected": conversations, "worst": conversations + questions_count},
        "embedding": {"expected": questions_count, "worst": questions_count + retries},
        "rerank": {"expected": questions_count, "worst": questions_count},
    }


def cost_micro_usd(counts: Mapping[str, int], rates: Mapping[str, int]) -> int:
    return sum(int(counts.get(category, 0)) * int(rates[category]) for category in PAID_CATEGORIES)


def minimum_envelope(planned: Mapping[str, Mapping[str, int]], rates: Mapping[str, int] = V3_WHO_RATES) -> dict[str, Any]:
    """The smallest serving envelope that admits the worst case: limits and a binding cap."""

    expected = {category: planned[category]["expected"] for category in PAID_CATEGORIES}
    worst = {category: planned[category]["worst"] for category in PAID_CATEGORIES}
    return {
        "limits": worst,
        "estimated_micro_usd_per_call": {category: int(rates[category]) for category in PAID_CATEGORIES},
        "max_estimated_micro_usd": cost_micro_usd(worst, rates),
        "expected_micro_usd": cost_micro_usd(expected, rates),
        "worst_micro_usd": cost_micro_usd(worst, rates),
    }


def run_seconds_needed(*, questions: int, conversations: int, question_timeout: int, wake_timeout: int) -> int:
    """The envelope window a run needs: the wake, every question's budget, the history reads and the teardown."""

    return (
        int(wake_timeout)
        + int(questions) * question_budget_seconds(question_timeout)
        + int(conversations) * PER_CONVERSATION_OVERHEAD_SECONDS
        + TEARDOWN_BUDGET_SECONDS
    )


def plan_refusals(
    questions: QuestionFile,
    *,
    prewake: bool = True,
    question_timeout: int = DEFAULT_QUESTION_TIMEOUT_SECONDS,
    wake_timeout: int = DEFAULT_WAKE_TIMEOUT_SECONDS,
) -> list[tuple[str, str]]:
    """Why no serving envelope can admit this plan: ``(code, detail)`` pairs, empty when one can.

    ``approved_envelope`` refuses (``ledger_envelope_invalid``) a cap above
    ``MAX_LEDGER_MICRO_USD``, a limit above ``PAID_CATEGORY_CEILINGS`` and a
    window longer than ``MAX_LEDGER_WINDOW_SECONDS``.  A plan whose worst case
    needs any of those can never be approved, so ``plan`` refuses it before an
    approval is spent on an envelope the ledger would refuse, and ``preflight``
    refuses the same file.  The question schema's ``MAX_QUESTIONS`` is a
    looser, file-level ceiling; these code ceilings bind first.
    """

    envelope = minimum_envelope(planned_paid_calls(questions, prewake=prewake))
    refusals: list[tuple[str, str]] = []
    if envelope["max_estimated_micro_usd"] > MAX_LEDGER_MICRO_USD:
        refusals.append((
            "plan_exceeds_ledger_cap",
            f"worst case {envelope['max_estimated_micro_usd']} micro-USD > MAX_LEDGER_MICRO_USD {MAX_LEDGER_MICRO_USD}",
        ))
    over = sorted(category for category in PAID_CATEGORIES
                  if envelope["limits"][category] > PAID_CATEGORY_CEILINGS[category])
    if over:
        refusals.append(("plan_exceeds_category_ceiling", "PAID_CATEGORY_CEILINGS exceeded for " + ",".join(over)))
    needed = run_seconds_needed(
        questions=questions.question_count, conversations=len(questions.conversations),
        question_timeout=question_timeout, wake_timeout=wake_timeout,
    )
    if needed > MAX_LEDGER_WINDOW_SECONDS:
        refusals.append((
            "plan_exceeds_ledger_window",
            f"needs {needed}s > MAX_LEDGER_WINDOW_SECONDS {MAX_LEDGER_WINDOW_SECONDS}s at these timeouts",
        ))
    return refusals


# ---------------------------------------------------------------------------
# Probe plumbing
# ---------------------------------------------------------------------------


def probe_source(module) -> str:
    return Path(module.__file__).read_text(encoding="utf-8")


def tool_sources_sha256() -> dict[str, str]:
    return {
        name: hashlib.sha256(probe_source(module).encode("utf-8")).hexdigest()
        for name, module in (("bench_probe", bench_probe), ("ledger_probe", ledger_probe), ("gateway_probe", gateway_probe))
    }


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class LedgerProbeOk(_Closed):
    ok: bool
    digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    allocation_id: str = Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")
    committed_micro_usd: int = Field(ge=0)
    max_estimated_micro_usd: int = Field(ge=0)
    units_by_category: dict[str, int]
    limits: dict[str, int]
    reserved_rows: int = Field(ge=0)
    settled_rows: int = Field(ge=0)


class LedgerProbeRefused(_Closed):
    ok: bool
    code: str = Field(pattern=r"^[a-z_]{1,64}$")


class ProbeFailed(Exception):
    """A probe could not run or printed something outside its closed shape."""


def _single_json_line(result: CommandResult) -> dict[str, Any]:
    if result.returncode != 0:
        raise ProbeFailed("exit")
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    if not lines:
        raise ProbeFailed("empty")
    try:
        payload = json.loads(lines[-1])
    except ValueError:
        raise ProbeFailed("not_json") from None
    if not isinstance(payload, dict):
        raise ProbeFailed("not_object")
    return payload


def run_ledger_probe(deps: Deps, container: str, command: str) -> dict[str, Any]:
    """``verify``/``snapshot`` inside one container; returns the ok payload or raises."""

    result = deps.docker(
        ["exec", "-i", container, "python", "-c", probe_source(ledger_probe), command], None, DOCKER_TIMEOUT_SECONDS,
    )
    payload = _single_json_line(result)
    try:
        if payload.get("ok") is True:
            return LedgerProbeOk.model_validate(payload).model_dump()
        refused = LedgerProbeRefused.model_validate(payload)
    except ValidationError:
        raise ProbeFailed("shape") from None
    raise ProbeFailed(refused.code)


def run_bench_probe(deps: Deps, command: str, request: Mapping[str, Any]) -> dict[str, Any]:
    """``check``/``ask``/``status`` in the bench; the request (and any question) goes on stdin."""

    result = deps.docker(
        ["exec", "-i", "-w", BENCH_SITES, BENCH_CONTAINER, BENCH_PYTHON, "-c", probe_source(bench_probe), command],
        json.dumps(dict(request), ensure_ascii=False),
        DOCKER_TIMEOUT_SECONDS,
    )
    return _single_json_line(result)


class BenchCheck(_Closed):
    student_ok: bool
    parent_channel_ok: bool
    selection_courses: int = Field(ge=0)


# ---------------------------------------------------------------------------
# The gates
# ---------------------------------------------------------------------------


def require_opt_in(environ: Mapping[str, str]) -> None:
    if environ.get(OPT_IN_ENV) != "1":
        raise PreflightRefused("opt_in_missing")


def load_questions_or_refuse(path: Path) -> LoadedQuestions:
    try:
        return load_question_file(path)
    except QuestionFileError as error:
        raise PreflightRefused("questions_invalid", "; ".join(error.reasons)) from None


def read_envelope(raw_path: str | None, *, repo_root: Path, now: datetime) -> tuple[dict[str, Any], str]:
    """Path policy, then ``approved_envelope`` (read-only).  Never ``ledger_state`` here."""

    if not raw_path:
        raise PreflightRefused("envelope_path_refused", "--envelope is required")
    path = Path(raw_path)
    if not path.is_absolute() or path.is_symlink():
        raise PreflightRefused("envelope_path_refused", "an absolute, non-symlink path is required")
    root = (repo_root / SERVING_LEDGER_DIRECTORY).resolve()
    resolved = path.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise PreflightRefused("envelope_path_refused", "the envelope must live under <repo>/.cache/serving-ledger/")
    try:
        return approved_envelope(path, now=now)
    except PaidCallRefused as refusal:
        raise PreflightRefused(refusal.code) from None


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value)


def question_budget_seconds(question_timeout: int) -> int:
    """The worst-case wall time of one question: its timeout plus every bounded call outside it."""

    return int(question_timeout) + PER_QUESTION_OVERHEAD_SECONDS


def window_remaining_seconds(envelope: Mapping[str, Any], now: datetime) -> float:
    return (_utc(envelope["expires_at"]) - now).total_seconds()


def check_window(
    envelope: Mapping[str, Any],
    *,
    now: datetime,
    questions: int,
    question_timeout: int,
    wake_timeout: int,
    conversations: int = 0,
) -> None:
    needed = run_seconds_needed(
        questions=questions, conversations=conversations, question_timeout=question_timeout, wake_timeout=wake_timeout,
    )
    remaining = window_remaining_seconds(envelope, now)
    if remaining < needed:
        raise PreflightRefused("envelope_window_too_short", f"needs {needed}s, {int(remaining)}s remain")


def load_keyring(path: Path, expected: frozenset[str]) -> ServiceAuthSettings:
    """A private regular keyring whose purposes are exactly ``expected``.  Never printed."""

    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise PreflightRefused("keyring_unavailable", f"{path.name} must be a private regular file")
        settings = ServiceAuthSettings.from_keyring_file(
            environment="isolated",
            authority=SERVICE_AUTHORITY,
            keyring_file=path,
            replay_redis_url=REPLAY_REDIS_URL,
            allow_insecure_same_host_http=True,
        )
        purposes = frozenset(key.purpose.value for key in settings.keys)
        if purposes != expected:
            raise PreflightRefused("keyring_unavailable", f"{path.name} holds the wrong purposes")
        for purpose in expected:
            settings.signing_key(purpose=ServicePurpose(purpose), site=SITE)
    except PreflightRefused:
        raise
    except Exception:  # noqa: BLE001 - one closed refusal; the cause may quote key material
        raise PreflightRefused("keyring_unavailable", f"{path.name} could not be loaded") from None
    return settings


def compose_container(deps: Deps, service: str) -> str:
    result = deps.docker(
        [
            "ps", "-a",
            "--filter", f"label=com.docker.compose.project={COMPOSE_PROJECT}",
            "--filter", f"label=com.docker.compose.service={service}",
            "--format", "{{.Names}}\t{{.State}}",
        ],
        None,
        DOCKER_TIMEOUT_SECONDS,
    )
    rows = [line.split("\t") for line in (result.stdout or "").splitlines() if line.strip()]
    if result.returncode != 0 or len(rows) != 1 or len(rows[0]) != 2 or rows[0][1].strip() != "running":
        raise PreflightRefused("stack_not_running", service)
    return rows[0][0].strip()


def bench_running(deps: Deps) -> None:
    result = deps.docker(["inspect", "--format", "{{.State.Status}}", BENCH_CONTAINER], None, DOCKER_TIMEOUT_SECONDS)
    if result.returncode != 0 or (result.stdout or "").strip() != "running":
        raise PreflightRefused("stack_not_running", "bench")


def api_ready(deps: Deps) -> None:
    try:
        # ``trust_env=False``: no HTTP(S)_PROXY/ALL_PROXY may route a loopback call off the host.
        with httpx.Client(transport=deps.http_transport, timeout=10.0, trust_env=False) as client:
            response = client.get(f"{API_BASE_URL}/v1/health/chat/ready")
    except httpx.HTTPError:
        raise PreflightRefused("api_not_ready") from None
    if response.status_code != 200:
        raise PreflightRefused("api_not_ready", f"http_{response.status_code}")


def check_budget(envelope: Mapping[str, Any], ledger: Mapping[str, Any], planned: Mapping[str, Mapping[str, int]]) -> list[str]:
    """Refuse when the expected spend does not fit; warn (only) when the worst case does not."""

    limits, rates = envelope["limits"], envelope["estimated_micro_usd_per_call"]
    used = ledger["units_by_category"]
    remaining_money = int(envelope["max_estimated_micro_usd"]) - int(ledger["committed_micro_usd"])

    def fits(which: str) -> bool:
        counts = {category: planned[category][which] for category in PAID_CATEGORIES}
        return all(counts[c] <= int(limits[c]) - int(used.get(c, 0)) for c in PAID_CATEGORIES) and (
            cost_micro_usd(counts, rates) <= remaining_money
        )

    if not fits("expected"):
        raise PreflightRefused("budget_insufficient")
    return [] if fits("worst") else ["worst_case_exceeds_remaining_budget"]


def check_bench(deps: Deps, questions: QuestionFile) -> None:
    try:
        payload = run_bench_probe(deps, "check", {
            "site": SITE,
            "owner_user_id": questions.student.owner_user_id,
            "parent_channel_id": questions.student.parent_channel_id,
        })
        check = BenchCheck.model_validate(payload)
    except (ProbeFailed, ValidationError):
        raise PreflightRefused("bench_fixture_missing") from None
    if not (check.student_ok and check.parent_channel_ok and check.selection_courses >= 1):
        raise PreflightRefused("bench_fixture_missing")


def check_modal(deps: Deps) -> None:
    """Read-only: the runtime watch must be clean and the live app deployed.  Never deploys."""

    verdict = deps.check_tool()
    if verdict.exit_code == EXIT_WARN:
        raise PreflightRefused("modal_stray_runtime")
    if verdict.exit_code != EXIT_OK:
        raise PreflightRefused("modal_cannot_look", "exit 2 is not an all-clear")
    try:
        apps, _containers = collect(deps.modal_runner)
    except ModalLookupError:
        raise PreflightRefused("modal_cannot_look") from None
    if not any(app.description == LIVE_APP and app.is_live for app in apps):
        raise PreflightRefused("live_app_not_deployed", DEPLOY_HINT)


def image_warning(deps: Deps) -> list[str]:
    image = deps.docker(["image", "inspect", "--format", "{{.Created}}", API_IMAGE], None, DOCKER_TIMEOUT_SECONDS)
    head = deps.git(["log", "-1", "--format=%cI"])
    if image.returncode != 0 or head.returncode != 0:
        return ["api_image_age_unknown"]
    raw = (image.stdout or "").strip()
    try:
        # Docker renders ``Created`` in UTC with nanoseconds and a ``Z``.
        if not raw.endswith("Z"):
            raise ValueError("not utc")
        created = datetime.fromisoformat(raw[:19]).replace(tzinfo=timezone.utc)
        committed = datetime.fromisoformat((head.stdout or "").strip())
    except ValueError:
        return ["api_image_age_unknown"]
    return ["api_image_older_than_head"] if created < committed else []


def preflight(options: PreflightOptions, deps: Deps) -> PreflightResult:
    """Run every gate in order.  Raises ``PreflightRefused`` at the first refusal."""

    require_opt_in(deps.environ)
    loaded = load_questions_or_refuse(options.questions_path)
    infeasible = plan_refusals(loaded.file, prewake=options.prewake, question_timeout=options.question_timeout,
                               wake_timeout=options.wake_timeout)
    if infeasible:
        raise PreflightRefused(*infeasible[0])
    now = deps.utcnow()
    envelope, digest = read_envelope(options.envelope_path, repo_root=deps.repo_root, now=now)
    if options.confirm_allocation != envelope["allocation_id"]:
        raise PreflightRefused("allocation_not_confirmed")
    check_window(
        envelope, now=now, questions=loaded.file.question_count, conversations=len(loaded.file.conversations),
        question_timeout=options.question_timeout, wake_timeout=options.wake_timeout,
    )
    outbound = load_keyring(deps.keyring_dir / "bridge-outbound.json", KEYRINGS["bridge-outbound.json"])
    stream_settings = load_keyring(deps.keyring_dir / "bridge-stream.json", KEYRINGS["bridge-stream.json"])

    containers = {
        "api": compose_container(deps, API_SERVICE),
        "dispatcher": compose_container(deps, DISPATCHER_SERVICE),
        "gateway": compose_container(deps, GATEWAY_SERVICE),
    }
    bench_running(deps)
    containers["bench"] = BENCH_CONTAINER
    api_ready(deps)

    ledgers: dict[str, dict[str, Any]] = {}
    for role in ("api", "dispatcher"):
        try:
            ledgers[role] = run_ledger_probe(deps, containers[role], "verify")
        except ProbeFailed as failure:
            raise PreflightRefused("stack_ledger_mismatch", f"{role}: {failure}") from None
        if ledgers[role]["digest"] != digest:
            raise PreflightRefused("stack_ledger_mismatch", f"{role} spends another envelope")

    planned = planned_paid_calls(loaded.file, prewake=options.prewake)
    warnings = check_budget(envelope, ledgers["dispatcher"], planned)
    check_bench(deps, loaded.file)
    if not stream_handshake_ok(stream_settings, deps.stream_connector):
        raise PreflightRefused("stream_unavailable")
    check_modal(deps)
    warnings += image_warning(deps)
    return PreflightResult(
        loaded=loaded,
        envelope=envelope,
        digest=digest,
        outbound_settings=outbound,
        stream_settings=stream_settings,
        containers=containers,
        ledger=ledgers["dispatcher"],
        planned=planned,
        warnings=warnings,
    )
