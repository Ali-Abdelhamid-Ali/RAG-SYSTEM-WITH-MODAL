"""Read-only watch for Modal apps and containers that are costing GPU runtime.

Why this exists
---------------
``scr/model_cost_ledger.py`` reserves and commits cost **per paid call**.  Modal
does not bill per call; it bills per second of container runtime.  A container
that is merely *up* issues zero application calls, consumes zero ledger units,
and still bills the whole time.  On 2026-10-05 an interactive debugging app
(``rag-interactive-debug-20261005``) stayed up from 12:31 to 18:53 local time
(UTC+3) — roughly six hours — because nothing in the system was watching
*runtime*.  Its idle tail (from about 11:48Z) made no calls, so no ledger could
have caught it.  Earlier that session did make paid calls (WHO indexing
embeddings, retrievals, answer generations), but with no ledger configured at
all; see CLAUDE.md §2.3 for the receipts.  The ledger prices calls; this tool
watches the seconds.

This tool closes that specific gap.  It reports deployed/running Modal apps,
their running container counts and their ages, and warns when something nobody
is known to need has been up longer than a configurable threshold.

What it deliberately does not do
--------------------------------
It is **read-only by default and that default takes no argument**.  Stopping an
app needs every one of these to line up at once:

1. ``MODAL_RUNTIME_STOP_ENABLED=true`` in the environment (strict boolean,
   default ``false``, refuses when unset — see ``scr/shared/env_flags.py``);
2. exactly one ``--stop-app-id`` occurrence (a second occurrence is an error,
   never a silent last-one-wins);
3. a value matching a literal Modal app id, ``ap-<alnum>`` — which is why no
   wildcard, glob, comma list, app *name* or the word ``all`` can ever be
   accepted;
4. ``--confirm-description`` matching that app's live description byte for byte;
5. the app not being one of ``PROTECTED_DESCRIPTIONS``;
6. the read-only report having already classified that app as an unrecognized
   app over the threshold.

An operator who gets any one of those wrong gets a refusal and exit code 2, not
a stopped app.  A cron entry that carries ``--stop-app-id`` with a stale id
refuses; the id can never resolve to "whatever is running now".

Honest limits (please read before trusting this as cost coverage)
-----------------------------------------------------------------
* It sees **runtime, never money**.  Neither ``modal app list`` nor
  ``modal container list`` returns a price, a GPU class or an accrued charge, so
  this tool cannot say what anything cost.  Minutes are the only unit here.
* It cannot read ``min_containers``/keep-warm **settings**.  ``modal app list``
  exposes only ``app_id``, ``description``, ``state``, ``tasks``, ``created_at``
  and ``stopped_at``.  A warm-pool floor shows up only indirectly, as a running
  container in ``modal container list``; the autoscaler floor itself is visible
  only via per-function ``modal function info APP/FUNCTION``, which needs every
  function name up front and is not consulted here.
* Therefore a deployed app with ``tasks == 0`` is reported by **deployment
  age**, which is not the same as billed time, and is labelled as such.
* ``rag-query-path-inference``'s ``min_containers`` is **not visible to this
  tool**: it is fixed at deploy time from the deploy environment
  (``scr/gpu_modal/prepare2.py`` deploys it with ``min_containers=0``; the
  code default in ``scr/gpu_modal/query_path_inference/config.py`` is 1).  A
  running container below is the only evidence of a warm GPU, and a deployed
  app is never reported as "free".  The tool says so rather than implying
  all-clear.
* It only ever looks at one Modal environment — whichever the local profile or
  ``MODAL_ENVIRONMENT`` selects.  An app in another environment is invisible.

A monitoring tool that cannot look must never say "nothing is running".  Any
missing credential, unreachable API, missing CLI or unparseable output is a hard
failure with exit code 2.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess  # noqa: S404 - only ever the local modal CLI, never a shell
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Running ``python tools/check_modal_runtime_cost.py`` puts only ``tools/`` on
# sys.path, so the canonical coercion seams below would not import.
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scr.helper import _integer  # noqa: E402 - canonical integer coercion
from scr.shared.env_flags import strict_boolean  # noqa: E402 - canonical boolean coercion

#: The live generation app.  It also co-serves ``/v1/embeddings``,
#: ``/v1/hybrid/embeddings`` and ``/v1/rerank``, so stopping it takes retrieval,
#: reranking and generation down together.
GENERATION_APP_DESCRIPTION = "rag-query-path-inference"
GENERATION_APP_COSERVED_ROUTES = (
    "/v1/embeddings",
    "/v1/hybrid/embeddings",
    "/v1/rerank",
)
#: Retired from normal operation and not currently deployed.  If it shows up in
#: the listing that is itself a finding — but this tool still refuses to stop it,
#: because "retired" is a statement about intent, not about what it is serving.
RETIRED_APP_DESCRIPTION = "medmo-8b-fp8-inference"
#: No ``--stop-app-id`` can ever resolve to one of these, under any flag.
PROTECTED_DESCRIPTIONS = frozenset({GENERATION_APP_DESCRIPTION, RETIRED_APP_DESCRIPTION})

#: ``modal app list`` reports this for apps that are no longer costing anything.
STOPPED_STATES = frozenset({"stopped", "terminated"})

#: The only accepted shape for a stop target.  Anchored, so "*", "all",
#: "ap-a,ap-b", "rag-query-path-inference" and "ap-x " are all rejected.
APP_ID_PATTERN = re.compile(r"\Aap-[A-Za-z0-9]{10,64}\Z")

ROLE_GENERATION = "expected_generation_app"
ROLE_RETIRED = "retired_app"
ROLE_UNRECOGNIZED = "unrecognized_app"

SEVERITY_WARN = "warn"
SEVERITY_INFO = "info"

EXIT_OK = 0
EXIT_WARN = 1
EXIT_CANNOT_LOOK = 2

#: Fixed, secret-free diagnostics.  CLI stderr is classified into one of these
#: and is never itself printed, so no token, profile value or config content can
#: reach the output through an error path.
FAILURE_MISSING_CLI = "the modal CLI is not available at .venv/bin/modal or on PATH"
FAILURE_UNAUTHENTICATED = "modal reported missing or invalid credentials"
FAILURE_UNREACHABLE = "modal could not be reached over the network"
FAILURE_TIMEOUT = "the modal CLI did not answer within the timeout"
FAILURE_CLI_ERROR = "the modal CLI exited non-zero"
FAILURE_MALFORMED = "the modal CLI returned output this tool could not parse"

_AUTH_MARKERS = ("token missing", "could not authenticate", "unauthenticated", "invalid token", "401")
_NETWORK_MARKERS = ("connection", "unreachable", "temporarily unavailable", "name resolution", "dns", "unavailable")


class ModalLookupError(RuntimeError):
    """The tool could not establish what is running.  Never an all-clear."""


class StopRefused(RuntimeError):
    """A destructive request did not satisfy every guard, so nothing happened."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str = field(repr=False, default="")


