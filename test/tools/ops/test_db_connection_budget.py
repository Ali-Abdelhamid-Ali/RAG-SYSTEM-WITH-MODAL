"""The database connection budget (plan 2026-11-11 wave 3.1)."""
from __future__ import annotations

import pytest

from tools.ops.db_connection_budget import budget_from_environment, main


def test_the_compose_defaults_fit_their_own_limit() -> None:
    budget = budget_from_environment({})
    # 1 API worker x 2 engines x 40 + 1 dispatcher x 40 + 15 + 1 = 136 <= 180.
    assert (budget.worst_case, budget.allowed, budget.within) == (136, 180, True)


def test_the_production_values_of_2026_11_11_fit() -> None:
    env = {"RAG_API_WORKERS": "4", "RAG_API_DB_POOL_SIZE": "5", "RAG_API_DB_MAX_OVERFLOW": "10",
           "RAG_DISPATCHER_REPLICAS": "3", "RAG_DISPATCHER_DB_POOL_SIZE": "10", "RAG_DISPATCHER_DB_MAX_OVERFLOW": "10"}
    budget = budget_from_environment(env)
    assert budget.worst_case == 4 * 2 * 15 + 3 * 20 + 16 == 196
    assert not budget.within   # 196 > 180: raise max-connections or shrink overflow first


def test_the_command_exits_non_zero_over_budget(monkeypatch, capsys) -> None:
    monkeypatch.setenv("RAG_DISPATCHER_REPLICAS", "10")
    assert main([]) == 1
    assert '"within": false' in capsys.readouterr().out
    with pytest.raises(ValueError):
        budget_from_environment({}, api_engines=0)
