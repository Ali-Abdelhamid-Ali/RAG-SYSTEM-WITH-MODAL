"""The access probe only reads, filters "mine" by the token's user, and prints no name or token."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from tools.dev.probe_frappe_access import main

TOKEN = "probe-token-SECRET"
USER = "student01@example.edu"


def test_probe_reads_only_and_prints_counts(tmp_path: Path, capsys) -> None:
    methods: list[str] = []
    mine_filters: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.url.path.endswith("get_logged_user"):
            return httpx.Response(200, json={"message": USER})
        if request.url.path.endswith("Raven%20Message") or request.url.path.endswith("Raven Message"):
            return httpx.Response(403, json={"exc_type": "PermissionError"})
        if "filters" in request.url.params:
            mine_filters.append(request.url.params["filters"])
        return httpx.Response(200, json={"data": [{"name": "row-a"}, {"name": "row-b"}]})

    path = tmp_path / "token.json"
    path.write_text(json.dumps({"access_token": TOKEN}), encoding="utf-8")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert main(["--site", "https://site.example", "--token-file", str(path)], http_client=client) == 0
    out = capsys.readouterr().out
    assert set(methods) == {"GET"}
    assert mine_filters == [json.dumps([["member", "=", USER]])]
    assert "LMS Enrollment (mine)" in out and "rows = 2" in out and "HTTP 403" in out
    assert TOKEN not in out and USER not in out and "row-a" not in out