Runner = Callable[[Sequence[str]], CommandResult]


@dataclass(frozen=True)
class AppRow:
    app_id: str
    description: str
    state: str
    running_tasks: int | None
    created_at: datetime | None

    @property
    def is_live(self) -> bool:
        return self.state.strip().lower() not in STOPPED_STATES


@dataclass(frozen=True)
class ContainerRow:
    container_id: str
    app_id: str
    app_name: str
    started_at: datetime | None


@dataclass(frozen=True)
class Finding:
    severity: str
    reason: str
    app_id: str
    description: str
    state: str
    role: str
    running_tasks: int | None
    deployed_age_minutes: int | None
    longest_container_minutes: int | None
    container_count: int
    detail: str
    stoppable: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "severity": self.severity,
            "reason": self.reason,
            "app_id": self.app_id,
            "description": self.description,
            "state": self.state,
            "role": self.role,
            "running_tasks": self.running_tasks,
            "deployed_age_minutes": self.deployed_age_minutes,
            "longest_container_minutes": self.longest_container_minutes,
            "container_count": self.container_count,
            "detail": self.detail,
            "stoppable": self.stoppable,
        }


@dataclass(frozen=True)
class Report:
    checked_at: datetime
    warn_minutes: int
    findings: tuple[Finding, ...]

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(item for item in self.findings if item.severity == SEVERITY_WARN)

    @property
    def exit_code(self) -> int:
        return EXIT_WARN if self.warnings else EXIT_OK

    def as_dict(self) -> dict[str, object]:
        return {
            "status": "warnings_present" if self.warnings else "no_stray_runtime_found",
            "checked_at": self.checked_at.isoformat(),
            "warn_minutes": self.warn_minutes,
            "live_app_count": len(self.findings),
            "warning_count": len(self.warnings),
            "findings": [item.as_dict() for item in self.findings],
            "coverage_limits": [
                "runtime minutes only; no price, GPU class or accrued charge is available",
                "min_containers / keep-warm settings are not exposed by modal app list",
                "a deployed app with zero tasks is reported by deployment age, not billed time",
                "only the Modal environment selected by the local profile is visible",
            ],
        }


