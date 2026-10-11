from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from scr.stores.library.evaluation_budget import BudgetRefused, reserve_answer


def test_budget_is_global_atomic_and_cannot_refund_or_replay(tmp_path):
    path = tmp_path / "budget.json"

    def reserve(number):
        try:
            return reserve_answer(path, attempt_id=f"round-{number}", policy_digest="a" * 64)
        except BudgetRefused:
            return None

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(reserve, range(70)))
    assert sorted(item for item in outcomes if item is not None) == list(range(1, 61))
    assert len(json.loads(path.read_text())["attempts"]) == 60
    assert path.stat().st_mode & 0o077 == 0
    with pytest.raises(BudgetRefused):
        reserve_answer(path, attempt_id="new", policy_digest="b" * 64)


def test_budget_does_not_treat_a_previous_reservation_as_retry_permission(tmp_path):
    path = tmp_path / "budget.json"
    reserve_answer(path, attempt_id="uncertain", policy_digest="a" * 64)
    with pytest.raises(BudgetRefused, match="already reserved"):
        reserve_answer(path, attempt_id="uncertain", policy_digest="a" * 64)
    assert len(json.loads(path.read_text())["attempts"]) == 1


def test_budget_refuses_exposed_or_linked_ledgers(tmp_path):
    path = tmp_path / "budget.json"
    reserve_answer(path, attempt_id="first", policy_digest="a" * 64)
    path.chmod(0o644)
    with pytest.raises(BudgetRefused, match="private"):
        reserve_answer(path, attempt_id="second", policy_digest="a" * 64)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(BudgetRefused, match="symlink"):
        reserve_answer(link, attempt_id="second", policy_digest="a" * 64)


def test_corrupt_private_ledger_and_absent_live_budget_are_controlled_refusals(tmp_path, monkeypatch):
    from scr.stores.library.evaluation_budget import require_configured_budget
    monkeypatch.delenv("RAVEN_EVALUATION_BUDGET_PATH", raising=False)
    with pytest.raises(BudgetRefused, match="required"):
        require_configured_budget()
    path = tmp_path / "budget.json"
    path.write_text(json.dumps({"version": 1, "limit": 60, "attempts": [{}]}))
    path.chmod(0o600)
    with pytest.raises(BudgetRefused, match="invalid budget"):
        reserve_answer(path, attempt_id="blocked", policy_digest="a" * 64)
