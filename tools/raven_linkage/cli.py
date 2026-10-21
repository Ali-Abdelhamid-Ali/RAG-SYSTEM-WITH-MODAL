"""Shared CLI. Use python -m tools.raven_linkage.<command>."""

from __future__ import annotations

import argparse
import json
import os
import sys

from tools.raven_linkage.client import Client, LinkageError, load_token, read_json
from tools.raven_linkage.core import STATUS_METHOD, apply, collect, managed, plan, snapshot, verify_config, verify_students
from tools.raven_linkage.fixtures import FixtureClient


def main(command: str, argv=None) -> int:
    parser = argparse.ArgumentParser(description=f"Raven A0 {command}; no credentials or message bodies are printed")
    parser.add_argument("--site", default=os.environ.get("RAVEN_SITE_URL"))
    parser.add_argument("--token-file", default=os.environ.get("RAVEN_SITE_TOKEN_FILE"))
    parser.add_argument("--bot-name", default="University Study Assistant")
    parser.add_argument("--fixture", help="synthetic JSON fixture; no network, in-memory changes only")
    if command == "plan":
        parser.add_argument("--dry-run", action="store_true", help="plan is always read-only")
    if command == "apply":
        parser.add_argument("--yes", action="store_true", help="apply the freshly read plan")
    if command == "verify":
        parser.add_argument("--samples", required=True, help="JSON with student_roles and two existing student DM/message samples")
        parser.add_argument("--student-a-token-file", default=os.environ.get("RAVEN_STUDENT_A_TOKEN_FILE"))
        parser.add_argument("--student-b-token-file", default=os.environ.get("RAVEN_STUDENT_B_TOKEN_FILE"))
    args = parser.parse_args(argv)
    try:
        if command == "apply" and not args.yes:
            raise LinkageError("apply_requires_yes")
        if args.fixture:
            api = FixtureClient(read_json(args.fixture))
        else:
            if not args.site:
                raise LinkageError("site_required")
            api = Client(args.site, load_token("RAVEN_SITE_TOKEN", args.token_file))
        if command == "apply":
            # Emit a safe diff before the first mutation, even if a later write fails.
            changes, blockers = plan(collect(api, args.bot_name), args.bot_name)
            print(json.dumps({"plan": [change.safe() for change in changes], "blockers": blockers}), flush=True)
            result = apply(api, args.bot_name)
        else:
            state = collect(api, args.bot_name)
            if command == "snapshot":
                result = snapshot(state, args.bot_name)
            elif command == "plan":
                changes, blockers = plan(state, args.bot_name)
                print(json.dumps({"dry_run": True, "changes": [change.safe() for change in changes], "blockers": blockers}, sort_keys=True))
                return 1 if blockers else 0
            else:
                if args.fixture:
                    raise LinkageError("verify_requires_live_student_credentials")
                samples = read_json(args.samples)
                status = api.method(STATUS_METHOD, bot_name=args.bot_name)
                if not isinstance(status, dict):
                    raise LinkageError("runtime_evidence_invalid")
                failures = verify_config(state, args.bot_name, status)
                pending = []
                bots = [bot for bot in state.bots if managed(bot, args.bot_name)]
                if len(bots) == 1 and bots[0].get("raven_user"):
                    students = [Client(args.site, load_token(env, file)) for env, file in (
                        ("RAVEN_STUDENT_A_TOKEN", args.student_a_token_file), ("RAVEN_STUDENT_B_TOKEN", args.student_b_token_file))]
                    failures.extend(verify_students(api, students, samples["students"], bots[0], samples["student_roles"],
                        pending=pending))
                print(json.dumps({"verified": not failures, "failures": sorted(set(failures)),
                                  "pending": sorted(set(pending))}))
                return 1 if failures else 0
        print(json.dumps(result, sort_keys=True))
        return 0
    except LinkageError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # Do not serialize exception text, URLs, paths, credentials or remote bodies.
        print(json.dumps({"error": "input_or_schema_error"}), file=sys.stderr)
        return 2