# --------------------------------------------------------------------------
# configuration (canonical coercion seams only; no new helper is defined here)
# --------------------------------------------------------------------------

def warn_minutes_from_environment() -> int:
    """Minutes of runtime or deployment age above which an app is reported."""
    return _integer("MODAL_RUNTIME_WARN_MINUTES", 60)


def stop_enabled(environment: Mapping[str, str]) -> bool:
    """The environment-level lock on the destructive path; unset means refuse."""
    return strict_boolean(
        "MODAL_RUNTIME_STOP_ENABLED",
        environment.get("MODAL_RUNTIME_STOP_ENABLED"),
        default=False,
    )


# --------------------------------------------------------------------------
# collection
# --------------------------------------------------------------------------

def _classify_failure(result: CommandResult) -> str:
    """Pick one fixed diagnostic.  The CLI's own text is read, never emitted."""
    haystack = f"{result.stderr}\n{result.stdout}".lower()
    if any(marker in haystack for marker in _AUTH_MARKERS):
        return FAILURE_UNAUTHENTICATED
    if any(marker in haystack for marker in _NETWORK_MARKERS):
        return FAILURE_UNREACHABLE
    return FAILURE_CLI_ERROR


def default_runner(timeout_seconds: int = 60) -> Runner:
    """Invoke the local modal CLI read-only, with no shell and a bounded wait."""

    def run(args: Sequence[str]) -> CommandResult:
        candidate = PROJECT_ROOT / ".venv" / "bin" / "modal"
        executable = str(candidate) if candidate.is_file() else shutil.which("modal")
        if executable is None:
            raise ModalLookupError(FAILURE_MISSING_CLI)
        try:
            completed = subprocess.run(  # noqa: S603 - fixed argv, shell=False
                [executable, *args],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ModalLookupError(FAILURE_TIMEOUT) from error
        except OSError as error:
            raise ModalLookupError(FAILURE_MISSING_CLI) from error
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)

    return run


def _json_rows(runner: Runner, args: Sequence[str]) -> list[dict[str, object]]:
    result = runner(args)
    if result.returncode != 0:
        raise ModalLookupError(_classify_failure(result))
    try:
        payload = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError) as error:
        raise ModalLookupError(FAILURE_MALFORMED) from error
    if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
        raise ModalLookupError(FAILURE_MALFORMED)
    return payload


def _text(row: Mapping[str, object], key: str) -> str:
    value = row.get(key)
    return value.strip() if isinstance(value, str) else ""


def _moment(row: Mapping[str, object], key: str) -> datetime | None:
    """``modal`` renders timestamps as ``YYYY-MM-DD HH:MM:SS+TZ``, or omits them."""
    raw = _text(row, key)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _task_count(row: Mapping[str, object]) -> int | None:
    """``tasks`` arrives as a string in ``--json`` output; unknown stays unknown."""
    value = row.get("tasks")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def parse_app_rows(payload: Sequence[Mapping[str, object]]) -> tuple[AppRow, ...]:
    rows = []
    for row in payload:
        app_id = _text(row, "app_id")
        if not app_id:
            raise ModalLookupError(FAILURE_MALFORMED)
        rows.append(
            AppRow(
                app_id=app_id,
                description=_text(row, "description"),
                state=_text(row, "state"),
                running_tasks=_task_count(row),
                created_at=_moment(row, "created_at"),
            )
        )
    return tuple(rows)


