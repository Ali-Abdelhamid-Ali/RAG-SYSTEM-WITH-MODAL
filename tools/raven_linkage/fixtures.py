"""Explicit synthetic REST double for CLI rehearsals; never writes fixture files."""

from __future__ import annotations

from copy import deepcopy

from tools.raven_linkage.client import LinkageError, RestError
from tools.raven_linkage.core import STATUS_METHOD


class FixtureClient:
    def __init__(self, fixture: dict):
        if fixture.get("synthetic_only") is not True:
            raise LinkageError("fixture_requires_synthetic_only")
        self.fixture = deepcopy(fixture)
        self.documents = self.fixture["documents"]
        self.writes = []

    def get(self, doctype: str, name: str) -> dict:
        for row in self.documents.get(doctype, []):
            if row["name"] == name:
                return deepcopy(row)
        raise RestError(404)

    def list(self, doctype: str, *, filters=None, fields=None, order_by="name asc", limit=None):
        rows = deepcopy(self.documents.get(doctype, []))
        for key, value in (filters or {}).items():
            if isinstance(value, list) and value[0] == "like":
                rows = [row for row in rows if str(row.get(key, "")).startswith(value[1].removesuffix("%"))]
            else:
                rows = [row for row in rows if row.get(key) == value]
        if order_by == "creation desc, name desc":
            rows.sort(key=lambda row: (row.get("creation", ""), row["name"]), reverse=True)
        if limit:
            rows = rows[:limit]
        return [{key: row.get(key) for key in fields or ["name"]} for row in rows]

    def update(self, doctype, name, values):
        for row in self.documents[doctype]:
            if row["name"] == name:
                row.update(deepcopy(values))
                self.writes.append(("update", doctype, name, deepcopy(values)))
                return
        raise RestError(404)

    def create(self, doctype, values):
        if doctype != "Raven Bot":
            raise LinkageError("fixture_unexpected_create")
        if any(row.get("bot_name") == values["bot_name"] for row in self.documents.get(doctype, [])):
            raise RestError(409)
        self.documents.setdefault(doctype, []).append({**deepcopy(values), "name": values["bot_name"], "raven_user": "synthetic-service-bot"})
        self.writes.append(("create", doctype, deepcopy(values)))

    def method(self, name, **params):  # noqa: ARG002
        if name != STATUS_METHOD:
            raise LinkageError("fixture_unexpected_method")
        return deepcopy(self.fixture["runtime"])
