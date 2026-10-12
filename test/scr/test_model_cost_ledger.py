"""The reservation ledger in front of every paid model call.

Since M4.12 (the owner's decision of 2026-10-12, «مفيش ledger في أي مكان») the
ledger is opt-in: with nothing configured a paid call proceeds unmetered and is
only counted; with a ledger configured every fail-closed property below holds
exactly as before.

Every test here is offline by construction: an autouse fixture turns any
outbound HTTP into a failure, so nothing in this file can spend money.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os

import httpx
import pytest

from scr import model_cost_ledger as ledger
from scr.model_cost_ledger import (
    LEDGER_PATH_ENV,
    LEDGER_SCOPE,
    PAID_CALL_SITES,
    PAID_CATEGORIES,
    PaidCallRefused,
    Reservation,
    configured_ledger_path,
    configured_ledger_path_or_none,
    ledger_state,
    paid_call_guard,
    reconcile_paid_call,
    reserve_paid_call,
)
from scr.observability import _FINITE_VALUES, _safe_payload


# A student-identifying string planted into the environment of every test.
# It must never appear in the ledger, in a refusal code, or in a metric field.
STUDENT_TEXT = "Fatima Al-Masri asked about retinal detachment in ophtho-302.pdf"


@pytest.fixture(autouse=True)
def _no_outbound_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cost guard must be provable without a single real call."""
    monkeypatch.setattr(
        httpx.Client, "send", lambda *args, **kwargs: pytest.fail("HTTP must not run")
    )
    monkeypatch.setattr(
        httpx.AsyncClient, "send", lambda *args, **kwargs: pytest.fail("HTTP must not run")
    )


