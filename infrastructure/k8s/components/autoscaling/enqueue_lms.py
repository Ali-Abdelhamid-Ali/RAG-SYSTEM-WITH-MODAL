"""Queue the existing daily reconciliation even while every worker is at zero.

Only the project's interval/busy guards decide whether work is due. This entry
point never reads Frappe, stages content, embeds, or prints database details.
"""
from __future__ import annotations

def enqueue_if_due(factory, settings, repository=None):
    if not settings.enabled:
        return False
    if repository is None:
        from scr.stores.library.core import LibraryRepository
        repository = LibraryRepository
    with factory.begin() as session:
        return repository(session).ensure_periodic_lms_sync(interval_seconds=settings.interval_seconds)


def runtime_configuration():
    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.stores.library.lms_sync import LmsSyncSettings

    return LmsSyncSettings.from_environment(), create_session_factory(DatabaseSettings.from_environment())


def main():
    try:
        settings, factory = runtime_configuration()
        enqueue_if_due(factory, settings)
    except Exception:
        print("lms_enqueue_failed", flush=True)
        return 1
    print("lms_interval_checked", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
