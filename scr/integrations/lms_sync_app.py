"""Composition root of the LMS sync (M13, T12).

The sync service (``scr/stores/library/lms_sync.py``) is ``library`` and must
not import the ``raven`` slice; the signed bridge reader
(``scr/integrations/lms_reader.py``) is ``raven``.  This module is the only
place the two meet, so it is mapped to ``composition_root``
(``test/inventory/non_rag_inventory.py``): it constructs collaborators from
both and owns no behaviour of its own.

* ``build_lms_sync`` -- for the worker process: reads ``LmsSyncSettings``
  strictly (``RAVEN_LMS_SYNC_ENABLED``, default ``false``;
  ``RAVEN_LMS_SYNC_INTERVAL_SECONDS``, default 3600), refuses to start when
  the sync is on and ``RAVEN_LMS_SYNC_PRINCIPAL`` is missing or malformed
  (production turns the sync on by default since 2026-10-13, so an unset
  principal must be a loud startup error, never a sync that silently does
  nothing), builds one
  ``FrappeLmsReader`` from ``LmsReaderSettings.from_environment()`` and hands
  it, with the reader's transient error type, to ``LmsSyncService``.  Disabled,
  it builds nothing and reads no reader setting.
* ``main`` -- the LMS-enabled worker run mode: ``python -m
  scr.integrations.lms_sync_app`` runs ``scr.stores.library.worker`` with
  ``build_worker_lms_sync`` (the factory above plus, in ``rest`` mode, the
  change poller).  ``python -m scr.stores.library.worker`` stays the worker
  without the sync.

The reader by ``RAVEN_INTEGRATION_MODE`` (review-fix-a, 2026-11-01)
--------------------------------------------------------------------
* ``legacy_bridge``: ``FrappeLmsReader``, the signed client of the deleted
  bridge's LMS methods (URLs from ``RAVEN_BRIDGE_CALLBACK_URL``), and the
  principal check above.  Kept, unchanged.
* ``rest`` (the default): ``FrappeRestLmsReader`` over the shared
  ``FrappeRestClient`` and the read-only service account.  It needs no
  ``RAVEN_LMS_SYNC_PRINCIPAL`` (nothing is signed) and no bridge URL.
  Both satisfy ``LmsContentReader`` and raise ``LmsReaderUnavailable``, so the
  service and its transient error type are the same.

The trigger in ``rest`` mode
----------------------------
The bridge's change notice (``POST /v1/admin/lms-sync/notify``) is gone with
the bridge.  The worker's periodic full sync (``RAVEN_LMS_SYNC_INTERVAL_SECONDS``)
still runs, and ``build_worker_lms_sync`` adds the REST change poller
(``frappe_rest/lms_changes.py``, ``RAVEN_LMS_CHANGE_POLL_*``) as a daemon
thread of the worker: it lists the four LMS doctypes by ``modified`` from a
leased cursor in ``rag_raven_inbox_cursors`` and hands each change to the
same ``LmsSyncJobRequester`` the notify route used.  No code in the
university's bench, and no new table.
* ``install_lms_sync_requester`` -- for the API: puts the notice requester on
  ``app.state.lms_sync_requester``, the attribute the notify route (T13)
  reads.  It is ``None`` while the library runtime is not mounted or while
  ``RAVEN_LMS_SYNC_ENABLED`` is not ``true``: no worker would ever run the
  job a notice queues, so the route refuses it explicitly instead of
  accepting work that never happens.  The API and the worker read the same
  variable (``infrastructure/raven_isolated/api.compose.yml`` and
  ``infrastructure/production/compose.yml`` give both the same value, and both
  run the worker through ``main`` below).
"""
from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Mapping
from typing import Any

from scr.DB.crud.raven_inbox_cursor import SqlAlchemyInboxCursorStore
from scr.integrations.frappe_rest.composition import RavenIntegration, raven_integration_from_environment
from scr.integrations.frappe_rest.lms_changes import LmsChangePollRunner
from scr.integrations.frappe_rest.settings import RavenIntegrationSettings
from scr.integrations.lms_contract import validate_lms_sync_principal
from scr.integrations.lms_reader import LmsReaderUnavailable
from scr.integrations.lms_sync_alert import build_lms_sync_alert
from scr.integrations.model_gateway_readiness import SyncModelGatewayReadiness
from scr.stores.library import worker as library_worker
from scr.stores.library.lms_sync import LmsSyncJobRequester, LmsSyncService, LmsSyncSettings
from scr.stores.library.storage import LibraryOriginalStore

__all__ = ["build_lms_sync", "build_worker_lms_sync", "install_lms_sync_requester", "main"]

LOGGER = logging.getLogger("rag.library.lms_sync")

#: The change poller threads this process started (kept so they are not lost).
_CHANGE_POLL_RUNNERS: list[LmsChangePollRunner] = []