@pytest.fixture(autouse=True)
def _unconfigured_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test from the real production default: nothing configured."""
    monkeypatch.delenv(LEDGER_PATH_ENV, raising=False)


def approved_test_envelope(
    tmp_path: Path,
    *,
    limits: dict[str, int] | None = None,
    rates: dict[str, int] | None = None,
    max_micro_usd: int | None = None,
    starts_at: str | None = None,
    expires_at: str | None = None,
    scope: str = LEDGER_SCOPE,
    approval: str = "explicitly-approved",
    version: int = 1,
    mode: int = 0o600,
    name: str = "allocation.json",
) -> Path:
    """Write a private, explicitly approved spend envelope."""
    now = datetime.now(timezone.utc)
    limits = limits if limits is not None else {"answer": 2, "auxiliary": 1, "embedding": 4, "rerank": 3}
    rates = rates if rates is not None else {"answer": 1_000, "auxiliary": 1_000, "embedding": 100, "rerank": 200}
    declared = sum(limits[category] * rates[category] for category in PAID_CATEGORIES)
    payload = {
        "version": version,
        "scope": scope,
        "approval": approval,
        "allocation_id": "serving-test-allocation",
        "starts_at": starts_at if starts_at is not None else (now - timedelta(minutes=5)).isoformat(),
        "expires_at": expires_at if expires_at is not None else (now + timedelta(minutes=30)).isoformat(),
        "limits": limits,
        "estimated_micro_usd_per_call": rates,
        "max_estimated_micro_usd": max_micro_usd if max_micro_usd is not None else declared,
    }
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / name
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    path.chmod(mode)
    return path


def _configure(monkeypatch: pytest.MonkeyPatch, path: Path) -> Path:
    monkeypatch.setenv(LEDGER_PATH_ENV, str(path))
    return path


def _state(path: Path) -> dict:
    return json.loads((Path(str(path) + ".state.json")).read_text(encoding="utf-8"))


def _recorded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        ledger, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True
    )
    return emitted


# ---------------------------------------------------------------------------
# Opt-in (M4.12): no ledger configured lets the call through, counted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("category", PAID_CATEGORIES)
def test_no_configured_ledger_lets_every_paid_category_through_unmetered(
    category: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's decision of 2026-10-12: no ledger anywhere, no cap in code."""
    assert LEDGER_PATH_ENV not in os.environ
    monkeypatch.chdir(tmp_path)
    emitted = _recorded(monkeypatch)

    reservation = reserve_paid_call(category, site="chat_completion")

    assert isinstance(reservation, Reservation)
    assert reservation.metered is False
    assert (reservation.category, reservation.units) == (category, 1)
    assert reservation.committed_micro_usd == 0 and reservation.ledger_path == ""
    assert emitted == [
        ("paid_call", {"paid_category": category, "paid_site": "chat_completion",
                       "ledger_mode": "unmetered", "provider": "gateway", "count": 1}),
        ("stage_begin", {"stage": ledger._CATEGORY_STAGES[category], "provider": "gateway", "count": 1}),
    ]
    assert reconcile_paid_call(reservation, outcome="success") is True
    assert emitted[-1] == (
        "stage_end",
        {"stage": ledger._CATEGORY_STAGES[category], "provider": "gateway", "outcome": "success", "count": 1},
    )
    # Nothing was reserved, so nothing was written anywhere.
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("value", ["", "   "])
def test_a_blank_ledger_path_is_the_same_as_none(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(LEDGER_PATH_ENV, value)
    assert configured_ledger_path_or_none() is None
    assert reserve_paid_call("embedding").metered is False


def test_the_unconfigured_guard_runs_its_body_and_settles_success_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted = _recorded(monkeypatch)
    ran: list[str] = []
    with paid_call_guard("rerank", site="rerank") as reservation:
        ran.append(reservation.category)
    assert ran == ["rerank"] and reservation.metered is False

    class _ProviderExploded(RuntimeError):
        pass

    with pytest.raises(_ProviderExploded):
        with paid_call_guard("rerank", site="rerank"):
            raise _ProviderExploded
    outcomes = [fields["outcome"] for event, fields in emitted if event == "stage_end"]
    assert outcomes == ["success", "failure"]
    assert [fields["ledger_mode"] for event, fields in emitted if event == "paid_call"] == ["unmetered"] * 2


def test_an_unknown_category_is_still_refused_without_a_ledger() -> None:
    """The category is a metric label, so it stays a closed vocabulary."""
    for bad in ("embeddings", "", STUDENT_TEXT):
        with pytest.raises(PaidCallRefused) as refusal:
            reserve_paid_call(bad)
        assert refusal.value.code == "ledger_category_unknown"
    for units in (0, -1, True, 1.0, ledger.MAX_RESERVATION_UNITS + 1):
        with pytest.raises(PaidCallRefused):
            reserve_paid_call("embedding", units=units)


@pytest.mark.parametrize("site", [None, "", "chat-completion", STUDENT_TEXT, 7, b"rerank"])
def test_a_site_outside_the_closed_set_is_recorded_as_unspecified(
    monkeypatch: pytest.MonkeyPatch, site: object
) -> None:
    emitted = _recorded(monkeypatch)
    reserve_paid_call("answer", site=site)  # type: ignore[arg-type]
    assert [fields["paid_site"] for event, fields in emitted if event == "paid_call"] == ["unspecified"]


def test_an_explicit_path_is_metered_even_with_nothing_configured(tmp_path: Path) -> None:
    """``path=`` is an explicit envelope, never the unconfigured default."""
    path = approved_test_envelope(tmp_path)
    reservation = reserve_paid_call("rerank", path=path)
    assert reservation.metered is True and reservation.ledger_path == str(path)
    assert ledger_state(path).units_by_category["rerank"] == 1
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("rerank", path=tmp_path / "absent.json")
    assert refusal.value.code == "ledger_envelope_invalid"


def test_callers_that_need_an_envelope_still_refuse_when_none_is_configured() -> None:
    """The operator snapshot and the simulation probes require a real envelope."""
    with pytest.raises(PaidCallRefused) as path_refusal:
        configured_ledger_path()
    assert path_refusal.value.code == "ledger_not_configured"
    with pytest.raises(PaidCallRefused) as state_refusal:
        ledger_state()
    assert state_refusal.value.code == "ledger_not_configured"


def test_the_paid_call_labels_are_the_logging_policy_s_own_vocabulary() -> None:
    """One field policy: every label the ledger can emit survives it unchanged."""
    assert set(PAID_CATEGORIES) <= _FINITE_VALUES["paid_category"]
    assert PAID_CALL_SITES <= _FINITE_VALUES["paid_site"]
    assert {"metered", "unmetered"} <= _FINITE_VALUES["ledger_mode"]
    for site in PAID_CALL_SITES:
        payload = _safe_payload("paid_call", {"paid_site": site, "paid_category": "answer",
                                              "ledger_mode": "unmetered", "count": 1})
        assert payload == {"event": "paid_call", "paid_site": site, "paid_category": "answer",
                           "ledger_mode": "unmetered", "count": 1}
    # Free text in any of the three fields is redacted, never echoed.
    hostile = _safe_payload("paid_call", {"paid_site": STUDENT_TEXT, "paid_category": STUDENT_TEXT,
                                          "ledger_mode": STUDENT_TEXT})
    assert STUDENT_TEXT not in json.dumps(hostile)


def test_an_unmetered_paid_call_log_line_carries_no_student_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real ``rag.metrics`` line of an unmetered call: closed labels only."""
    import logging

    lines: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    handler = _Capture()
    metrics_logger = logging.getLogger("rag.metrics")
    metrics_logger.addHandler(handler)
    try:
        # Student text offered through every channel the guard has: the site
        # label, the body of the guarded call, and an exception it raises.
        with paid_call_guard("answer", site=STUDENT_TEXT):
            _prompt = STUDENT_TEXT
        with pytest.raises(RuntimeError):
            with paid_call_guard("auxiliary", site="query_rewrite"):
                raise RuntimeError(STUDENT_TEXT)
    finally:
        metrics_logger.removeHandler(handler)

    paid = [json.loads(line.split(" ", 1)[1]) for line in lines if '"event":"paid_call"' in line]
    assert [(row["paid_category"], row["paid_site"], row["ledger_mode"]) for row in paid] == [
        ("answer", "unspecified", "unmetered"),
        ("auxiliary", "query_rewrite", "unmetered"),
    ]
    assert lines
    for line in lines:
        for secret in (STUDENT_TEXT, "Fatima", "ophtho-302", "retinal"):
            assert secret not in line


# ---------------------------------------------------------------------------
# Fail closed once a ledger is configured
# ---------------------------------------------------------------------------


def test_refusal_is_typed_and_carries_only_a_finite_code() -> None:
    """A route can map this to a status; it is not a bare exception."""
    error = PaidCallRefused("ledger_cost_exhausted", category="rerank")
    assert isinstance(error, RuntimeError)
    assert error.http_status == 503
    assert error.code in ledger.REFUSAL_CODES
    assert error.category == "rerank"
    # An unknown code is normalised rather than passed through to a label.
    assert PaidCallRefused(STUDENT_TEXT).code == "ledger_state_invalid"
    assert PaidCallRefused("x", category=STUDENT_TEXT).category is None


@pytest.mark.parametrize(
    "mutation, expected",
    [
        ({"scope": "raven-evaluation"}, "ledger_envelope_invalid"),
        ({"approval": "implied"}, "ledger_envelope_invalid"),
        ({"version": 2}, "ledger_envelope_invalid"),
        ({"limits": {"answer": 1, "auxiliary": 0, "embedding": 99_999, "rerank": 0}}, "ledger_envelope_invalid"),
        ({"rates": {"answer": 1, "auxiliary": 1, "embedding": 0, "rerank": 1}}, "ledger_envelope_invalid"),
        ({"max_micro_usd": ledger.MAX_LEDGER_MICRO_USD + 1}, "ledger_envelope_invalid"),
    ],
)
def test_envelope_schema_and_scope_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: dict, expected: str
) -> None:
    """Scope binding keeps the evaluation policy ledger and this one apart."""
    _configure(monkeypatch, approved_test_envelope(tmp_path, **mutation))
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == expected


def test_a_cost_cap_wider_than_the_declared_calls_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The money cap must bind the declared calls, never exceed them."""
    _configure(monkeypatch, approved_test_envelope(tmp_path, max_micro_usd=9_000_000))
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("rerank")
    assert refusal.value.code == "ledger_envelope_invalid"


def test_a_world_readable_envelope_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, approved_test_envelope(tmp_path, mode=0o644))
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_envelope_invalid"


