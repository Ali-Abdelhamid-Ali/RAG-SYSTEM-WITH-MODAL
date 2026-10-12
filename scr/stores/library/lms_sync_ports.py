"""The library's port for an LMS change notice (M13, T13 -> T12).

``POST /v1/admin/lms-sync/notify`` (``scr/integrations/lms_sync_api.py``)
accepts one bridge-signed ``LmsSyncNotice`` and hands it to the object the
composition root put on ``app.state.lms_sync_requester``.  This module only
declares that object's shape; the real requester is T12's LMS sync worker
(``scr/stores/library/lms_sync.py``), wired by the composition root.  With no
requester installed the route answers 503 ``lms_sync_unavailable``: it fails
closed and never queues work on its own.

The port is generic over the notice type on purpose.  Naming the
``lms_contract`` model here would add a ``library -> raven`` import edge,
which ``module_independence`` counts even in the sanctioned direction, for a
file that only declares a shape (the same reasoning as ``lms_ports.py``).
The implementation binds it, e.g. ``LmsSyncRequester[LmsSyncNotice]``.

What an implementation must do
------------------------------
* **Merge, do not run.**  The bridge sends one notice per changed document,
  and a teacher editing a course sends many in a row.  ``request`` records
  that a sync is wanted (debounced, e.g. 60 s, into one ``lms_sync`` job) and
  returns; it never reads the LMS or indexes inside the HTTP request.
* **Treat the notice as a hint.**  The sync re-reads the catalogue and the
  lessons through the signed read methods; nothing in a notice is content.
* **Fail by raising.**  Any exception becomes 503 ``lms_sync_unavailable``
  (the bridge does not retry; the periodic reconciliation covers a miss).
  ``request`` runs in a worker thread, so it may block briefly on its own
  database write.
"""

from __future__ import annotations

from typing import Generic, Protocol, TypeVar, runtime_checkable

__all__ = ["LmsSyncRequester"]

NoticeT_contra = TypeVar("NoticeT_contra", contravariant=True)


@runtime_checkable
class LmsSyncRequester(Generic[NoticeT_contra], Protocol):
    """Records that the LMS changed; merges notices into one sync."""

    def request(self, notice: NoticeT_contra) -> None:
        """Ask for a sync covering ``notice``; return without doing the sync."""
        ...
