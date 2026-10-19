"""Durable reservation ledger in front of every paid model call.

Which side of the split this module sits on
-------------------------------------------
This module is **technical infrastructure**, not retrieval or evaluation
policy.  It sits alongside ``scr/observability.py`` and ``scr/prompt_budget.py``
precisely so that the separately deployed model gateway may import it under the
documented infrastructure exemption, exactly as it already imports
``scr.observability``.

The *evaluation policy* ledger — ``scr/stores/library/evaluation_budget.py`` —
stays where it is and must never become reachable from the gateway.  That split
is kept sharp structurally:

* This module imports nothing from ``scr.stores`` (and must never do so).
* ``evaluation_budget``'s envelopes declare no ``scope``; the envelopes read
  here must declare ``scope == LEDGER_SCOPE``.  An evaluation allocation
  therefore cannot be pointed at this guard, and a serving allocation cannot be
  pointed at the evaluator.  The two ledgers can never be mistaken for or
  spent against each other.

What it is for
--------------
Before this module existed there was no cost guard anywhere in the application:
a single file upload, one ``/v1/nlp/search`` call (a route since removed), or one
completed Raven job issued paid Modal calls with nothing in front of them.

The ledger is opt-in (M4.12, the owner's decision of 2026-10-12)
-----------------------------------------------------------------
The project owner decided on 2026-10-12 to take the budget out of the code.
Asked which budget he meant, he chose, verbatim, «مفيش ledger في أي مكان»
("no ledger anywhere"): the ledger is lifted even from production, so there is
no cap in code at all and cost is controlled by the Modal bill alone.  This
reverses the earlier rule that an unconfigured guard refuses.

* **Unconfigured** (``RAVEN_MODEL_COST_LEDGER_PATH`` unset or blank, and no
  explicit ``path``): the guard reserves nothing and the paid call proceeds
  *unmetered*.  It still emits one ``paid_call`` event per call, with
  ``ledger_mode="unmetered"``, the closed ``paid_category`` and ``paid_site``
  labels and the unit ``count``, and ``scr/operational_metrics.py`` counts it
  in ``rag_paid_calls_total{category,site,ledger_mode}``, so the calls can be
  priced afterwards.  Nothing enforces a cap: the only money guard left is the
  Modal workspace budget and ``tools/check_modal_runtime_cost.py``.
* **Configured**: every invariant below holds exactly as before.  An unsafe
  path, a missing, unreadable or malformed envelope, an inactive or expired
  window, or an exhausted cap refuses with ``PaidCallRefused``.  Setting the
  variable is the one switch back to enforcement; nothing turns enforcement
  off for a configured ledger.

To undo the decision, make ``reserve_paid_call`` raise
``PaidCallRefused("ledger_not_configured")`` again when no path is configured
(``configured_ledger_path`` still does exactly that, for callers that need an
envelope).

Invariants carried over from ``evaluation_budget.py`` (configured ledger)
-------------------------------------------------------------------------
1. **Fail closed once configured.**  A configured but unsafe path, an
   unreadable or malformed envelope, an inactive or expired window, or an
   exhausted cap all *refuse*.  There is no environment variable, flag or
   argument that turns enforcement off for a configured ledger.  An
   unconfigured ledger does not refuse (M4.12, above).
2. **A reservation is never refunded.**  Cost is committed at reserve time,
   before the call is issued, because a crash may have happened *after* the
   provider billed.  Reconciliation can only raise a committed amount, never
   lower it, and never deletes a row.
3. **Versioned, explicitly approved envelopes** with exact key-set equality.
   An unknown ``version``, a missing key or an unexpected extra key refuses
   rather than being interpreted leniently.
4. **Scope binding** (see above) plus active-window validation: UTC-only
   timestamps, a bounded maximum window length, and ``starts_at <= now <
   expires_at``.
5. **Private regular files only**: no symlink, no group/other permission bits,
   and a hard size bound before parsing.
6. **Atomic, locked writes**: exclusive ``flock`` around read-modify-write, then
   ``mkstemp`` + ``fsync`` + ``os.replace`` + directory ``fsync``.
7. **Monotonic time**: a ``last_seen_at`` that moves backwards refuses, so the
   window cannot be re-opened by moving the clock.
8. **Full revalidation of every existing row on every reservation.**  The state
   file is never trusted; a tampered or over-cap state file refuses instead of
   being repaired.
9. **Envelope digest binding**: the state file records the envelope digest, so
   editing the envelope to top it up refuses instead of silently granting more.
10. **Per-category caps and a global money cap**, both checked before append.
11. **Duplicate reservation identifiers are rejected.**

Student data
------------
No cost event in this module can carry student-identifying text, structurally:
every public entry point accepts only a category drawn from a closed set, a
call-site label drawn from the closed ``PAID_CALL_SITES`` set (anything else is
recorded as ``unspecified``) and small integers.  There is no parameter through which query text, a file name or
a user identifier could enter, reservation identifiers are generated here from
``uuid4``, and ledger rows have a closed key set of constrained scalars.  Metric
emission goes exclusively through ``scr.observability.log_metric``, which
allowlists its own fields; this module declares no second logging policy.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Iterator, Mapping
from uuid import uuid4
import fcntl
import json
import os
import tempfile

from scr.observability import log_metric

__all__ = [
    "LEDGER_PATH_ENV",
    "LEDGER_SCOPE",
    "PAID_CATEGORIES",
    "PAID_CALL_SITES",
    "PAID_CATEGORY_CEILINGS",
    "MAX_LEDGER_MICRO_USD",
    "MAX_LEDGER_WINDOW_SECONDS",
    "MAX_RESERVATION_UNITS",
    "PaidCallRefused",
    "Reservation",
    "LedgerState",
    "configured_ledger_path",
    "configured_ledger_path_or_none",
    "reserve_paid_call",
    "reconcile_paid_call",
    "paid_call_guard",
    "ledger_state",
]


LEDGER_PATH_ENV = "RAVEN_MODEL_COST_LEDGER_PATH"

# Binds an envelope to the serving guard. ``evaluation_budget`` envelopes carry
# no ``scope`` key at all, so neither ledger can be spent against the other.
LEDGER_SCOPE = "raven-serving-paid-models-v1"

PAID_CATEGORIES = ("answer", "auxiliary", "embedding", "rerank")

# The closed set of call-site labels a ``paid_call`` event may carry: one per
# ``paid_call_guard`` site (CLAUDE.md section 2.2), plus ``unspecified`` for a
# caller that names none.  A label is never derived from caller input.
PAID_CALL_SITE_UNSPECIFIED = "unspecified"
PAID_CALL_SITES = frozenset({
    "chat_completion",         # raven_chat_service.MedMoHttpChatClient._completion
    "chat_stream_completion",  # raven_chat_service.MedMoHttpChatClient._stream_completion
    "query_rewrite",           # scr/stores/library/query_rewriter.py
    "dense_embedding",         # ModalBGEEmbeddingProvider
    "hybrid_embedding",        # ModalBGEHybridEmbeddingProvider
    "rerank",                  # modal_bge_reranker
    PAID_CALL_SITE_UNSPECIFIED,
})

# Hard ceilings an approved envelope may not exceed. These are deliberately
# modest: the paid account is near exhaustion, and a ceiling is cheaper to
# raise deliberately than an overspend is to undo.
PAID_CATEGORY_CEILINGS: Mapping[str, int] = {
    "answer": 200,
    "auxiliary": 50,
    "embedding": 5_000,
    "rerank": 2_000,
}
MAX_LEDGER_MICRO_USD = 10_000_000  # $10.00, an operational estimate not a bill
MAX_LEDGER_WINDOW_SECONDS = 4 * 3600
MAX_RESERVATION_UNITS = 256
MAX_LEDGER_FILE_BYTES = 4_000_000
MAX_RESERVATION_ROWS = sum(PAID_CATEGORY_CEILINGS.values())

_ENVELOPE_KEYS = frozenset({
    "version", "scope", "approval", "allocation_id", "starts_at", "expires_at",
    "limits", "estimated_micro_usd_per_call", "max_estimated_micro_usd",
})
_STATE_KEYS = frozenset({"version", "allocation_digest", "last_seen_at", "reservations"})
_ROW_KEYS = frozenset({
    "reservation_id", "category", "units", "committed_micro_usd",
    "reserved_at", "state", "outcome",
})
_ROW_STATES = frozenset({"reserved", "settled"})
_ROW_OUTCOMES = frozenset({"pending", "success", "failure"})
_HEX = frozenset("0123456789abcdef")

# ``scr.observability`` allowlists its own stage vocabulary; refusing to invent
# a label keeps this module from becoming a second logging policy.
_CATEGORY_STAGES = {
    "answer": "generation",
    "auxiliary": "dispatch",
    "embedding": "embedding",
    "rerank": "rerank",
}

# A finite refusal vocabulary. These are the only values that ever reach a
# metric label, and none of them derives from caller input.
REFUSAL_CODES = frozenset({
    "ledger_not_configured",
    "ledger_path_unsafe",
    "ledger_envelope_invalid",
    "ledger_envelope_changed",
    "ledger_inactive",
    "ledger_expired",
    "ledger_category_unknown",
    "ledger_category_exhausted",
    "ledger_cost_exhausted",
    "ledger_state_invalid",
    "ledger_clock_regressed",
    "ledger_reservation_duplicate",
    "ledger_write_failed",
})


class PaidCallRefused(RuntimeError):
    """A paid model call is forbidden because its budget cannot be proven.

    ``http_status`` lets a route turn this into a deliberate 503 rather than
    letting a bare exception become a 500.  ``code`` is drawn from
    ``REFUSAL_CODES`` and never contains caller input, so it is safe to log and
    safe to return as an error detail.
    """

    http_status = 503

    def __init__(self, code: str, *, category: str | None = None) -> None:
        if code not in REFUSAL_CODES:
            code = "ledger_state_invalid"
        super().__init__(code)
        self.code = code
        self.category = category if category in PAID_CATEGORIES else None


@dataclass(frozen=True, slots=True)
class Reservation:
    """Proof that budget was committed before a paid call was issued.

    ``metered`` is ``False`` for a call that proceeded with no ledger
    configured (M4.12): nothing was committed, ``committed_micro_usd`` is 0,
    ``ledger_path`` is empty and reconciliation touches no file.
    """

    reservation_id: str
    category: str
    units: int
    committed_micro_usd: int
    ledger_path: str
    metered: bool = True


@dataclass(frozen=True, slots=True)
class LedgerState:
    """A text-free snapshot for operators and tests."""

    allocation_id: str
    committed_micro_usd: int
    max_estimated_micro_usd: int
    units_by_category: Mapping[str, int]
    limits: Mapping[str, int]
    reserved_rows: int
    settled_rows: int


# ---------------------------------------------------------------------------
# File primitives
# ---------------------------------------------------------------------------


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Serialize read-modify-write on the state file across processes."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        raise PaidCallRefused("ledger_path_unsafe") from error
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _private_json(path: Path, *, code: str) -> object:
    """Read a private regular JSON file, bounded, never following a symlink."""
    try:
        if path.is_symlink() or not path.is_file():
            raise PaidCallRefused(code)
        status = path.stat()
        if status.st_mode & 0o077:
            raise PaidCallRefused(code)
        if status.st_size > MAX_LEDGER_FILE_BYTES:
            raise PaidCallRefused(code)
        return json.loads(path.read_text(encoding="utf-8"))
    except PaidCallRefused:
        raise
    except (OSError, ValueError, UnicodeDecodeError) as error:
        raise PaidCallRefused(code) from error


def _write_private_json(path: Path, data: object) -> None:
    """Replace the state file atomically and durably, or refuse."""
    try:
        descriptor, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".cost-ledger-")
    except OSError as error:
        raise PaidCallRefused("ledger_write_failed") from error
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        directory = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as error:
        raise PaidCallRefused("ledger_write_failed") from error
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _utc(value: object, *, code: str) -> datetime:
    """Accept only an explicit UTC ISO-8601 instant."""
    if not isinstance(value, str) or len(value) > 64:
        raise PaidCallRefused(code)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise PaidCallRefused(code) from error
    offset = parsed.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        raise PaidCallRefused(code)
    return parsed


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------


def configured_ledger_path_or_none() -> Path | None:
    """Return the configured envelope path, or ``None`` when none is configured.

    ``None`` (the variable unset or blank) is the opt-in default of M4.12: the
    paid call proceeds unmetered.  A *configured* path is still validated and
    refuses when it is relative, missing, a symlink or not a regular file.
    """
    value = os.environ.get(LEDGER_PATH_ENV, "").strip()
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        raise PaidCallRefused("ledger_path_unsafe")
    if path.is_symlink() or not path.is_file():
        raise PaidCallRefused("ledger_path_unsafe")
    return path


def configured_ledger_path() -> Path:
    """Return the configured envelope path, or refuse when there is none.

    For callers that need an envelope to exist: the operator snapshot
    (``ledger_state``) and the student-simulation probes.  The paid-call guard
    does not use it: since M4.12 an unconfigured guard lets the call through
    unmetered (``configured_ledger_path_or_none``).
    """
    path = configured_ledger_path_or_none()
    if path is None:
        raise PaidCallRefused("ledger_not_configured")
    return path


def approved_envelope(path: Path, *, now: datetime | None = None) -> tuple[dict, str]:
    """Validate the approved spend envelope and return it with its digest."""
    data = _private_json(path, code="ledger_envelope_invalid")
    now = now or datetime.now(timezone.utc)
    if not isinstance(data, dict) or set(data) != _ENVELOPE_KEYS:
        raise PaidCallRefused("ledger_envelope_invalid")
    if type(data["version"]) is not int or data["version"] != 1:
        raise PaidCallRefused("ledger_envelope_invalid")
    if data["scope"] != LEDGER_SCOPE or data["approval"] != "explicitly-approved":
        raise PaidCallRefused("ledger_envelope_invalid")
    allocation_id = data["allocation_id"]
    if not isinstance(allocation_id, str) or not 1 <= len(allocation_id) <= 128 or any(
        character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
        for character in allocation_id
    ):
        raise PaidCallRefused("ledger_envelope_invalid")
    limits, rates = data["limits"], data["estimated_micro_usd_per_call"]
    if (
        not isinstance(limits, dict)
        or not isinstance(rates, dict)
        or set(limits) != set(PAID_CATEGORIES)
        or set(rates) != set(PAID_CATEGORIES)
    ):
        raise PaidCallRefused("ledger_envelope_invalid")
    for category in PAID_CATEGORIES:
        if type(limits[category]) is not int or not 0 <= limits[category] <= PAID_CATEGORY_CEILINGS[category]:
            raise PaidCallRefused("ledger_envelope_invalid")
        if type(rates[category]) is not int or not 0 < rates[category] <= MAX_LEDGER_MICRO_USD:
            raise PaidCallRefused("ledger_envelope_invalid")
    maximum = data["max_estimated_micro_usd"]
    declared = sum(limits[category] * rates[category] for category in PAID_CATEGORIES)
    if type(maximum) is not int or not 0 < maximum <= MAX_LEDGER_MICRO_USD or maximum > declared:
        # The money cap must *bind* the declared calls, never exceed them.
        raise PaidCallRefused("ledger_envelope_invalid")
    starts = _utc(data["starts_at"], code="ledger_envelope_invalid")
    expires = _utc(data["expires_at"], code="ledger_envelope_invalid")
    window = (expires - starts).total_seconds()
    if not 0 < window <= MAX_LEDGER_WINDOW_SECONDS:
        raise PaidCallRefused("ledger_envelope_invalid")
    if now < starts:
        raise PaidCallRefused("ledger_inactive")
    if now >= expires:
        raise PaidCallRefused("ledger_expired")
    digest = sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return data, digest


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------


def _state_path(path: Path) -> Path:
    return Path(str(path) + ".state.json")


def _validated_state(path: Path, *, envelope: dict, digest: str, now: datetime) -> dict:
    """Revalidate every row; never repair a state file, refuse instead."""
    state_path = _state_path(path)
    if state_path.exists() or state_path.is_symlink():
        data = _private_json(state_path, code="ledger_state_invalid")
    else:
        data = {
            "version": 1,
            "allocation_digest": digest,
            "last_seen_at": now.isoformat(),
            "reservations": [],
        }
    if not isinstance(data, dict) or set(data) != _STATE_KEYS:
        raise PaidCallRefused("ledger_state_invalid")
    if type(data["version"]) is not int or data["version"] != 1:
        raise PaidCallRefused("ledger_state_invalid")
    if not isinstance(data["allocation_digest"], str) or len(data["allocation_digest"]) != 64:
        raise PaidCallRefused("ledger_state_invalid")
    if data["allocation_digest"] != digest:
        # Editing the envelope is not a top-up; it needs a new approval.
        raise PaidCallRefused("ledger_envelope_changed")
    if now < _utc(data["last_seen_at"], code="ledger_state_invalid"):
        raise PaidCallRefused("ledger_clock_regressed")
    rows = data["reservations"]
    if not isinstance(rows, list) or len(rows) > MAX_RESERVATION_ROWS:
        raise PaidCallRefused("ledger_state_invalid")
    limits, rates = envelope["limits"], envelope["estimated_micro_usd_per_call"]
    identifiers: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != _ROW_KEYS:
            raise PaidCallRefused("ledger_state_invalid")
        identifier, category = row["reservation_id"], row["category"]
        if (
            not isinstance(identifier, str)
            or len(identifier) != 32
            or any(character not in _HEX for character in identifier)
            or identifier in identifiers
        ):
            raise PaidCallRefused("ledger_state_invalid")
        if not isinstance(category, str) or category not in limits:
            raise PaidCallRefused("ledger_state_invalid")
        if type(row["units"]) is not int or not 1 <= row["units"] <= MAX_RESERVATION_UNITS:
            raise PaidCallRefused("ledger_state_invalid")
        committed = row["committed_micro_usd"]
        if type(committed) is not int or committed < row["units"] * rates[category]:
            # Reconciliation may only ever have raised the committed amount.
            raise PaidCallRefused("ledger_state_invalid")
        if row["state"] not in _ROW_STATES or row["outcome"] not in _ROW_OUTCOMES:
            raise PaidCallRefused("ledger_state_invalid")
        if (row["state"] == "reserved") != (row["outcome"] == "pending"):
            raise PaidCallRefused("ledger_state_invalid")
        _utc(row["reserved_at"], code="ledger_state_invalid")
        identifiers.add(identifier)
    counts = _units_by_category(rows)
    if any(counts[category] > limits[category] for category in PAID_CATEGORIES):
        raise PaidCallRefused("ledger_state_invalid")
    if _committed(rows) > envelope["max_estimated_micro_usd"]:
        raise PaidCallRefused("ledger_state_invalid")
    return data


def _units_by_category(rows: list) -> dict[str, int]:
    counts = {category: 0 for category in PAID_CATEGORIES}
    for row in rows:
        counts[row["category"]] += row["units"]
    return counts


def _committed(rows: list) -> int:
    return sum(row["committed_micro_usd"] for row in rows)


# ---------------------------------------------------------------------------
# Public guard
# ---------------------------------------------------------------------------


def _site_label(site: object) -> str:
    """Map a caller's site name onto the closed label set; never echo it."""
    if isinstance(site, str) and site in PAID_CALL_SITES:
        return site
    return PAID_CALL_SITE_UNSPECIFIED