@pytest.mark.parametrize("value", ["relative/allocation.json", "allocation.json", "./allocation.json"])
def test_a_configured_relative_ledger_path_refuses(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Configured but unusable is not "unconfigured": it refuses (M4.12)."""
    monkeypatch.setenv(LEDGER_PATH_ENV, value)
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_path_unsafe"


def test_a_missing_or_symlinked_envelope_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LEDGER_PATH_ENV, str(tmp_path / "absent.json"))
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_path_unsafe"
    real = approved_test_envelope(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(real)
    monkeypatch.setenv(LEDGER_PATH_ENV, str(link))
    with pytest.raises(PaidCallRefused) as linked:
        reserve_paid_call("embedding")
    assert linked.value.code == "ledger_path_unsafe"


def test_an_expired_window_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """This is the live state of the project's paid ledger: expired."""
    now = datetime.now(timezone.utc)
    _configure(monkeypatch, approved_test_envelope(
        tmp_path,
        starts_at=(now - timedelta(hours=2)).isoformat(),
        expires_at=(now - timedelta(minutes=1)).isoformat(),
    ))
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_expired"


def test_a_window_that_has_not_opened_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    _configure(monkeypatch, approved_test_envelope(
        tmp_path,
        starts_at=(now + timedelta(minutes=10)).isoformat(),
        expires_at=(now + timedelta(minutes=40)).isoformat(),
    ))
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_inactive"


def test_a_non_utc_or_unbounded_window_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    _configure(monkeypatch, approved_test_envelope(tmp_path, starts_at="2026-10-04T18:39:03"))
    with pytest.raises(PaidCallRefused):
        reserve_paid_call("embedding")
    _configure(monkeypatch, approved_test_envelope(
        tmp_path,
        name="wide.json",
        starts_at=(now - timedelta(minutes=1)).isoformat(),
        expires_at=(now + timedelta(days=2)).isoformat(),
    ))
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_envelope_invalid"


def test_an_exhausted_category_refuses_while_other_categories_remain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _configure(monkeypatch, approved_test_envelope(
        tmp_path, limits={"answer": 1, "auxiliary": 0, "embedding": 2, "rerank": 1},
    ))
    first = reserve_paid_call("embedding")
    second = reserve_paid_call("embedding")
    assert {first.reservation_id, second.reservation_id} and first.reservation_id != second.reservation_id
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_category_exhausted"
    assert refusal.value.category == "embedding"
    # A zero-limit category is exhausted from the start.
    with pytest.raises(PaidCallRefused) as auxiliary:
        reserve_paid_call("auxiliary")
    assert auxiliary.value.code == "ledger_category_exhausted"
    # An untouched category is still spendable: exhaustion is per category.
    assert reserve_paid_call("rerank").category == "rerank"
    assert ledger_state(path).units_by_category == {"answer": 0, "auxiliary": 0, "embedding": 2, "rerank": 1}


def test_an_exhausted_money_cap_refuses_before_the_category_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _configure(monkeypatch, approved_test_envelope(
        tmp_path,
        limits={"answer": 0, "auxiliary": 0, "embedding": 10, "rerank": 0},
        rates={"answer": 1, "auxiliary": 1, "embedding": 100, "rerank": 1},
        max_micro_usd=250,
    ))
    reserve_paid_call("embedding")
    reserve_paid_call("embedding")
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_cost_exhausted"
    state = ledger_state(path)
    assert state.committed_micro_usd == 200
    assert state.units_by_category["embedding"] == 2 < state.limits["embedding"]


def test_an_unknown_category_or_unit_count_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, approved_test_envelope(tmp_path))
    for bad in ("embeddings", "", STUDENT_TEXT):
        with pytest.raises(PaidCallRefused) as refusal:
            reserve_paid_call(bad)
        assert refusal.value.code == "ledger_category_unknown"
    for units in (0, -1, True, 1.0, ledger.MAX_RESERVATION_UNITS + 1):
        with pytest.raises(PaidCallRefused):
            reserve_paid_call("embedding", units=units)


