"""Bounded Press-only metadata reader. Default CLI prints the review spec."""
import argparse
import contextlib
from datetime import timedelta
import importlib
import json
import os
from pathlib import Path
import re
import signal

SITE = "press.albasarcamp.org"
SITES = Path("/home/frappe/press-platform/sites")
GROUP = "bench-0004"
BENCH = "bench-0004-000027-erp"
FIELDS = {
    "Release Group": ("name", "enabled", "build_server"),
    "Bench": ("name", "group", "server", "candidate", "build", "status", "docker_image"),
    "Release Group App": ("idx", "app", "source", "enable_auto_deploy", "pin_to_deployed_release"),
    "Bench App": ("idx", "app", "source", "release", "hash"),
    "App Source": ("name", "app", "repository_owner", "repository", "branch", "enabled"),
    "App Release": ("name", "app", "source", "hash"),
    "Deploy Candidate": ("name", "group", "intel_build", "arm_build"),
    "Deploy Candidate App": ("idx", "app", "source", "release", "hash"),
    "Deploy Candidate Build": ("name", "group", "deploy_candidate", "build_server", "platform", "status", "docker_image", "docker_image_id", "docker_image_repository", "docker_image_tag"),
    "Server": ("name", "platform", "status", "use_for_build", "halt_agent_jobs", "stop_deployments"),
}
ID = re.compile(r"[A-Za-z0-9_.@ -]{1,140}\Z")
TEXT = re.compile(r"[A-Za-z0-9_./:@+ -]{0,320}\Z")


class Refused(RuntimeError):
    """Safe refusal; never report framework exception text."""


def require(condition):
    if not condition:
        raise Refused("bounded_metadata_refused")


def normalize(doctype, row):
    require(isinstance(row, dict) and set(row) == set(FIELDS[doctype]))
    for key, value in row.items():
        require(value is None or type(value) in (str, int, bool))
        if isinstance(value, str):
            require(TEXT.fullmatch(value) is not None)
        if key == "hash" and value:
            require(re.fullmatch(r"[0-9a-f]{40}", value) is not None)
    return dict(row)


def exact(frappe, doctype, name):
    require(isinstance(name, str) and ID.fullmatch(name) is not None)
    row = frappe.db.get_value(doctype, name, list(FIELDS[doctype]), as_dict=True)
    require(row is not None)
    result = normalize(doctype, dict(row))
    require(result["name"] == name)
    return result


def bounded(frappe, doctype, filters, cap, order="name", recent_only=False):
    rows = frappe.get_all(doctype, filters=filters, fields=list(FIELDS[doctype]),
                          limit_page_length=cap if recent_only else cap + 1, order_by=order)
    require(isinstance(rows, list) and len(rows) <= cap)
    return [normalize(doctype, dict(row)) for row in rows]


def children(frappe, doctype, parent, parenttype):
    return bounded(frappe, doctype, {"parent": parent, "parenttype": parenttype,
                                   "parentfield": "apps"}, 16, "idx")


def collect(frappe):
    result = {"release_group": exact(frappe, "Release Group", GROUP),
              "bench": exact(frappe, "Bench", BENCH)}
    require(result["bench"]["group"] == GROUP)
    result["group_apps"] = children(frappe, "Release Group App", GROUP, "Release Group")
    result["bench_apps"] = children(frappe, "Bench App", BENCH, "Bench")
    require(len(result["bench_apps"]) == 15)
    candidate = exact(frappe, "Deploy Candidate", result["bench"]["candidate"])
    require(candidate["group"] == GROUP)
    result["candidate"] = candidate
    result["candidate_apps"] = children(frappe, "Deploy Candidate App", candidate["name"], "Deploy Candidate")
    result["sources"] = bounded(frappe, "App Source", {"app": "raven_chat_bridge"}, 4)
    result["source_releases"] = {
        row["name"]: bounded(frappe, "App Release", {"source": row["name"], "app": "raven_chat_bridge"}, 5, "creation desc", recent_only=True)
        for row in result["sources"]}
    result["eligible_build_servers"] = bounded(frappe, "Server", {
        "use_for_build": 1, "status": "Active", "platform": "x86_64"}, 12)
    cutoff = frappe.utils.now_datetime() - timedelta(hours=4)
    result["active_builds"] = bounded(frappe, "Deploy Candidate Build", {
        "modified": [">", cutoff], "status": ["in", ["Draft", "Scheduled", "Pending", "Preparing", "Running"]]}, 12, "modified desc")
    build_ids = sorted({value for value in (result["bench"]["build"], candidate["intel_build"], candidate["arm_build"]) if value})
    require(len(build_ids) <= 3)
    result["candidate_builds"] = [exact(frappe, "Deploy Candidate Build", name) for name in build_ids]
    return result


def spec():
    return {"mode": "REVIEW_ONLY_NO_FRAPPE_IMPORT", "site": SITE, "sites_path": str(SITES),
            "group": GROUP, "bench": BENCH, "fields": FIELDS,
            "caps": {"sources": 4, "releases_per_source": 5, "apps": 16, "active_builds_4h": 12, "build_servers": 12, "candidate_builds": 3},
            "query_limits": {"sources": 5, "releases_per_source_recent_only": 5, "apps": 17, "active_builds_4h": 13, "build_servers": 13},
            "overflow": "Fixed one sentinel row; STOP above cap, no automatic expansion", "timeout_seconds": 60,
            "forbidden": ["University DB", "manual SQL", "configuration reads", "credentials", "get_doc", "controller methods", "write hooks", "insert", "save", "commit"],
            "mutations": "NOT_IMPLEMENTED_REQUIRES_RUNTIME_FACTS_AND_REVIEW"}


def run_read(frappe):
    initialized = False
    attempted_connection = False
    result = {"status": "STOP", "rollback_proven": False, "destroy_proven": False}
    with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            initialized = True
            frappe.init(site=SITE, sites_path=str(SITES))
            attempted_connection = True
            frappe.connect()
            frappe.set_user("Administrator")
            result["metadata"] = collect(frappe)
            result["status"] = "READ_ONLY_COMPLETE_NOT_DEPLOY_APPROVAL"
        except BaseException as error:
            result["errorclass"] = type(error).__name__
        finally:
            if attempted_connection:
                try:
                    frappe.db.rollback()
                    result["rollback_proven"] = True
                except BaseException:
                    result["status"] = "STOP"
            if initialized:
                try:
                    frappe.destroy()
                    result["destroy_proven"] = True
                except BaseException:
                    result["status"] = "STOP"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-readonly", action="store_true")
    parser.add_argument("--reviewed-spec", action="store_true")
    args = parser.parse_args(argv)
    if not args.execute_readonly:
        print(json.dumps(spec(), sort_keys=True))
        return 0
    require(args.reviewed_spec and Path.cwd().resolve() == SITES)
    def timeout(*_):
        raise TimeoutError()
    previous = signal.signal(signal.SIGALRM, timeout)
    signal.alarm(60)
    try:
        result = run_read(importlib.import_module("frappe"))
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "READ_ONLY_COMPLETE_NOT_DEPLOY_APPROVAL" else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused:
        print('{"status":"STOP","errorclass":"Refused"}')
        raise SystemExit(2)