def _require_legacy_principal(source: Mapping[str, str]) -> None:
    try:
        validate_lms_sync_principal((source.get("RAVEN_LMS_SYNC_PRINCIPAL") or "").strip())
    except ValueError:
        # The value is never echoed: only the variable and what it must be.
        raise RuntimeError(
            "RAVEN_LMS_SYNC_ENABLED=true requires RAVEN_LMS_SYNC_PRINCIPAL: <label>@service.invalid, "
            "equal to the bench's raven_chat_bridge_lms_sync_principal (or set RAVEN_LMS_SYNC_ENABLED=false)"
        ) from None


def build_lms_sync(
    *,
    session_factory: Callable[[], object],
    originals: LibraryOriginalStore,
    environ: Mapping[str, str] | None = None,
    reader_factory: Callable[[], object] | None = None,
    integration: RavenIntegration | None = None,
) -> tuple[LmsSyncService, int] | None:
    """The worker's LMS sync service and reconciliation interval, or ``None`` when disabled."""

    settings = LmsSyncSettings.from_environment(environ)
    if not settings.enabled:
        return None
    source = os.environ if environ is None else environ
    mode = integration.mode if integration is not None else RavenIntegrationSettings.from_environment(source).mode
    if mode == "legacy_bridge":
        _require_legacy_principal(source)
    if reader_factory is None:
        resolved = integration if integration is not None else raven_integration_from_environment(environ)
        reader_factory = resolved.lms_content_reader
    service = LmsSyncService(
        reader=reader_factory(),  # type: ignore[arg-type]
        session_factory=session_factory,  # type: ignore[arg-type]
        originals=originals,
        transient_errors=(LmsReaderUnavailable,),
    )
    return service, settings.interval_seconds


def build_worker_lms_sync(
    *,
    session_factory: Callable[[], object],
    originals: LibraryOriginalStore,
    environ: Mapping[str, str] | None = None,
    integration: RavenIntegration | None = None,
    start: bool = True,
) -> tuple[LmsSyncService, int] | None:
    """``build_lms_sync`` for the worker process, plus the REST change poller (``rest`` mode)."""

    settings = LmsSyncSettings.from_environment(environ)
    if not settings.enabled:
        return None
    resolved = integration if integration is not None else raven_integration_from_environment(environ)
    built = build_lms_sync(session_factory=session_factory, originals=originals, environ=environ, integration=resolved)
    poller = resolved.lms_change_poller(
        cursor_store=SqlAlchemyInboxCursorStore(session_factory),
        sink=LmsSyncJobRequester(session_factory),  # type: ignore[arg-type]
    )
    if poller is not None:
        runner = LmsChangePollRunner(poller, settings=resolved.lms_change_settings)
        _CHANGE_POLL_RUNNERS.append(runner)
        if start:
            runner.start()
        LOGGER.info("lms_change_poller_started interval_seconds=%s", resolved.lms_change_settings.interval_seconds)
    return built


def install_lms_sync_requester(app: object, *, environ: Mapping[str, str] | None = None) -> None:
    """Expose the debounced sync requester to the notify route, or ``None``.

    ``RAVEN_LMS_SYNC_ENABLED`` is parsed strictly, as the worker parses it: a
    malformed value refuses API startup rather than silently disabling.
    """

    state: Any = app.state  # type: ignore[attr-defined]
    session_factory = getattr(state, "raven_chat_session_factory", None)
    enabled = LmsSyncSettings.from_environment(environ).enabled
    if not enabled or getattr(state, "rag_library_runtime", None) is None or not callable(session_factory):
        state.lms_sync_requester = None
        return
    state.lms_sync_requester = LmsSyncJobRequester(session_factory)


def main(argv: list[str] | None = None) -> None:
    """Run the library worker with the LMS sync (when ``RAVEN_LMS_SYNC_ENABLED=true``)."""

    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments:
        raise SystemExit("usage: python -m scr.integrations.lms_sync_app")
    library_worker.run_library_worker_from_environment(
        lms_sync_factory=build_worker_lms_sync, model_probe=_model_probe_from_environment(),
        alert_sink=_alert_sink_from_environment(),
    )


def _alert_sink_from_environment() -> Any:
    """The optional Raven DM alert for a failed sync (C2); ``None`` while its channel is empty."""

    if not (os.environ.get("RAG_LMS_SYNC_ALERT_RAVEN_CHANNEL") or "").strip():
        return None
    return build_lms_sync_alert(raven_integration_from_environment())


def _model_probe_from_environment() -> SyncModelGatewayReadiness | None:
    """The gateway readiness probe the worker waits on while the GPU starts (2026-11-04)."""

    url = (os.environ.get("MODEL_GATEWAY_URL") or "").strip()
    return SyncModelGatewayReadiness(gateway_url=url) if url else None


if __name__ == "__main__":  # pragma: no cover - supervisor entrypoint
    main()