# ---------------------------------------------------------------------------
# Reserve then reconcile
# ---------------------------------------------------------------------------


def test_a_reservation_is_committed_before_the_call_and_settled_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _configure(monkeypatch, approved_test_envelope(tmp_path))
    reservation = reserve_paid_call("rerank")
    assert isinstance(reservation, Reservation)
    assert reservation.committed_micro_usd == 200
    # The spend is already durable on disk, before any call was issued.
    row = _state(path)["reservations"][0]
    assert row["state"] == "reserved" and row["outcome"] == "pending"
    assert row["committed_micro_usd"] == 200
    assert ledger_state(path).reserved_rows == 1

    assert reconcile_paid_call(reservation, outcome="success") is True
    settled = _state(path)["reservations"][0]
    assert settled["state"] == "settled" and settled["outcome"] == "success"
    assert settled["committed_micro_usd"] == 200
    snapshot = ledger_state(path)
    assert (snapshot.reserved_rows, snapshot.settled_rows) == (0, 1)
    assert snapshot.committed_micro_usd == 200
    assert snapshot.allocation_id == "serving-test-allocation"


def test_reconciliation_is_monotone_and_never_refunds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A measured actual may raise a commitment; nothing may lower it."""
    path = _configure(monkeypatch, approved_test_envelope(tmp_path))
    cheap = reserve_paid_call("rerank")
    assert reconcile_paid_call(cheap, outcome="success", actual_micro_usd=0) is True
    assert _state(path)["reservations"][0]["committed_micro_usd"] == 200

    expensive = reserve_paid_call("rerank")
    assert reconcile_paid_call(expensive, outcome="success", actual_micro_usd=500) is True
    assert _state(path)["reservations"][1]["committed_micro_usd"] == 500
    assert ledger_state(path).committed_micro_usd == 700


def test_the_guard_settles_success_and_failure_without_ever_refunding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _configure(monkeypatch, approved_test_envelope(tmp_path))
    with paid_call_guard("embedding") as reservation:
        assert reservation.category == "embedding"
    assert _state(path)["reservations"][0]["outcome"] == "success"

    class _ProviderExploded(RuntimeError):
        pass

    with pytest.raises(_ProviderExploded):
        with paid_call_guard("embedding"):
            raise _ProviderExploded
    rows = _state(path)["reservations"]
    assert [row["outcome"] for row in rows] == ["success", "failure"]
    # A failed call is still charged: the provider may well have billed it.
    assert ledger_state(path).committed_micro_usd == 200
    assert ledger_state(path).units_by_category["embedding"] == 2


def test_a_crash_between_reserve_and_reconcile_leaks_no_unaccounted_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decisive property: an abandoned reservation is already charged."""
    path = _configure(monkeypatch, approved_test_envelope(
        tmp_path, limits={"answer": 0, "auxiliary": 0, "embedding": 2, "rerank": 0},
    ))
    # Simulate a process that dies the instant after reserving: the reservation
    # exists, nothing ever reconciles it, and no refund path exists.
    abandoned = reserve_paid_call("embedding")
    before = ledger_state(path)
    assert before.committed_micro_usd == 100
    assert before.reserved_rows == 1 and before.settled_rows == 0

    # A fresh process sees the abandoned charge and spends the remainder only.
    reserve_paid_call("embedding")
    after = ledger_state(path)
    assert after.committed_micro_usd == 200
    assert after.units_by_category["embedding"] == 2
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_category_exhausted"

    # Even a late reconciliation of the abandoned row cannot free budget.
    assert reconcile_paid_call(abandoned, outcome="failure") is True
    assert ledger_state(path).committed_micro_usd == 200
    with pytest.raises(PaidCallRefused):
        reserve_paid_call("embedding")


