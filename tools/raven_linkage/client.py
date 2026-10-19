"""Bounded HTTPS Frappe REST transport. Error messages contain no remote data."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_BYTES = 4 * 1024 * 1024


class LinkageError(Exception):
    """Only locally constructed, non-sensitive error codes may be reported."""


class RestError(LinkageError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"rest_status_{status}")


def load_token(env_name: str, file: str | None = None) -> str:
    if file:
        descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise LinkageError("token_file_requires_owner_only_regular_file")
            token = os.read(descriptor, 4097).decode("utf-8").strip()
        finally:
            os.close(descriptor)
    else:
        token = os.environ.get(env_name, "").strip()
    if len(token) > 4096 or not re.fullmatch(r"[^\s:]+:[^\s:]+", token):
        raise LinkageError("token_missing_or_invalid")
    return token


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        raise LinkageError("redirect_refused")


class Client:
    def __init__(self, site: str, token: str):
        parsed = urlsplit(site)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise LinkageError("site_requires_https_origin")
        self.site = site.rstrip("/")
        self._token = token
        # Do not forward a site credential through ambient HTTP proxies.
        self._opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, method: str, path: str, *, params: dict | None = None, data: dict | None = None):
        if not path.startswith("/api/") or "?" in path or "#" in path:
            raise LinkageError("invalid_rest_path")
        url = self.site + path + ("?" + urlencode(params) if params else "")
        request = Request(url, method=method, data=None if data is None else json.dumps(data).encode(), headers={
            "Authorization": "token " + self._token, "Accept": "application/json", "Content-Type": "application/json",
        })
        try:
            with self._opener.open(request, timeout=20) as response:
                if response.status not in (200, 201):
                    raise RestError(response.status)
                raw = response.read(MAX_BYTES + 1)
        except HTTPError as error:
            status = error.code
            error.close()
            raise RestError(status) from None
        except (URLError, TimeoutError, OSError):
            raise LinkageError("rest_transport_failed") from None
        if len(raw) > MAX_BYTES:
            raise LinkageError("rest_response_too_large")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise LinkageError("invalid_rest_json") from None
        if not isinstance(result, dict) or "exc" in result or "exception" in result:
            raise LinkageError("invalid_rest_envelope")
        return result

    def get(self, doctype: str, name: str) -> dict:
        result = self.request("GET", resource(doctype, name)).get("data")
        if not isinstance(result, dict):
            raise LinkageError("invalid_document")
        return result

    def list(self, doctype: str, *, filters: dict | None = None, fields: list | None = None, order_by: str = "name asc", limit: int | None = None) -> list:
        rows, seen = [], set()
        for start in range(0, 10000, 100):
            page = self.request("GET", resource(doctype), params={
                "fields": json.dumps(fields or ["name"]), "filters": json.dumps(filters or {}),
                "limit_start": start, "limit_page_length": min(100, limit or 100), "order_by": order_by,
            }).get("data")
            if not isinstance(page, list) or any(not isinstance(row, dict) or not row.get("name") for row in page):
                raise LinkageError("invalid_list")
            for row in page:
                if row["name"] in seen:
                    raise LinkageError("pagination_not_progressing")
                seen.add(row["name"])
            rows.extend(page)
            if limit and len(rows) >= limit:
                return rows[:limit]
            if len(page) < 100:
                return rows
        raise LinkageError("inventory_limit_reached")

    def method(self, name: str, **params):
        result = self.request("GET", "/api/method/" + name, params=params).get("message")
        if result is None:
            raise LinkageError("missing_method_result")
        return result

    def update(self, doctype: str, name: str, values: dict):
        return self.request("PUT", resource(doctype, name), data=values)

    def create(self, doctype: str, values: dict):
        return self.request("POST", resource(doctype), data=values)


def resource(doctype: str, name: str | None = None) -> str:
    return "/api/resource/" + quote(doctype, safe="") + ("/" + quote(name, safe="") if name is not None else "")


def read_json(path: str | Path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise LinkageError("invalid_input_file") from None
