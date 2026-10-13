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
  scr.integrations.lms_sync_app`` runs ``scr.stores.library.worker`` with the
  factory above.  ``python -m scr.stores.library.worker`` stays the worker
  without the sync.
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

import os
import sys
from collections.abc import Callable, Mapping

from scr.integrations.lms_contract import validate_lms_sync_principal
from scr.integrations.lms_reader import FrappeLmsReader, LmsReaderSettings, LmsReaderUnavailable
from scr.stores.library import worker as library_worker
from scr.stores.library.lms_sync import LmsSyncJobRequester, LmsSyncService, LmsSyncSettings
from scr.stores.library.storage import LibraryOriginalStore

__all__ = ["build_lms_sync", "install_lms_sync_requester", "main"]


def build_lms_sync(
    *,
    session_factory: Callable[[], object],
    originals: LibraryOriginalStore,
    environ: Mapping[str, str] | None = None,
    reader_factory: Callable[[], object] | None = None,
) -> tuple[LmsSyncService, int] | None:
    """The worker's LMS sync service and reconciliation interval, or ``None`` when disabled."""

    settings = LmsSyncSettings.from_environment(environ)
    if not settings.enabled:
        return None
    source = os.environ if environ is None else environ
    try:
        validate_lms_sync_principal((source.get("RAVEN_LMS_SYNC_PRINCIPAL") or "").strip())
    except ValueError:
        # The value is never echoed: only the variable and what it must be.
        raise RuntimeError(
            "RAVEN_LMS_SYNC_ENABLED=true requires RAVEN_LMS_SYNC_PRINCIPAL: <label>@service.invalid, "
            "equal to the bench's raven_chat_bridge_lms_sync_principal (or set RAVEN_LMS_SYNC_ENABLED=false)"
        ) from None
    reader = reader_factory() if reader_factory is not None else FrappeLmsReader(LmsReaderSettings.from_environment())
    service = LmsSyncService(
        reader=reader,  # type: ignore[arg-type]
        session_factory=session_factory,  # type: ignore[arg-type]
        originals=originals,
        transient_errors=(LmsReaderUnavailable,),
    )
    return service, settings.interval_seconds


def install_lms_sync_requester(app: object, *, environ: Mapping[str, str] | None = None) -> None:
    """Expose the debounced sync requester to the notify route, or ``None``.

    ``RAVEN_LMS_SYNC_ENABLED`` is parsed strictly, as the worker parses it: a
    malformed value refuses API startup rather than silently disabling.
    """

    state = app.state  # type: ignore[attr-defined]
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
    library_worker.run_library_worker_from_environment(lms_sync_factory=build_lms_sync)


if __name__ == "__main__":  # pragma: no cover - supervisor entrypoint
    main()