def test_a_failed_settlement_does_not_destroy_an_already_paid_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spend is committed at reserve time, so settlement never raises."""
    path = _configure(monkeypatch, approved_test_envelope(tmp_path))
    reservation = reserve_paid_call("embedding")
    forged = Reservation(
        reservation_id="0" * 32, category="embedding", units=1,
        committed_micro_usd=100, ledger_path=str(path),
    )
    assert reconcile_paid_call(forged, outcome="success") is False
    assert reconcile_paid_call(reservation, outcome="success") is True
    with pytest.raises(TypeError):
        reconcile_paid_call(object(), outcome="success")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        reconcile_paid_call(reservation, outcome="maybe")
    with pytest.raises(ValueError):
        reconcile_paid_call(reservation, outcome="success", actual_micro_usd=-1)


# ---------------------------------------------------------------------------
# Tamper resistance
# ---------------------------------------------------------------------------


def test_editing_the_envelope_is_not_a_top_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _configure(monkeypatch, approved_test_envelope(
        tmp_path, limits={"answer": 0, "auxiliary": 0, "embedding": 1, "rerank": 0},
    ))
    reserve_paid_call("embedding")
    with pytest.raises(PaidCallRefused) as exhausted:
        reserve_paid_call("embedding")
    assert exhausted.value.code == "ledger_category_exhausted"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["limits"]["embedding"] = 4
    payload["max_estimated_micro_usd"] = 400
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_envelope_changed"


@pytest.mark.parametrize("mutation", [
    {"version": 2},
    {"reservations": "many"},
    {"extra": 1},
])
def test_a_tampered_state_file_refuses_instead_of_being_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: dict
) -> None:
    path = _configure(monkeypatch, approved_test_envelope(tmp_path))
    reserve_paid_call("embedding")
    state_path = Path(str(path) + ".state.json")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.update(mutation)
    state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    state_path.chmod(0o600)
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding")
    assert refusal.value.code == "ledger_state_invalid"


def test_a_row_edited_to_look_cheaper_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _configure(monkeypatch, approved_test_envelope(tmp_path))
    reserve_paid_call("rerank")
    state_path = Path(str(path) + ".state.json")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["reservations"][0]["committed_micro_usd"] = 1
    state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    state_path.chmod(0o600)
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("rerank")
    assert refusal.value.code == "ledger_state_invalid"


def test_a_clock_moved_backwards_cannot_reopen_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _configure(monkeypatch, approved_test_envelope(tmp_path))
    now = datetime.now(timezone.utc)
    reserve_paid_call("embedding", now=now)
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("embedding", now=now - timedelta(minutes=1))
    assert refusal.value.code == "ledger_clock_regressed"
    assert len(_state(path)["reservations"]) == 1


def test_an_evaluation_policy_envelope_can_never_be_spent_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The evaluation ledger lives in scr/stores/library and stays there."""
    evaluation = tmp_path / "evaluation.json"
    evaluation.write_text(json.dumps({"version": 1, "limit": 60, "attempts": []}), encoding="utf-8")
    evaluation.chmod(0o600)
    _configure(monkeypatch, evaluation)
    with pytest.raises(PaidCallRefused) as refusal:
        reserve_paid_call("answer")
    assert refusal.value.code == "ledger_envelope_invalid"


