# ruff: noqa: ARG001, ARG002, ARG005, F811
"""DocType schema, generic access denial and frozen wire copy parity."""
import ast
import importlib
import json
import sys
import types
from pathlib import Path

import pytest

from bridge.tests.v2_double import site as site  # noqa: F401
from bridge.tests.full_profile_surface import A0, FULL, AUTH, C3B, A0_DOCTYPES, FULL_DOCTYPES, AUTH_DOCTYPES, C3B_DOCTYPES, SOURCES, SOURCE_DOCTYPES, ACADEMIC, ACADEMIC_DOCTYPES, ADAPTERS, ADAPTER_DOCTYPES, contract, validate_profiles

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / 'bridge/raven_chat_bridge'


def test_exact_five_native_doctypes_are_worker_only_and_revision_fields_are_64bit():
    paths = list((PACKAGE / 'raven_chat_bridge/doctype').rglob('*.json'))
    definitions = {json.loads(path.read_text())['name']: json.loads(path.read_text()) for path in paths}
    metadata=contract();validate_profiles(metadata)
    assert set(metadata['doctype_profiles'][A0])==A0_DOCTYPES
    assert set(metadata['doctype_profiles'][FULL])==FULL_DOCTYPES
    assert set(metadata['doctype_profiles'][AUTH])==AUTH_DOCTYPES
    assert set(metadata['doctype_profiles'][C3B])==C3B_DOCTYPES
    assert len(A0_DOCTYPES)==5 and len(FULL_DOCTYPES)==2 and len(AUTH_DOCTYPES)==3 and len(C3B_DOCTYPES)==1
    assert set(metadata['doctype_profiles'][SOURCES])==SOURCE_DOCTYPES
    assert len(SOURCE_DOCTYPES)==1
    assert set(metadata['doctype_profiles'][ACADEMIC])==ACADEMIC_DOCTYPES and len(ACADEMIC_DOCTYPES)==2
    assert set(metadata['doctype_profiles'][ADAPTERS])==ADAPTER_DOCTYPES and len(ADAPTER_DOCTYPES)==4
    assert set(definitions)==A0_DOCTYPES|FULL_DOCTYPES|AUTH_DOCTYPES|C3B_DOCTYPES|SOURCE_DOCTYPES|ACADEMIC_DOCTYPES|ADAPTER_DOCTYPES
    for definition in definitions.values():
        assert definition['permissions'] == [] and definition['allow_import'] == 0
        assert definition['track_changes'] == 0
        assert all(field['read_only'] and field['no_copy'] for field in definition['fields'])
        for field in definition['fields']:
            if field['fieldname'] in ('source_revision', 'resource_version', 'catalog_version', 'generation', 'journal_sequence'):
                assert field['fieldtype'] == 'Long Int'
    vault = definitions['Assistant Answer Vault']
    fields = {field['fieldname'] for field in vault['fields']}
    assert 'ciphertext_b64' in fields and not fields & {'answer', 'plaintext', 'key', 'prompt', 'question'}


def test_generic_document_read_search_share_export_and_write_denied(site, monkeypatch):
    model = types.ModuleType('frappe.model'); document = types.ModuleType('frappe.model.document')
    document.Document = object
    monkeypatch.setitem(sys.modules, 'frappe.model', model)
    monkeypatch.setitem(sys.modules, 'frappe.model.document', document)
    guard = importlib.import_module('raven_chat_bridge.doctype_guard')
    for operation in ('read', 'write', 'share', 'export', 'print', 'email'):
        with pytest.raises(PermissionError): guard.permission(ptype=operation, user='Administrator')
    assert guard.query_conditions() == '1=0'
    with pytest.raises(PermissionError): guard.AssistantDocument().validate()


def test_frozen_wire_types_and_rules_match_wp1_exactly():
    original_models = ast.dump(ast.parse((ROOT / 'contracts/assistant_v2/models.py').read_text()), include_attributes=False)
    assert ast.dump(ast.parse((PACKAGE / 'v2_models.py').read_text()), include_attributes=False) == original_models
    original = (ROOT / 'contracts/assistant_v2/rules.py').read_text().replace('from contracts.assistant_v2.models import (', 'from .v2_models import (')
    assert ast.dump(ast.parse((PACKAGE / 'v2_rules.py').read_text()), include_attributes=False) == ast.dump(ast.parse(original), include_attributes=False)


def test_every_legacy_whitelisted_method_has_explicit_replacement_and_is_absent():
    records = json.loads((ROOT / 'bridge/tests/retired_methods.json').read_text())
    assert len(records) == 52
    retained = {'raven_chat_bridge.lms_entry.open_assistant', 'raven_chat_bridge.library_actions.library_tree'}
    for record in records:
        module, name = record['method'].rsplit('.', 1)
        path = PACKAGE / (module.rsplit('.', 1)[1] + '.py')
        functions = {node.name: node for node in ast.parse(path.read_text()).body if isinstance(node, ast.FunctionDef)}
        if record['method'] not in retained and name in functions:
            assert not functions[name].decorator_list, record['method']
        assert record['replacement']
