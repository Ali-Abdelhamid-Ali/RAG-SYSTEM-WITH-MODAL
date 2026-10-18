"""Execute a digest-pinned operator plan; never infer a Press mutation API.

The plan contains source-reviewed REST bindings, exact read assertions, and
external evidence gates. HTTP replies, credentials and request bodies never
enter the journal or error output. Fixture transports are read-only.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib import error, parse, request

SITE = "motc.albasarcamp.org"
APP = "raven_chat_bridge"
GIB = 1024 ** 3
FORWARD = (
    "backup-baseline", "ai-off", "isolate-legacy", "configure-bench",
    "app-source", "app-release", "group-app", "candidate", "build",
    "rehearsal", "backup-site", "deploy", "install-app", "migrate", "postflight",
)
REVERSE = ("ai-off", "backup-site", "schema-compatible", "rollback-candidate", "postflight")
GATES = {"backup-baseline", "isolate-legacy", "configure-bench", "rehearsal", "schema-compatible", "postflight", "app-source", "app-release", "candidate", "build", "deploy", "rollback-candidate"}
DOCTYPES = {"App Source", "App Release", "Release Group", "Bench", "Site", "Deploy Candidate", "Deploy Candidate Build", "Agent Job", "Site Backup", "Deploy", "Site Config", "Release Group App", "Bench App"}
METHODS = {
    "press.api.bench.add_app", "press.api.bench.create_deploy_candidate", "press.api.site.backup", "press.api.site.install_app",
    "press.api.site.migrate", "press.api.site.update_config", "press.api.site.update",
}
READ_METHODS = {
    "press.api.site.installed_apps", "press.api.site.backups", "press.api.bench.apps",
    "press.api.bench.candidate", "press.api.bench.jobs", "press.api.server.usage",
}
STEP_ENDPOINTS = {
    "backup-baseline": {"/api/method/press.api.site.backup"},
    "ai-off": {"/api/method/press.api.site.update_config"},
    "app-source": {"/api/resource/App Source"},
    "app-release": {"/api/resource/App Release"},
    "group-app": {"/api/method/press.api.bench.add_app", "/api/resource/Release Group"},
    "candidate": {"/api/resource/Deploy Candidate", "/api/method/press.api.bench.create_deploy_candidate"},
    "build": {"/api/resource/Deploy Candidate Build"},
    "backup-site": {"/api/method/press.api.site.backup"},
    "deploy": {"/api/resource/Deploy", "/api/method/press.api.site.update"},
    "install-app": {"/api/method/press.api.site.install_app"},
    "migrate": {"/api/method/press.api.site.migrate"},
    "rollback-candidate": {"/api/resource/Deploy"},
}
OFF_FLAGS = ("raven_chat_bridge_enabled", "assistant_generation_enabled", "assistant_library_push_enabled", "assistant_view_enabled")


class Refused(RuntimeError):
    """Only fixed, non-sensitive codes are raised."""


def require(ok, code):
    if not ok:
        raise Refused(code)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def load_json(path):
    require(Path(path).stat().st_size <= 2 * 1024 * 1024, "file_too_large")
    return json.loads(Path(path).read_text(encoding="utf-8"))


def fresh(value, now=None):
    if not isinstance(value, str):
        return False
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        age = ((now or datetime.now(timezone.utc)) - stamp).total_seconds()
        return stamp.tzinfo is not None and -30 <= age <= 300
    except (TypeError, ValueError):
        return False


def contains(actual, expected):
    """Objects are projections; lists are exact (including length and order)."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and contains(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(contains(a, e) for a, e in zip(actual, expected, strict=True))
    return type(actual) is type(expected) and actual == expected


def validate_request(req, *, write=False):
    require(isinstance(req, dict) and set(req) <= {"method", "path", "params", "body"}, "request_shape")
    require(req.get("method") in (("POST", "PUT") if write else ("GET",)), "request_method")
    path = req.get("path", "")
    require(isinstance(path, str) and not any(c in path for c in ("?", "#", "\\", "\r", "\n")), "request_path")
    parts = path.split("/")
    if path.startswith("/api/resource/"):
        require(len(parts) in (4, 5) and parse.unquote(parts[3]) in DOCTYPES, "resource_scope")
        require(all(parse.unquote(p) not in (".", "..") and "/" not in parse.unquote(p) for p in parts[3:]), "resource_path")
    else:
        require(path.startswith("/api/method/press.api.") and len(parts) == 4, "method_scope")
        require(parts[-1] in (METHODS if write else READ_METHODS), "mutation_not_allowlisted" if write else "read_method_not_allowlisted")
    require(not write or "params" not in req, "write_query_refused")