def _log_paid_call(category: str, *, site: str, units: int, metered: bool) -> None:
    """One text-free cost event for every paid call the guard lets through."""
    log_metric(
        "paid_call",
        paid_category=category,
        paid_site=site,
        ledger_mode="metered" if metered else "unmetered",
        provider="gateway",
        count=units,
    )


def reserve_paid_call(
    category: str,
    *,
    units: int = 1,
    path: Path | None = None,
    now: datetime | None = None,
    site: str | None = None,
) -> Reservation:
    """Commit budget for one paid call *before* it is issued, or refuse.

    With no ledger configured and no ``path`` given (M4.12) nothing is
    committed: the call proceeds unmetered and one ``paid_call`` event records
    it.  With a ledger, the commitment is durable the moment this returns.  It
    is never refunded, because a crash after this point may have happened after
    the provider billed; see ``reconcile_paid_call``.

    Accepts only a category from ``PAID_CATEGORIES``, a site label (mapped onto
    ``PAID_CALL_SITES``) and a small unit count, so no prompt, file name or
    user identifier can enter the ledger or a cost event through it.
    """
    if not isinstance(category, str) or category not in PAID_CATEGORIES:
        raise PaidCallRefused("ledger_category_unknown")
    if type(units) is not int or not 1 <= units <= MAX_RESERVATION_UNITS:
        raise PaidCallRefused("ledger_category_unknown", category=category)
    stage = _CATEGORY_STAGES[category]
    label = _site_label(site)
    try:
        envelope_path = Path(path) if path is not None else configured_ledger_path_or_none()
    except PaidCallRefused as refusal:
        log_metric("stage_failure", stage=stage, provider="gateway", outcome="failure", error_code=refusal.code)
        raise
    if envelope_path is None:
        # M4.12: no ledger is configured, so nothing is reserved and nothing
        # caps this call.  It is still counted, by category and site.
        _log_paid_call(category, site=label, units=units, metered=False)
        log_metric("stage_begin", stage=stage, provider="gateway", count=units)
        return Reservation(
            reservation_id=uuid4().hex,
            category=category,
            units=units,
            committed_micro_usd=0,
            ledger_path="",
            metered=False,
        )
    try:
        with _locked(_state_path(envelope_path)):
            moment = now or datetime.now(timezone.utc)
            envelope, digest = approved_envelope(envelope_path, now=moment)
            state = _validated_state(envelope_path, envelope=envelope, digest=digest, now=moment)
            rows = state["reservations"]
            rate = envelope["estimated_micro_usd_per_call"][category]
            counts = _units_by_category(rows)
            if counts[category] + units > envelope["limits"][category]:
                raise PaidCallRefused("ledger_category_exhausted", category=category)
            committed = units * rate
            if _committed(rows) + committed > envelope["max_estimated_micro_usd"]:
                raise PaidCallRefused("ledger_cost_exhausted", category=category)
            if len(rows) >= MAX_RESERVATION_ROWS:
                raise PaidCallRefused("ledger_state_invalid", category=category)
            identifier = uuid4().hex
            if any(row["reservation_id"] == identifier for row in rows):
                raise PaidCallRefused("ledger_reservation_duplicate", category=category)
            rows.append({
                "reservation_id": identifier,
                "category": category,
                "units": units,
                "committed_micro_usd": committed,
                "reserved_at": moment.isoformat(),
                "state": "reserved",
                "outcome": "pending",
            })
            state["last_seen_at"] = moment.isoformat()
            _write_private_json(_state_path(envelope_path), state)
    except PaidCallRefused as refusal:
        log_metric("stage_failure", stage=stage, provider="gateway", outcome="failure", error_code=refusal.code)
        raise
    _log_paid_call(category, site=label, units=units, metered=True)
    log_metric("stage_begin", stage=stage, provider="gateway", count=units)
    return Reservation(
        reservation_id=identifier,
        category=category,
        units=units,
        committed_micro_usd=committed,
        ledger_path=str(envelope_path),
    )