def parse_container_rows(payload: Sequence[Mapping[str, object]]) -> tuple[ContainerRow, ...]:
    return tuple(
        ContainerRow(
            container_id=_text(row, "container_id"),
            app_id=_text(row, "app_id"),
            app_name=_text(row, "app_name"),
            started_at=_moment(row, "start_time"),
        )
        for row in payload
    )


def collect(runner: Runner) -> tuple[tuple[AppRow, ...], tuple[ContainerRow, ...]]:
    """Both reads are free listings.  Either failing is a hard failure."""
    apps = parse_app_rows(_json_rows(runner, ("app", "list", "--json")))
    containers = parse_container_rows(_json_rows(runner, ("container", "list", "--json")))
    return apps, containers


# --------------------------------------------------------------------------
# reporting
# --------------------------------------------------------------------------

def app_role(description: str) -> str:
    if description == GENERATION_APP_DESCRIPTION:
        return ROLE_GENERATION
    if description == RETIRED_APP_DESCRIPTION:
        return ROLE_RETIRED
    return ROLE_UNRECOGNIZED


def _age_minutes(moment: datetime | None, now: datetime) -> int | None:
    if moment is None:
        return None
    return max(0, int((now - moment).total_seconds() // 60))


def build_report(
    apps: Sequence[AppRow],
    containers: Sequence[ContainerRow],
    *,
    now: datetime,
    warn_minutes: int,
) -> Report:
    by_app: dict[str, list[ContainerRow]] = {}
    for container in containers:
        by_app.setdefault(container.app_id, []).append(container)

    findings: list[Finding] = []
    for app in sorted(apps, key=lambda row: (row.description, row.app_id)):
        if not app.is_live:
            continue
        mine = by_app.pop(app.app_id, [])
        deployed_age = _age_minutes(app.created_at, now)
        container_ages = [_age_minutes(item.started_at, now) for item in mine]
        known_ages = [age for age in container_ages if age is not None]
        longest = max(known_ages) if known_ages else None
        unknown_container_age = len(container_ages) != len(known_ages)
        role = app_role(app.description)

        observed = [age for age in (deployed_age, longest) if age is not None]
        over_threshold = any(age >= warn_minutes for age in observed)
        age_unknown = not observed or unknown_container_age

        if role == ROLE_GENERATION:
            severity, reason, stoppable = SEVERITY_INFO, "expected_generation_app_is_up", False
            detail = (
                "this app is supposed to be up: it serves generation and co-serves "
                + ", ".join(GENERATION_APP_COSERVED_ROUTES)
                + ". Long deployment age is normal here. Its min_containers is set at deploy "
                "time and is not visible to this tool (prepare2 deploys it with min_containers=0); "
                "any running container listed for it is a GPU billing now -- expected is not the "
                "same as free."
            )
        elif role == ROLE_RETIRED:
            severity, reason, stoppable = SEVERITY_WARN, "retired_app_is_live", False
            detail = (
                "this app is retired from normal operation and is not meant to be deployed. "
                "It is protected from --stop-app-id, so stop it deliberately by hand after "
                "confirming nothing depends on it."
            )
        elif age_unknown:
            severity, reason, stoppable = SEVERITY_WARN, "unrecognized_app_age_unknown", False
            detail = (
                "an app nobody is known to need is live, and this tool could not establish how "
                "long for. Reported rather than assumed harmless; check it by hand."
            )
        elif over_threshold:
            severity, reason, stoppable = SEVERITY_WARN, "unrecognized_app_over_threshold", True
            detail = (
                "nobody is known to need this app. An unclosed interactive or debug session "
                "bills for its whole runtime even though it makes no application calls, which "
                "is exactly how the 2026-10-05 six-hour container went unnoticed."
            )
        else:
            severity, reason, stoppable = SEVERITY_INFO, "unrecognized_app_within_threshold", False
            detail = f"live for under the {warn_minutes} minute threshold; watch it, do not act yet."

        findings.append(
            Finding(
                severity=severity,
                reason=reason,
                app_id=app.app_id,
                description=app.description or "(no description)",
                state=app.state or "(unknown)",
                role=role,
                running_tasks=app.running_tasks,
                deployed_age_minutes=deployed_age,
                longest_container_minutes=longest,
                container_count=len(mine),
                detail=detail,
                stoppable=stoppable,
            )
        )

    # A running container whose app never appeared in the listing cannot be
    # classified, so it is reported rather than dropped.
    for app_id, orphans in sorted(by_app.items()):
        ages = [age for age in (_age_minutes(item.started_at, now) for item in orphans) if age is not None]
        findings.append(
            Finding(
                severity=SEVERITY_WARN,
                reason="container_without_listed_app",
                app_id=app_id,
                description=orphans[0].app_name or "(no description)",
                state="(not in app list)",
                role=ROLE_UNRECOGNIZED,
                running_tasks=len(orphans),
                deployed_age_minutes=None,
                longest_container_minutes=max(ages) if ages else None,
                container_count=len(orphans),
                detail=(
                    "containers are running for an app that did not appear in the app listing. "
                    "This tool cannot classify them, so it reports instead of acting."
                ),
                stoppable=False,
            )
        )
    return Report(checked_at=now, warn_minutes=warn_minutes, findings=tuple(findings))


def _minutes(value: int | None) -> str:
    return "unknown" if value is None else f"{value} min"


def render_text(report: Report) -> str:
    lines = [
        f"Modal runtime cost check -- threshold {report.warn_minutes} min",
        f"checked at {report.checked_at.isoformat()}",
        "",
    ]
    if not report.findings:
        lines.append("No live Modal apps and no running containers in this environment.")
    for finding in report.findings:
        label = "WARN" if finding.severity == SEVERITY_WARN else "ok  "
        lines.append(f"{label}  {finding.description}  [{finding.app_id}]  state={finding.state}")
        lines.append(
            f"        tasks={'unknown' if finding.running_tasks is None else finding.running_tasks}"
            f"  containers={finding.container_count}"
            f"  deployed={_minutes(finding.deployed_age_minutes)}"
            f"  longest container={_minutes(finding.longest_container_minutes)}"
        )
        lines.append(f"        {finding.reason}: {finding.detail}")
        if finding.stoppable:
            lines.append(
                "        to stop it: MODAL_RUNTIME_STOP_ENABLED=true "
                f"check_modal_runtime_cost.py --stop-app-id {finding.app_id} "
                f'--confirm-description "{finding.description}"'
            )
        lines.append("")
    lines.append(
        f"verdict: {len(report.warnings)} warning(s) across {len(report.findings)} live app(s)"
        if report.warnings
        else "verdict: no stray runtime found"
    )
    lines.append(
        "limits: runtime minutes only -- no price, no GPU class, and min_containers/keep-warm "
        "settings are not visible to this tool. A deployed app with zero tasks is reported by "
        "deployment age, which is not billed time."
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------
# the guarded destructive path
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class StopPlan:
    app_id: str
    description: str
    argv: tuple[str, ...]


def plan_stop(
    report: Report,
    *,
    app_id: str,
    confirm_description: str | None,
    enabled: bool,
) -> StopPlan:
    """Vet a stop request.  Every guard must hold; otherwise nothing happens."""
    if not enabled:
        raise StopRefused(
            "refusing to stop anything: MODAL_RUNTIME_STOP_ENABLED is not true. "
            "The read-only report above is the whole output."
        )
    if not APP_ID_PATTERN.fullmatch(app_id):
        raise StopRefused(
            "refusing to stop anything: --stop-app-id must be one literal Modal app id "
            "(ap-...). An app name, a wildcard, a comma list or 'all' is never accepted."
        )
    if not confirm_description or not confirm_description.strip():
        raise StopRefused(
            "refusing to stop anything: --confirm-description must repeat the app's live "
            "description exactly, so that one wrong id cannot stop a different app."
        )
    matches = [item for item in report.findings if item.app_id == app_id]
    if not matches:
        raise StopRefused(
            f"refusing to stop anything: {app_id} is not a live app in this listing. "
            "A stale id in a script can never resolve to whatever happens to be running."
        )
    target = matches[0]
    if target.description != confirm_description:
        raise StopRefused(
            f"refusing to stop anything: --confirm-description does not match the live "
            f"description of {app_id}."
        )
    if target.description in PROTECTED_DESCRIPTIONS:
        raise StopRefused(
            f"refusing to stop anything: {target.description} is protected. "
            f"{GENERATION_APP_DESCRIPTION} also co-serves "
            + ", ".join(GENERATION_APP_COSERVED_ROUTES)
            + f"; {RETIRED_APP_DESCRIPTION} is retired and must be handled by hand."
        )
    if not target.stoppable:
        raise StopRefused(
            f"refusing to stop anything: {app_id} is not flagged as an unrecognized app over "
            f"the {report.warn_minutes} minute threshold ({target.reason}). This tool can only "
            "stop what its own read-only report already warned about."
        )
    return StopPlan(app_id=app_id, description=target.description, argv=("app", "stop", app_id, "-y"))


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_modal_runtime_cost.py",
        description=(
            "Report deployed Modal apps, their running containers and their ages, and warn "
            "when something nobody needs has been up past the threshold. Read-only with no "
            "arguments."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Emit the report as JSON.")
    # append (not store) so that a second occurrence is an error instead of a
    # silent last-one-wins, and so the default of "no target" is unambiguous.
    parser.add_argument(
        "--stop-app-id",
        action="append",
        default=None,
        metavar="ap-XXXX",
        help=(
            "Stop exactly one named Modal app id. Requires MODAL_RUNTIME_STOP_ENABLED=true "
            "and a matching --confirm-description. Never accepts a name, wildcard or list."
        ),
    )
    parser.add_argument(
        "--confirm-description",
        default=None,
        metavar="NAME",
        help="The live description of --stop-app-id, repeated exactly.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    now: datetime | None = None,
    environment: Mapping[str, str] | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    environment = os.environ if environment is None else environment
    run = runner if runner is not None else default_runner()
    moment = now if now is not None else datetime.now(timezone.utc)

    try:
        warn_minutes = warn_minutes_from_environment()
    except RuntimeError as error:
        print(f"CANNOT CHECK: {error}", file=sys.stderr)
        return EXIT_CANNOT_LOOK

    try:
        apps, containers = collect(run)
    except ModalLookupError as error:
        # Never "nothing is running": the tool could not look, and says so.
        print(f"CANNOT CHECK: {error}", file=sys.stderr)
        print(
            "This is NOT an all-clear. Nothing was verified, so a container may be billing "
            "right now. Fix credentials or connectivity and run this again.",
            file=sys.stderr,
        )
        return EXIT_CANNOT_LOOK

    report = build_report(apps, containers, now=moment, warn_minutes=warn_minutes)
    print(json.dumps(report.as_dict(), indent=2, sort_keys=True) if args.json else render_text(report))

    targets = args.stop_app_id or []
    if not targets:
        return report.exit_code
    if len(targets) > 1:
        print(
            "refusing to stop anything: --stop-app-id was given more than once. "
            "This tool stops at most one explicitly named app per run.",
            file=sys.stderr,
        )
        return EXIT_CANNOT_LOOK

    try:
        plan = plan_stop(
            report,
            app_id=targets[0].strip(),
            confirm_description=args.confirm_description,
            enabled=stop_enabled(environment),
        )
    except (StopRefused, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return EXIT_CANNOT_LOOK

    print(f"stopping {plan.description} [{plan.app_id}]", file=sys.stderr)
    try:
        result = run(plan.argv)
    except ModalLookupError as error:
        print(f"stop failed: {error}", file=sys.stderr)
        return EXIT_CANNOT_LOOK
    if result.returncode != 0:
        print(f"stop failed: {_classify_failure(result)}", file=sys.stderr)
        return EXIT_CANNOT_LOOK
    print(f"stopped {plan.description} [{plan.app_id}]", file=sys.stderr)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
