"""A0 replacement: legacy surface is refused by absence, including all guest RPCs.

Old scenario names are retained in retired_test_cases.json for review. Shared
A0 runtime tests cover owner/revoke/transaction/TLS behavior on replacements.
"""
import ast
from bridge.tests.full_profile_surface import declared_full_rpcs
from pathlib import Path


def test_legacy_rpc_surface_is_absent():
    root = next(parent for parent in Path(__file__).resolve().parents if (parent / 'bridge/raven_chat_bridge').is_dir())
    package = root / 'bridge/raven_chat_bridge'
    allowed = {'lms_entry.open_assistant', 'vault.view_answer', 'library_actions.library_tree',
               'library_actions.save_library_selection', 'commissioning.linkage_status',
               'commissioning.acceptance_chain', 'commissioning.acceptance_revocation_state'}
    allowed |= declared_full_rpcs()
    actual = set()
    for path in package.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    if isinstance(decorator, ast.Call) and ast.unparse(decorator.func) == 'frappe.whitelist':
                        assert not any(item.arg == 'allow_guest' and ast.literal_eval(item.value) for item in decorator.keywords)
                        actual.add(path.stem + '.' + node.name)
    assert actual == allowed