def reconcile_paid_call(
    reservation: Reservation,
    *,
    outcome: str,
    actual_micro_usd: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Settle a reservation after the call returned, or after it failed.

    Reconciliation is **monotone**: it marks the row settled and may only raise
    the committed amount to a measured actual.  It never lowers a commitment and
    never removes a row, so an unreconciled reservation — a crash mid-call — is
    already fully charged and cannot leak unaccounted spend.

    Returns ``False`` without raising when the state file cannot be updated: the
    spend was already committed at reserve time, so a failed settlement is an
    operational signal, not a reason to destroy the caller's result.

    An unmetered reservation (no ledger configured, M4.12) has no row to
    settle: it records the stage outcome and returns ``True``.
    """
    if not isinstance(reservation, Reservation):
        raise TypeError("reconciliation requires a Reservation")
    if outcome not in {"success", "failure"}:
        raise ValueError("reconciliation outcome must be success or failure")
    if actual_micro_usd is not None and (
        type(actual_micro_usd) is not int or not 0 <= actual_micro_usd <= MAX_LEDGER_MICRO_USD
    ):
        raise ValueError("actual cost must be a bounded non-negative integer of micro USD")
    stage = _CATEGORY_STAGES[reservation.category]
    if not reservation.metered:
        log_metric("stage_end", stage=stage, provider="gateway", outcome=outcome, count=reservation.units)
        return True
    envelope_path = Path(reservation.ledger_path)
    try:
        with _locked(_state_path(envelope_path)):
            moment = now or datetime.now(timezone.utc)
            # The window may legitimately have closed while the call was in
            # flight, so settlement validates the envelope's shape and digest
            # without requiring it to still be active.
            data = _private_json(envelope_path, code="ledger_envelope_invalid")
            digest = sha256(
                json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            state = _private_json(_state_path(envelope_path), code="ledger_state_invalid")
            if not isinstance(state, dict) or set(state) != _STATE_KEYS or state["allocation_digest"] != digest:
                raise PaidCallRefused("ledger_state_invalid")
            rows = state["reservations"]
            if not isinstance(rows, list):
                raise PaidCallRefused("ledger_state_invalid")
            matched = [
                row for row in rows
                if isinstance(row, dict) and row.get("reservation_id") == reservation.reservation_id
            ]
            if len(matched) != 1:
                raise PaidCallRefused("ledger_state_invalid")
            row = matched[0]
            if set(row) != _ROW_KEYS or row["category"] != reservation.category:
                raise PaidCallRefused("ledger_state_invalid")
            row["state"] = "settled"
            row["outcome"] = outcome
            if actual_micro_usd is not None:
                row["committed_micro_usd"] = max(int(row["committed_micro_usd"]), actual_micro_usd)
            if moment >= _utc(state["last_seen_at"], code="ledger_state_invalid"):
                state["last_seen_at"] = moment.isoformat()
            _write_private_json(_state_path(envelope_path), state)
    except PaidCallRefused as refusal:
        log_metric("stage_failure", stage=stage, provider="gateway", outcome="failure", error_code=refusal.code)
        return False
    log_metric("stage_end", stage=stage, provider="gateway", outcome=outcome, count=reservation.units)
    return True


@contextmanager
def paid_call_guard(
    category: str,
    *,
    units: int = 1,
    path: Path | None = None,
    site: str | None = None,
) -> Iterator[Reservation]:
    """Reserve before the paid call and settle after it, success or failure.

    Any exception inside the body — including a cancellation — settles the
    reservation as a failure and propagates.  The commitment stands either way.
    With no ledger configured (M4.12) the body runs unmetered and the call is
    only counted.  ``site`` names the dispatch site from ``PAID_CALL_SITES``.
    """
    reservation = reserve_paid_call(category, units=units, path=path, site=site)
    try:
        yield reservation
    except BaseException:
        reconcile_paid_call(reservation, outcome="failure")
        raise
    reconcile_paid_call(reservation, outcome="success")


def ledger_state(path: Path | None = None) -> LedgerState:
    """Return a text-free snapshot of committed spend for operators and tests."""
    envelope_path = Path(path) if path is not None else configured_ledger_path()
    with _locked(_state_path(envelope_path)):
        data = _private_json(envelope_path, code="ledger_envelope_invalid")
        if not isinstance(data, dict) or set(data) != _ENVELOPE_KEYS:
            raise PaidCallRefused("ledger_envelope_invalid")
        digest = sha256(
            json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        state_path = _state_path(envelope_path)
        if state_path.exists() or state_path.is_symlink():
            state = _private_json(state_path, code="ledger_state_invalid")
        else:
            state = {"version": 1, "allocation_digest": digest, "last_seen_at": None, "reservations": []}
        if not isinstance(state, dict) or not isinstance(state.get("reservations"), list):
            raise PaidCallRefused("ledger_state_invalid")
        if state.get("allocation_digest") != digest:
            raise PaidCallRefused("ledger_envelope_changed")
        rows = [row for row in state["reservations"] if isinstance(row, dict)]
        if len(rows) != len(state["reservations"]):
            raise PaidCallRefused("ledger_state_invalid")
        counts = {category: 0 for category in PAID_CATEGORIES}
        committed = 0
        reserved = settled = 0
        for row in rows:
            if row.get("category") not in counts or type(row.get("units")) is not int:
                raise PaidCallRefused("ledger_state_invalid")
            if type(row.get("committed_micro_usd")) is not int:
                raise PaidCallRefused("ledger_state_invalid")
            counts[row["category"]] += row["units"]
            committed += row["committed_micro_usd"]
            if row.get("state") == "reserved":
                reserved += 1
            else:
                settled += 1
        return LedgerState(
            allocation_id=data["allocation_id"],
            committed_micro_usd=committed,
            max_estimated_micro_usd=data["max_estimated_micro_usd"],
            units_by_category=dict(counts),
            limits=dict(data["limits"]),
            reserved_rows=reserved,
            settled_rows=settled,
        )
