"""Read-only phase-1 inventory. Credentials must already be in the environment.

No candidate/build/deploy methods are supported. No raw HTTP errors or full
site/server/config documents are printed or persisted.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib import error, parse, request

try:
    from .core import NoRedirect, Refused, preflight, require, write_journal
except ImportError:
    from core import NoRedirect, Refused, preflight, require, write_journal

GROUP = "bench-0004"
BENCH = "bench-0004-000030-erp"
SERVER = "erp.taile7a930.ts.net"
SITE = "motc.albasarcamp.org"
APP = "raven_chat_bridge"
COMMIT = "0852283ba05cdd0f570aa9d5b8d5c129cfd8c8a0"
REPO = "https://github.com/bdcbiz/RAG-SYSTEM-MVP-UNI"
BRANCH = "press-app/a0"
LIMITS = ("gunicorn_workers", "gunicorn_threads_per_worker", "background_workers",
          "http_timeout", "vcpu", "memory_high", "memory_max", "memory_swap")


def select(doc, keys):
    return {key: doc[key] for key in keys if key in doc}


def decoded(value):
    return json.loads(value or "{}") if isinstance(value, str) else (value or {})


def resource(dt, name=None):
    return "/api/resource/" + parse.quote(dt, safe="") + ("/" + parse.quote(name, safe="") if name else "")


class Live:
    def __init__(self):
        self.url = os.environ["PRESS_URL"].rstrip("/")
        require(self.url == "https://press.albasarcamp.org", "unexpected_origin")
        require(os.environ["PRESS_TEAM"] == "p26rlkkd0f", "unexpected_team")
        self.headers = {
            "Authorization": "token " + os.environ["PRESS_API_KEY"] + ":" + os.environ["PRESS_API_SECRET"],
            "X-Press-Team": os.environ["PRESS_TEAM"],
            "Content-Type": "application/json", "Accept": "application/json",
        }
        self.opener = request.build_opener(NoRedirect())

    def call(self, req):
        path = req["path"]
        require(path.startswith("/api/") and "?" not in path, "invalid_api_path")
        if req["method"] != "GET":
            require((req["method"] == "POST" and path == resource("App Source"))
                    or (req["method"] == "PUT" and path == resource("Release Group", GROUP))
                    or (req["method"] == "DELETE" and path in (
                        resource("App Release", "mjan3usk6p"),
                        resource("App Source", "SRC-raven_chat_bridge-005"))),
                    "phase1_write_scope")
        url = self.url + path
        if req.get("params"):
            params = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in req["params"].items()}
            url += "?" + parse.urlencode(params)
        body = json.dumps(req["body"]).encode() if "body" in req else None
        http = request.Request(url, data=body, method=req["method"], headers=self.headers)
        try:
            with self.opener.open(http, timeout=60) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
                require(len(raw) <= 2 * 1024 * 1024, "response_too_large")
                data = json.loads(raw)
                require(not any(k in data for k in ("exc", "exception", "exc_type")), "press_error")
                return data
        except error.HTTPError as exc:
            raise Refused("http_" + str(exc.code)) from None
        except (error.URLError, OSError, ValueError):
            raise Refused("request_failed_no_automatic_retry") from None

    def get(self, dt, name):
        return self.call({"method": "GET", "path": resource(dt, name)})["data"]

    def listing(self, dt, fields, filters=None):
        return self.call({"method": "GET", "path": resource(dt), "params": {
            "fields": fields, "filters": filters or {}, "limit_page_length": 500,
        }})["data"]


def inventory(api):
    group = api.get("Release Group", GROUP)
    bench = api.get("Bench", BENCH)
    site = api.get("Site", SITE)
    candidate = api.get("Deploy Candidate", bench["candidate"])
    sources = api.listing("App Source", ["name", "app", "team", "repository_url", "branch", "enabled", "github_installation_id", "last_github_poll_failed"], {"app": APP})
    releases = api.listing("App Release", ["name", "app", "source", "hash", "status", "team"], {"source": "SRC-raven_chat_bridge-005"})
    groups = api.listing("Release Group", ["name", "team", "enabled"])
    all_groups = [{"name": g["name"], "apps": api.get("Release Group", g["name"])["apps"]} for g in groups]
    members = api.listing("Site", ["name", "bench", "group", "status"], {"group": GROUP})
    checks = {"group_team": group["team"] == os.environ["PRESS_TEAM"],
              "site_binding": site["bench"] == BENCH and site["group"] == GROUP,
              "bench_binding": bench["group"] == GROUP and bench["server"] == SERVER,
              "only_university_site": [s["name"] for s in members if s["status"] != "Archived"] == [SITE]}
    safe = {
        "collected_at": datetime.now(timezone.utc).isoformat(), "checks": checks,
        "group": select(group, ("name", "team", "version", "apps", "enabled", "min_background_workers", "max_background_workers", "min_gunicorn_workers", "max_gunicorn_workers", "gunicorn_threads_per_worker")),
        "bench": select(bench, ("name", "team", "group", "server", "candidate", "build", "status", "apps") + LIMITS),
        "site": select(site, ("name", "group", "bench", "status", "apps")),
        "candidate": select(candidate, ("name", "group", "apps", "status")),
        "sources": sources, "export_releases": releases, "group_members": members, "all_group_apps": all_groups,
        "group_bench_config": select(decoded(group.get("bench_config")), LIMITS),
        "bench_bench_config": select(decoded(bench.get("bench_config")), LIMITS),
        "workers": decoded(group.get("common_site_config")).get("workers"),
        "bench_workers": decoded(bench.get("config")).get("workers"),
        "common_config_keys": [row["key"] for row in group.get("common_site_config_table", [])],
        "workers_row": [select(r, ("name", "key", "type", "value", "internal", "idx")) for r in group.get("common_site_config_table", []) if r["key"] == "workers"],
    }
    for dt, fields, filters in (
        ("Server Script", ["name", "script_type", "reference_doctype", "disabled"], {"disabled": 0}),
        ("Webhook", ["name", "webhook_doctype", "webhook_docevent", "enabled"], {"enabled": 1}),
    ):
        try:
            safe[dt] = api.listing(dt, fields, filters)
        except Refused as exc:
            safe[dt] = {"unavailable": str(exc)}
    try:
        server = api.get("Server", SERVER)
        safe["server"] = select(server, ("name", "status", "disk_size", "disk_usage", "disk_used", "free_space", "available_space", "total_disk_space", "available_disk_space", "used_disk_space"))
        safe["server_disk_field_names"] = [k for k in server if any(s in k for s in ("disk", "storage", "space"))]
    except Refused as exc:
        safe["server"] = {"unavailable": str(exc)}
    try:
        usage = api.call({"method": "GET", "path": "/api/method/press.api.server.usage", "params": {"name": SERVER}})["message"]
        safe["server_usage"] = {"disk_used_gib": usage.get("disk"), "note": "Prometheus aggregate, total/free unavailable; not build-gate evidence"}
    except Refused as exc:
        safe["server_usage"] = {"unavailable": str(exc)}
    reads = {
        "bench": {"method": "GET", "path": resource("Bench"), "params": {"filters": {"name": BENCH}, "fields": ["name", "group", "candidate"]}},
        "site": {"method": "GET", "path": resource("Site"), "params": {"filters": {"name": SITE}, "fields": ["name", "bench"]}},
        "workers": {"method": "GET", "path": resource("Release Group"), "params": {"filters": {"name": GROUP}, "fields": ["name", "common_site_config"]}},
        # Scope to the export identity; other app sources are inventoried above.
        "sources": {"method": "GET", "path": resource("App Source"), "params": {"filters": {"app": APP, "branch": BRANCH, "repository_url": REPO}, "fields": ["name", "app", "repository_url", "branch"]}},
    }
    safe["preflight"] = preflight({"reads": reads, "bench": BENCH, "group": GROUP,
        "previous_candidate": "deploy-0004-000030", "export_commit": COMMIT,
        "export_repository": REPO, "export_branch": BRANCH, "server": SERVER}, api,
        {"subject": COMMIT, "collected_at": safe["collected_at"]})
    safe["build_authorized"] = False
    return safe


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        result = inventory(Live())
        write_journal(Path(args.output), result)
        print(json.dumps({"checks": result["checks"], "preflight": result["preflight"], "output": args.output}))
        return 0 if all(result["checks"].values()) and result["preflight"]["ready"] else 2
    except (Refused, KeyError, OSError, ValueError) as exc:
        print(json.dumps({"status": "STOP", "reason": str(exc) if isinstance(exc, Refused) else "inventory_failed"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
