"""Explicit worker process for resumable, fenced retirement cleanup."""
import os
from pathlib import Path
import signal
from threading import Event
from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, MobileImageStoreSettings
from scr.stores.Orchestration.native_checkpoint import NativeMySQLCheckpoints
from scr.stores.access.retirement_dispatch import run_retirement_loop
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.stores.library.hybrid_qdrant import LibraryHybridQdrantStore
from scr.stores.library.qdrant import LibraryQdrantSettings
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.access.retirement_trace_client import create_retirement_trace_client
from scr.stores.access.retirement_tenant import RetirementTenantScope
from scr.integrations.retirement_erasure_composition import create_erasure_ports


def _existing_root(environ, name):
    value=(environ.get(name) or '').strip()
    path=Path(value)
    if not value or not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ValueError(f'{name} must identify an existing absolute directory')
    return str(path)


def run_retirement_process(environ, *, stop_event):
    """Run only when explicitly started with the existing shared storage settings."""
    ports = create_erasure_ports()
    ports.validate_cycle()
    original_root=_existing_root(environ,'RAVEN_LIBRARY_ORIGINAL_ROOT')
    semantic_root=_existing_root(environ,'RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT')
    settings=MobileImageStoreSettings.from_environment(environ)
    if settings.kind != 'file':
        raise ValueError('retirement image cleanup requires the configured file store')
    image_root=_existing_root(environ,'ASSISTANT_MOBILE_IMAGE_DIR')
    image_store=FileMobileImageStore(image_root,min_free_bytes=settings.min_free_bytes,
                                     sweep_seconds=settings.sweep_seconds)
    factory=create_session_factory(DatabaseSettings.from_environment(environ))
    tenant_scope=RetirementTenantScope.from_environment(environ)
    qdrant=None
    trace_client=None
    try:
        trace_service, trace_client = create_retirement_trace_client(environ, ledger_root=original_root)
        checkpoints=NativeMySQLCheckpoints(factory)
        barrier=RetirementWorkerBarrier(original_root,factory)
        qdrant=LibraryHybridQdrantStore(settings=LibraryQdrantSettings.from_environment(environ))
        run_retirement_loop(factory,stop_event=stop_event,worker_arguments=dict(
            original_store=LibraryOriginalStore(Path(original_root)),image_store=image_store,
            image_root=image_root,semantic_root=semantic_root,worker_barrier=barrier,
            hybrid_qdrant=qdrant,checkpoint_store=checkpoints,retry_failed=True,trace_service=trace_service,
            tenant_scope=tenant_scope, ports=ports))
    finally:
        try:
            if trace_client is not None: trace_client.close()
        finally:
            try:
                if qdrant is not None: qdrant.close()
            finally:
                engine=getattr(factory,'kw',{}).get('bind')
                if engine is not None: engine.dispose()


def main():
    stop=Event()
    for kind in (signal.SIGINT,signal.SIGTERM):
        signal.signal(kind,lambda *_: stop.set())
    run_retirement_process(os.environ,stop_event=stop)


if __name__ == '__main__':
    main()