def validate_plan(plan):
    require(isinstance(plan, dict), "plan_shape")
    require(plan.get("version") == 1 and plan.get("site") == SITE, "plan_identity")
    for key in ("group", "bench", "server", "previous_candidate", "target_candidate"):
        require(isinstance(plan.get(key), str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,140}", plan[key]), "identity_shape")
    require(re.fullmatch(r"[0-9a-f]{40}", plan.get("export_commit", "")), "export_pin")
    require(re.fullmatch(r"[0-9a-f]{64}", plan.get("export_manifest_sha256", "")), "export_provenance")
    require(re.fullmatch(r"[0-9a-f]{40}", plan.get("press_commit", "")), "press_pin")
    sequence = REVERSE if plan.get("direction") == "rollback" else FORWARD
    require(plan.get("direction") in ("forward", "rollback"), "plan_direction")
    require([s.get("id") for s in plan.get("steps", [])] == list(sequence), "incomplete_sequence")
    require(set(plan.get("reads", {})) == {"bench", "site", "sources", "workers"}, "preflight_reads")
    for read in plan["reads"].values():
        validate_request(read)
    # Plans are metadata only. Deny credentials and executable shell payloads.
    def metadata_keys(value):
        if isinstance(value, dict):
            for key, child in value.items():
                yield key.lower()
                yield from metadata_keys(child)
        elif isinstance(value, list):
            for child in value:
                yield from metadata_keys(child)
    require(not any(any(v in key for v in ("authorization", "api_secret", "password", "private_key", "token_secret", "shell_command")) for key in metadata_keys(plan)), "secret_or_shell_in_plan")
    for step in plan["steps"]:
        require(step.get("kind") in ("gate", "rest"), "step_kind")
        if step["kind"] == "gate":
            require(step["id"] in GATES, "unexpected_manual_gate")
            require(isinstance(step.get("action"), str) and 1 <= len(step["action"]) <= 500, "gate_action_required")
            continue
        require(step.get("before") and step.get("after"), "read_first_required")
        for check in step["before"] + step["after"]:
            require(set(check) == {"request", "expect"} and check["expect"] not in ({}, [], None), "empty_assertion")
            validate_request(check["request"])
        validate_request(step["request"], write=True)
        validate_mutation_scope(plan, step)
    require(plan["steps"][0]["id"] in ("backup-baseline", "ai-off"), "backup_order")


def validate_mutation_scope(plan, step):
    req = step["request"]
    body = req.get("body", {})
    require(isinstance(body, dict), "body_shape")
    path = parse.unquote(req["path"])
    endpoint = "/".join(path.split("/")[:4]) if path.startswith("/api/resource/") else path
    require(endpoint in STEP_ENDPOINTS.get(step["id"], set()), "step_endpoint_mismatch")
    require(req["method"] == ("PUT" if endpoint == "/api/resource/Release Group" else "POST"), "step_http_method")
    if step["id"] in ("backup-baseline", "backup-site"):
        require(body.get("with_files") is True, "backup_files_required")
    identity = {SITE, APP, plan["group"], plan["bench"], plan["target_candidate"], plan["previous_candidate"]}
    identity.update(plan.get("owned_documents", []))
    if path.startswith("/api/resource/"):
        dt = path.split("/")[3]
        require(dt in {"App Source", "App Release", "Release Group", "Deploy Candidate", "Deploy Candidate Build", "Deploy"}, "write_resource_scope")
        if req["method"] == "PUT":
            require(path.split("/")[-1] in identity, "write_document_scope")
        require(dt != "Release Group" or (req["method"] == "PUT" and path.endswith("/" + plan["group"])), "group_scope")
        if dt == "App Source":
            require(body.get("app") == APP and body.get("repository_url") == plan["export_repository"] and body.get("branch") == plan["export_branch"], "source_scope")
        if dt == "App Release":
            require(body.get("app") == APP and body.get("hash") == plan["export_commit"] and body.get("source") in plan.get("owned_documents", []), "release_pin")
        if dt == "Deploy":
            wanted = plan["previous_candidate"] if plan["direction"] == "rollback" else plan["target_candidate"]
            require(body.get("group") == plan["group"] and body.get("candidate") == wanted and body.get("benches") == [{"server": plan["server"]}], "deploy_scope")
        if dt == "Deploy Candidate":
            require(body.get("apps") and all(r.get("release") and re.fullmatch(r"[0-9a-f]{40}", r.get("hash", "")) for r in body["apps"]), "candidate_pins_required")
        if dt == "Deploy Candidate Build":
            require(body.get("deploy_candidate") == plan["target_candidate"] and body.get("build_server") == plan.get("builder", plan["server"]) and body.get("platform") == "x86_64", "builder_scope")
        if dt.startswith("Deploy Candidate"):
            require(body.get("group") == plan["group"] and not body.get("deploy_after_build") and not body.get("patch_build"), "build_isolation")
    else:
        method = path.split("/")[-1]
        if method.startswith("press.api.site."):
            require(body.get("name") == SITE, "site_scope")
        elif method.startswith("press.api.bench."):
            require(body.get("name") == plan["group"], "group_scope")
            if method == "press.api.bench.add_app":
                require(body.get("app") == APP and body.get("source") in plan.get("owned_documents", []), "group_app_scope")
            if method == "press.api.bench.create_deploy_candidate":
                require(body.get("apps_to_ignore") and all(r.get("release") for r in body["apps_to_ignore"]), "candidate_pins_required")
        if method == "press.api.site.update":
            require(not body.get("skip_backups") and not body.get("skip_failing_patches"), "update_checks_required")
    if step["id"] == "ai-off":
        require(path.endswith("press.api.site.update_config"), "ai_off_method")
        rows = body.get("config", [])
        require({r.get("key") for r in rows} == set(OFF_FLAGS) and all(r.get("value") is False and r.get("type") == "Boolean" for r in rows), "ai_off_flags")
    if step["id"] == "install-app":
        require(path.endswith("press.api.site.install_app") and body.get("app") == APP, "install_scope")
    if step["id"] == "migrate":
        require(path.endswith("press.api.site.migrate") and body.get("skip_failing_patches", False) is False, "migrate_scope")
    if step["id"] == "rollback-candidate":
        require(path == "/api/resource/Deploy" and body.get("candidate") == plan["previous_candidate"], "rollback_scope")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002 - urllib override signature
        raise Refused("redirect_refused")


class Press:
    def __init__(self, base_url, token_file=None):
        url = parse.urlsplit(base_url)
        require(url.scheme == "https" and url.hostname and not url.username and not url.password and url.path in ("", "/") and not url.query and not url.fragment, "https_origin_required")
        self.base_url = base_url.rstrip("/")
        if token_file:
            fd = os.open(token_file, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) & 0o077 == 0 and info.st_size <= 4096, "private_token_file_required")
                self.token = os.read(fd, 4097).decode().strip()
            finally:
                os.close(fd)
        else:
            self.token = os.environ.get("PRESS_API_TOKEN", "").strip()
        require(bool(re.fullmatch(r"[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+", self.token)), "token_required")
        self.opener = request.build_opener(NoRedirect())

    def call(self, req):
        validate_request(req, write=req["method"] != "GET")
        url = self.base_url + req["path"]
        if req.get("params"):
            params = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in req["params"].items()}
            url += "?" + parse.urlencode(params)
        body = json.dumps(req["body"]).encode() if "body" in req else None
        http = request.Request(url, data=body, method=req["method"], headers={"Authorization": "token " + self.token, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with self.opener.open(http, timeout=20) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
                require(len(raw) <= 2 * 1024 * 1024, "response_too_large")
                result = json.loads(raw)
                require(isinstance(result, dict) and not any(k in result for k in ("exc", "exception", "exc_type")), "press_error")
                return result
        except (error.URLError, OSError, ValueError):
            raise Refused("press_request_failed") from None


class Fixture:
    """Sanitized recorded responses keyed by a canonical GET request hash."""
    def __init__(self, data):
        self.responses = data["responses"]

    def call(self, req):
        require(req["method"] == "GET", "fixture_write_refused")
        require(digest(req) in self.responses, "fixture_read_missing")
        return self.responses[digest(req)]


def preflight(plan, api, evidence, now=None):
    """Disk numbers come from a fresh, host-side df record, not stale counters.

    Press usage(name) exposes used GiB, but total_resource is not whitelisted
    on this version. Do not invent an endpoint or infer free bytes from it.
    """
    data = {name: api.call(req) for name, req in plan["reads"].items()}
    require(all(isinstance(v, dict) for v in data.values()), "metadata_response_shape")
    checks = {}
    checks["bench_binding"] = contains(data["bench"], {"data": [{"name": plan["bench"], "group": plan["group"], "candidate": plan.get("current_candidate", plan["previous_candidate"])}]})
    checks["site_binding"] = contains(data["site"], {"data": [{"name": SITE, "bench": plan["bench"]}]})
    checks["fresh_inventory"] = evidence.get("subject") == plan["export_commit"] and fresh(evidence.get("collected_at"), now)
    disk = evidence.get("disk", {})
    require(isinstance(disk, dict), "disk_shape")
    total, free, peak = disk.get("total_bytes"), disk.get("free_bytes"), disk.get("build_peak_bytes")
    valid = all(type(v) is int and v >= 0 for v in (total, free, peak)) and total > 0 and free <= total
    checks["disk_build_gate"] = bool(valid and disk.get("server") == plan["server"] and (total - free) * 100 <= total * 75 and free >= max(100 * GIB, 2 * peak + 20 * GIB))
    if plan.get("builder", plan["server"]) != plan["server"]:
        bd = evidence.get("builder_disk", {})
        require(isinstance(bd, dict), "builder_disk_shape")
        bt, bf, bp = bd.get("total_bytes"), bd.get("free_bytes"), bd.get("build_peak_bytes")
        valid_builder = all(type(v) is int and v >= 0 for v in (bt, bf, bp)) and bt > 0 and bf <= bt
        checks["builder_disk_gate"] = bool(valid_builder and bd.get("server") == plan["builder"] and (bt - bf) * 100 <= bt * 75 and bf >= max(100 * GIB, 2 * bp + 20 * GIB))
    workers = data["workers"].get("data", [])
    checks["worker_inventory"] = isinstance(workers, list) and len(workers) == 1 and isinstance(workers[0], dict) and workers[0].get("name") == plan["group"] and isinstance(workers[0].get("common_site_config"), str)
    sources = data["sources"].get("data")
    checks["source_inventory"] = isinstance(sources, list) and len(sources) <= 4 and all(isinstance(s, dict) and s.get("app") == APP for s in sources)
    exported = [s for s in sources if s.get("repository_url") == plan["export_repository"] and s.get("branch") == plan["export_branch"]] if checks["source_inventory"] else []
    checks["export_source_unique"] = len(exported) <= 1
    checks["export_source_exists"] = len(exported) == 1
    if checks["worker_inventory"]:
        config = json.loads(workers[0]["common_site_config"])
        require(isinstance(config, dict), "worker_config_shape")
        queues = config.get("workers", {})
        require(isinstance(queues, dict) and all(isinstance(v, dict) for v in queues.values()), "worker_queues_shape")
        checks["control_declared"] = "ai_chat" in queues
        checks["files_declared"] = "assistant_files" in queues
        checks["worker_key_corrected"] = all("no_of_wokers" not in queues.get(q, {}) and queues.get(q, {}).get("no_of_workers") == 1 for q in ("ai_chat", "assistant_files"))
    # Configuration gaps are reported for configure-bench to close, not hidden.
    blockers = [k for k, v in checks.items() if not v and k not in {"files_declared", "worker_key_corrected", "export_source_exists"}]
    return {"checks": checks, "blockers": blockers, "ready": not blockers}


def matches(api, checks):
    return all(contains(api.call(c["request"]), c["expect"]) for c in checks)


def gate(step, plan, evidence):
    item = evidence.get("gates", {}).get(step["id"], {})
    require(evidence.get("subject") == plan["export_commit"] and fresh(evidence.get("collected_at")), "evidence_stale_or_wrong_release")
    require(item.get("passed") is True and re.fullmatch(r"[0-9a-f]{64}", item.get("sha256", "")), "evidence_gate_pending")


def write_journal(path, value):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".rollout-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        dirfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def journal_lock(path):
    fd = os.open(str(path) + ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("journal_busy") from None
        require(not Path(path).is_symlink(), "journal_symlink_refused")
        yield
    finally:
        os.close(fd)


def apply(plan, api, evidence, journal_path, through=None, attempts=3):
    require(not isinstance(api, Fixture), "fixture_write_refused")
    validate_plan(plan)
    require(through is None or through in [s["id"] for s in plan["steps"]], "unknown_step")
    with journal_lock(journal_path):
        journal = load_json(journal_path) if Path(journal_path).exists() else {"plan_sha256": digest(plan), "steps": {}}
        require(journal.get("plan_sha256") == digest(plan), "journal_plan_changed")
        if not journal["steps"]:
            require(preflight(plan, api, evidence)["ready"], "preflight_blocked")
        for step in plan["steps"]:
            sid = step["id"]
            status = journal["steps"].get(sid)
            if status != "verified":
                if sid == "build":
                    require(preflight(plan, api, evidence)["ready"], "preflight_blocked")
                if step["kind"] == "gate":
                    gate(step, plan, evidence)
                else:
                    if not matches(api, step["after"]):
                        # A durable unknown state is NEVER automatically retried.
                        require(status not in ("sending", "unknown"), "outcome_unknown_no_retry")
                        if status != "submitted":
                            require(fresh(evidence.get("collected_at")) and evidence.get("subject") == plan["export_commit"], "evidence_stale_or_wrong_release")
                            require(matches(api, step["before"]), "precondition_drift")
                            journal["steps"][sid] = "sending"
                            write_journal(journal_path, journal)
                            try:
                                api.call(step["request"])
                            except (Refused, OSError):
                                journal["steps"][sid] = "unknown"
                                write_journal(journal_path, journal)
                                raise Refused("outcome_unknown_no_retry") from None
                            journal["steps"][sid] = "submitted"
                            write_journal(journal_path, journal)
                        for attempt in range(attempts):
                            if matches(api, step["after"]):
                                break
                            if attempt + 1 < attempts:
                                time.sleep(1)
                        else:
                            raise Refused("verification_pending_rerun_same_journal")
                journal["steps"][sid] = "verified"
                write_journal(journal_path, journal)
            if sid == through:
                return {"status": "paused_at_step", "verified_steps": len(journal["steps"])}
        # A completed journal still needs fresh postflight evidence on reuse.
        gate(plan["steps"][-1], plan, evidence)
        return {"status": "verified_ai_remains_off", "verified_steps": len(journal["steps"])}


def render(plan):
    return {"mode": "read_only_plan", "plan_sha256": digest(plan), "direction": plan["direction"],
            "site": SITE, "group": plan["group"], "bench": plan["bench"],
            "steps": [{"id": s["id"], "kind": s["kind"], **({"request": s["request"], "before": s["before"], "after": s["after"]} if s["kind"] == "rest" else {"action": s["action"], "required": "fresh release-bound evidence digest"})} for s in plan["steps"]]}


def main(mode, argv=None):
    parser = argparse.ArgumentParser(description="Read-first Press rollout; all mutations require --yes and a plan digest.")
    parser.add_argument("--plan", required=True)
    parser.add_argument("--evidence")
    parser.add_argument("--fixture")
    parser.add_argument("--url", default=os.environ.get("PRESS_URL"))
    parser.add_argument("--token-file")
    parser.add_argument("--journal")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--through")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        plan = load_json(args.plan)
        validate_plan(plan)
        require((mode != "rollback" or plan["direction"] == "rollback") and (mode != "apply" or plan["direction"] == "forward"), "direction_mismatch")
        evidence = load_json(args.evidence) if args.evidence else {}
        if mode == "plan" or (mode in ("apply", "rollback") and args.dry_run):
            # Rendering needs no credentials, network, lock or journal writes.
            result = render(plan)
            if args.fixture:
                result["preflight"] = preflight(plan, Fixture(load_json(args.fixture)), evidence)
        else:
            require(not args.fixture or mode == "preflight", "fixture_write_refused")
            require(args.fixture or args.url, "press_url_required")
            api = Fixture(load_json(args.fixture)) if args.fixture else Press(args.url, args.token_file)
            if mode == "preflight":
                result = preflight(plan, api, evidence)
            else:
                require(args.yes and args.journal and args.plan_sha256 == digest(plan), "yes_journal_digest_required")
                result = apply(plan, api, evidence, args.journal, args.through)
        print(json.dumps(result, sort_keys=True))
        return 2 if result.get("ready") is False else 0
    except Refused as exc:
        print(json.dumps({"status": "STOP", "reason": str(exc)}))
        return 2
    except (OSError, ValueError, KeyError, TypeError):
        # Never stringify framework/HTTP/JSON exceptions: they can contain secrets.
        print('{"status":"STOP","reason":"rollout_refused_review_plan_and_private_evidence"}')
        return 2