def test_this_infrastructure_module_imports_no_retrieval_or_evaluation_policy() -> None:
    """Keeps the gateway-importable side of the split clean."""
    import ast

    tree = ast.parse(Path(ledger.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported == {
        "__future__", "contextlib", "dataclasses", "datetime", "hashlib",
        "pathlib", "typing", "uuid", "fcntl", "json", "os", "tempfile",
        "scr.observability",
    }
    assert not any(name.startswith("scr.stores") for name in imported)


# ---------------------------------------------------------------------------
# Student data
# ---------------------------------------------------------------------------


def test_no_cost_event_can_carry_student_identifying_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no parameter, row or metric field through which text can enter."""
    path = _configure(monkeypatch, approved_test_envelope(tmp_path))
    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        ledger, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True
    )

    # 1. The public surface accepts no text at all.
    for call in (
        lambda: reserve_paid_call("embedding", query=STUDENT_TEXT),
        lambda: reserve_paid_call("embedding", user_id="student-7781"),
        lambda: reserve_paid_call("embedding", filename="ophtho-302.pdf"),
        lambda: paid_call_guard("embedding", note=STUDENT_TEXT).__enter__(),
    ):
        with pytest.raises(TypeError):
            call()
    # A text category is a refusal, never a recorded label.
    with pytest.raises(PaidCallRefused):
        reserve_paid_call(STUDENT_TEXT)

    # 2. Real traffic, then a refusal, then an exhausted category.
    with paid_call_guard("rerank"):
        pass
    reservation = reserve_paid_call("answer")
    reconcile_paid_call(reservation, outcome="failure")

    # 3. Nothing the ledger wrote to disk contains the planted text.
    for candidate in tmp_path.iterdir():
        assert STUDENT_TEXT not in candidate.read_bytes().decode("utf-8", "replace")
        assert "ophtho-302" not in candidate.name
    rows = _state(path)["reservations"]
    assert rows and all(set(row) == ledger._ROW_KEYS for row in rows)
    assert all(
        isinstance(row[key], (int, str)) and (not isinstance(row[key], str) or len(row[key]) <= 64)
        for row in rows for key in row
    )

    # 4. Every metric this module emits survives the observability allowlist
    #    unchanged, and carries only finite, non-caller-derived values.
    assert emitted
    safe_fields = {"stage", "provider", "outcome", "count", "error_code"}
    paid_fields = {"paid_category", "paid_site", "ledger_mode", "provider", "count"}
    for event, fields in emitted:
        assert event in {"stage_begin", "stage_end", "stage_failure", "paid_call"}
        if event == "paid_call":
            assert set(fields) == paid_fields
            assert fields["ledger_mode"] == "metered"
            assert fields["paid_category"] in PAID_CATEGORIES
            assert fields["paid_site"] in PAID_CALL_SITES
        else:
            assert set(fields) <= safe_fields
            assert fields["stage"] in set(ledger._CATEGORY_STAGES.values())
        assert fields["provider"] == "gateway"
        assert fields.get("error_code", "ledger_not_configured") in ledger.REFUSAL_CODES
        payload = _safe_payload(event, dict(fields))
        assert payload["event"] == event
        assert "[redacted]" not in set(map(str, payload.values()))
        for key, value in fields.items():
            assert payload[key] == value


def test_a_refusal_metric_reaches_observability_without_a_free_text_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refusals are observable, but only through the shared safe policy."""
    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        ledger, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True
    )
    # Configured, but the envelope is missing: a refusal, never a paid_call.
    monkeypatch.setenv(LEDGER_PATH_ENV, str(tmp_path / "absent.json"))
    with pytest.raises(PaidCallRefused):
        reserve_paid_call("embedding")
    assert emitted == [(
        "stage_failure",
        {"stage": "embedding", "provider": "gateway", "outcome": "failure",
         "error_code": "ledger_path_unsafe"},
    )]
    # An expired envelope refuses the same way, with its own finite code.
    emitted.clear()
    now = datetime.now(timezone.utc)
    _configure(monkeypatch, approved_test_envelope(
        tmp_path, starts_at=(now - timedelta(hours=2)).isoformat(),
        expires_at=(now - timedelta(minutes=1)).isoformat(),
    ))
    with pytest.raises(PaidCallRefused):
        reserve_paid_call("embedding")
    assert emitted == [(
        "stage_failure",
        {"stage": "embedding", "provider": "gateway", "outcome": "failure", "error_code": "ledger_expired"},
    )]


def test_the_state_snapshot_exposes_counts_but_no_identifiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _configure(monkeypatch, approved_test_envelope(tmp_path))
    reserve_paid_call("embedding")
    snapshot = ledger_state(path)
    rendered = json.dumps({
        "allocation_id": snapshot.allocation_id,
        "committed_micro_usd": snapshot.committed_micro_usd,
        "units_by_category": dict(snapshot.units_by_category),
        "limits": dict(snapshot.limits),
    })
    assert STUDENT_TEXT not in rendered
    assert snapshot.units_by_category["embedding"] == 1
