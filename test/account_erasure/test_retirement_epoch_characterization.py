"""Characterize the captured retirement contract, without importing its app."""
import ast
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
import re
import unittest

SOURCE = Path(__file__).resolve().parents[2] / "scr/stores/access/identity_retirement.py"


def captured_contract():
    tree = ast.parse(SOURCE.read_text())
    names = {"RetirementNotConfirmed", "RetirementConfirmation", "confirmation_from_api_payload"}
    body = [node for node in tree.body if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names]
    module = ast.fix_missing_locations(ast.Module(body=body, type_ignores=[]))
    scope = {"dataclass": dataclass, "datetime": datetime, "UTC": UTC, "Any": object,
             "_CONFIRMATION_REFERENCE": re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{7,63}\Z"),
             "RETIRED_STATE": "retired", "validate_access_user_id": lambda value: None}
    exec(compile(module, str(SOURCE), "exec"), scope)
    return scope["confirmation_from_api_payload"]


class RetirementEpochCharacterization(unittest.TestCase):
    def test_epoch_is_neither_required_nor_recorded_by_captured_contract(self):
        confirm = captured_contract()
        payload = {"user_id": "student@example.invalid", "state": "retired",
                   "confirmation_reference": "operation-123"}
        without_epoch = confirm(payload)
        with_epoch = confirm({**payload, "identity_epoch": "a" * 64})
        self.assertFalse(hasattr(without_epoch, "identity_epoch"))
        self.assertFalse(hasattr(with_epoch, "identity_epoch"))
        self.assertEqual(without_epoch.user_id, with_epoch.user_id)


if __name__ == "__main__":
    unittest.main()
