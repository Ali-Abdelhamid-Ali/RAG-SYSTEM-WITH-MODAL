"""Deploy, locate and stop the GPU capacity-experiment app (plan 2026-11-24, Part 6).

The experiment runs the same serving module as production under its own Modal
app, ``rag-query-path-inference-exp``, so a trial profile never replaces the
app students use.  Its floor is forced to zero and its ceiling to one
container, whatever the profile or the shell says.

    MODAL_PROFILE=<account> python -m tools.dev.gpu_experiment plan   --profile burst-3500 --set sglang_enable_cache_report=true
    MODAL_PROFILE=<account> python -m tools.dev.gpu_experiment deploy --profile burst-3500 --set ... --yes
    MODAL_PROFILE=<account> python -m tools.dev.gpu_experiment url
    MODAL_PROFILE=<account> python -m tools.dev.gpu_experiment stop --yes

``deploy`` and a cold start bill GPU time: run it only on the owner's order,
then ``tools/check_modal_runtime_cost.py``.  ``plan`` contacts nothing.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence

from scr.gpu_modal.query_path_inference.config import EXPERIMENT_MODAL_APP_NAME, QueryPathSettings
from scr.gpu_modal.query_path_inference.profiles import profile_environment

DEPLOY_MODULE = "scr.gpu_modal.query_path_inference.deployment"
SERVER_CLASS = "QueryPathServer"
ENV_PREFIX = "RAG_QUERY_"
SCALEDOWN_WINDOW_SECONDS = 300
DEPLOY_TIMEOUT_SECONDS = 1800

#: Always applied last: the experiment can never hold a warm GPU or scale out.
FORCED = {
    "MODAL_APP_NAME": EXPERIMENT_MODAL_APP_NAME,
    "ALLOW_SCALE_TO_ZERO": "true",
    "MIN_CONTAINERS": "0",
    "MAX_CONTAINERS": "1",
    "BUFFER_CONTAINERS": "0",
    "SCALEDOWN_WINDOW_SECONDS": str(SCALEDOWN_WINDOW_SECONDS),
}


class ExperimentError(ValueError):
    """A request the tool refuses before contacting Modal."""


def parse_overrides(pairs: Sequence[str]) -> dict[str, str]:
    """``field=value`` pairs as ``RAG_QUERY_*`` variables; a forced field is refused."""

    overrides: dict[str, str] = {}
    for pair in pairs:
        field, sep, value = pair.partition("=")
        field = field.strip().lower()
        if not sep or not field:
            raise ExperimentError(f"expected field=value, got {pair!r}")
        if field not in QueryPathSettings.model_fields:
            raise ExperimentError(f"unknown setting: {field}")
        if field.upper() in FORCED:
            raise ExperimentError(f"{field} is fixed for the experiment app")
        overrides[f"{ENV_PREFIX}{field.upper()}"] = value.strip()
    return overrides


def experiment_environment(base: Mapping[str, str], profile: str, overrides: Mapping[str, str]) -> dict[str, str]:
    """The deploy env: the shell without stray ``RAG_QUERY_*``, then profile, overrides and the forced bounds."""

    environment = {key: value for key, value in base.items() if not key.startswith(ENV_PREFIX)}
    environment.update(profile_environment(profile))
    environment.update(overrides)
    environment.update({f"{ENV_PREFIX}{key}": value for key, value in FORCED.items()})
    settings = QueryPathSettings.from_env(environment)
    if (settings.modal_app_name, settings.min_containers, settings.max_containers) != (EXPERIMENT_MODAL_APP_NAME, 0, 1):
        raise ExperimentError("the experiment app must deploy at min=0, max=1 under its own name")
    return environment


def deploy_command() -> list[str]:
    return [sys.executable, "-m", "modal", "deploy", "-m", DEPLOY_MODULE, "--name", EXPERIMENT_MODAL_APP_NAME]


def stop_command() -> list[str]:
    return [sys.executable, "-m", "modal", "app", "stop", "--yes", EXPERIMENT_MODAL_APP_NAME]


def _require_account(environ: Mapping[str, str]) -> None:
    if not environ.get("MODAL_PROFILE"):
        raise ExperimentError("set MODAL_PROFILE to the account explicitly")


def _summary(environment: Mapping[str, str]) -> str:
    lines = [f"app: {EXPERIMENT_MODAL_APP_NAME} (min 0, max 1)"]
    lines += [f"  {key}={value}" for key, value in sorted(environment.items()) if key.startswith(ENV_PREFIX)]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    environ = dict(os.environ if environ is None else environ)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "deploy"):
        sub = commands.add_parser(name)
        sub.add_argument("--profile", required=True)
        sub.add_argument("--set", action="append", default=[], metavar="FIELD=VALUE")
        if name == "deploy":
            sub.add_argument("--yes", action="store_true")
    commands.add_parser("url")
    stop = commands.add_parser("stop")
    stop.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.command in ("plan", "deploy"):
            environment = experiment_environment(environ, args.profile, parse_overrides(args.set))
            print(_summary(environment))
            if args.command == "plan":
                return 0
            _require_account(environ)
            if not args.yes:
                print("refused: deploy bills GPU time; pass --yes on the owner's order", file=sys.stderr)
                return 2
            return subprocess.run(deploy_command(), env=environment, timeout=DEPLOY_TIMEOUT_SECONDS, check=False).returncode
        _require_account(environ)
        if args.command == "url":
            import modal

            print(modal.Server.from_name(EXPERIMENT_MODAL_APP_NAME, SERVER_CLASS).get_url())
            return 0
        if not args.yes:
            print("refused: pass --yes to stop the experiment app", file=sys.stderr)
            return 2
        return subprocess.run(stop_command(), env=environ, check=False).returncode
    except ExperimentError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
