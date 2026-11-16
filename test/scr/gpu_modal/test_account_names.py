"""``account_names``: one pure-data table of the serving code's Modal names, with no account in it."""

from __future__ import annotations

import ast
import importlib
import json
from pathlib import Path
import sys

GPU_MODAL = Path(__file__).resolve().parents[3] / "scr" / "gpu_modal"
SOURCE = GPU_MODAL / "account_names.py"


def _table(monkeypatch):
    monkeypatch.setitem(sys.modules, "modal", None)  # importing the table must need nothing
    sys.modules.pop("scr.gpu_modal.account_names", None)
    return importlib.import_module("scr.gpu_modal.account_names")


def test_the_table_imports_nothing_and_holds_only_literals(monkeypatch) -> None:
    table = _table(monkeypatch)
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
    assert [node.module for node in imports] == ["__future__"]
    assert not [node for node in ast.walk(tree) if isinstance(node, (ast.Call, ast.FunctionDef, ast.ClassDef))]
    assert table.LIVE_APP in table.SERVING_APPS


def test_every_name_in_the_table_is_cited(monkeypatch) -> None:
    table = _table(monkeypatch)
    names = [*table.SERVING_APPS, *table.INTENTIONALLY_NOT_RECREATED, *table.AUXILIARY_APPS, *table.PREPARATION_APPS,
             *table.RETIRED_APPS, *table.VOLUMES, *table.SECRETS, *table.ENDPOINT_VARIABLES, table.PROXY_TOKEN_VARIABLE,
             *(folder for folders in table.VOLUME_FOLDERS.values() for folder in folders)]
    assert [name for name in names if name not in table.CITATIONS] == []


def test_no_account_workspace_profile_or_environment_is_stored(monkeypatch) -> None:
    table = _table(monkeypatch)
    upper = [name for name in vars(table) if name.isupper()]
    assert not [name for name in upper if any(word in name for word in ("WORKSPACE", "ACCOUNT", "PROFILE", "ENVIRONMENT"))]
    assert "modal.run" not in SOURCE.read_text(encoding="utf-8")  # no endpoint URL, which would embed a workspace


def test_deployed_and_excluded_apps_are_disjoint_and_every_endpoint_has_a_route(monkeypatch) -> None:
    table = _table(monkeypatch)
    assert not set(table.SERVING_APPS) & set(table.INTENTIONALLY_NOT_RECREATED)
    assert all(reason.strip() for reason in table.INTENTIONALLY_NOT_RECREATED.values())
    assert set(table.ENDPOINT_ROUTES) == set(table.ENDPOINT_VARIABLES)
    assert set(table.ENDPOINT_VARIABLES.values()) == set(table.SERVING_APPS)
    assert set(table.VOLUME_FILES) == {(volume, folder) for volume, folders in table.VOLUME_FOLDERS.items() for folder in folders}


def test_the_served_medmo_folder_is_the_one_medmo_model_json_names(monkeypatch) -> None:
    table = _table(monkeypatch)
    served = json.loads((GPU_MODAL / "query_path_inference" / "medmo_model.json").read_text())
    assert table.VOLUME_FOLDERS["medmo-model"] == (served["served_folder"],)
    required = set(table.VOLUME_FILES[("medmo-model", served["served_folder"])])
    assert {"config.json", "chat_template.jinja", "tokenizer.json", "preprocessor_config.json"} <= required


def test_every_citation_names_a_file_that_exists(monkeypatch) -> None:
    """A citation to a deleted file is stale; the standalone apps' rows went with their code (2026-10-11)."""

    table = _table(monkeypatch)
    repository = GPU_MODAL.parents[1]
    cited = {name: citation.split(":", 1)[0].split(" ", 1)[0] for name, citation in table.CITATIONS.items()}
    assert len(cited) >= 10  # anti-vacuity
    assert {name: path for name, path in cited.items() if not (repository / path).is_file()} == {}
