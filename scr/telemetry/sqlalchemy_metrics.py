"""Commit-aware job transition observer; no queries or business imports."""
from __future__ import annotations

from typing import Callable, Mapping

from sqlalchemy import event, inspect

__all__ = ["install_job_metrics"]
_KEY = "rag_committed_job_metrics"


def install_job_metrics(session_factory, correlation: Callable[[], Mapping], *, enabled: Callable[[], bool], observe: Callable[..., None]) -> None:
    """Track ORM state histories, emit only once the owning commit succeeds."""
    target = session_factory.class_
    if target.__dict__.get("_rag_job_metrics_installed", False):
        return
    target._rag_job_metrics_installed = True

    @event.listens_for(target, "before_flush")
    def before_flush(session, _context, _instances):
        if not enabled():
            return
        try:
            pending = session.info.setdefault(_KEY, [])
            for obj in session.new.union(session.dirty):
                state = inspect(obj)
                if state.mapper.local_table.name not in {"rag_chat_jobs", "rag_library_jobs"}:
                    continue
                history = state.attrs.state.history
                is_new = obj in session.new
                if not history.added and not is_new:
                    continue
                # SQLAlchemy applies scalar column defaults during INSERT,
                # after before_flush. Reading the declared default avoids
                # changing the ORM object just to measure its initial state.
                default = state.mapper.columns.state.default
                initial = default.arg if default is not None and default.is_scalar else "unknown"
                current = history.added[0] if history.added else initial
                previous = history.deleted[0] if history.deleted else "none" if is_new else "unknown"
                pending.append(dict(
                    kind=state.dict.get("kind", "unknown"), previous=previous,
                    current=current, failure_kind=state.dict.get("failure_kind") or state.dict.get("failure_code") or "none",
                    trace_id=correlation().get("trace_id"),
                ))
        except Exception:
            pass

    @event.listens_for(target, "after_transaction_create")
    def after_transaction_create(session, transaction):
        if transaction.nested:
            transaction._rag_metric_mark = len(session.info.get(_KEY, []))

    @event.listens_for(target, "after_commit")
    def after_commit(session):
        if session.in_nested_transaction():
            return
        for item in session.info.pop(_KEY, []):
            observe(**item)

    @event.listens_for(target, "after_soft_rollback")
    def after_soft_rollback(session, transaction):
        if transaction.nested:
            pending = session.info.get(_KEY, [])
            del pending[getattr(transaction, "_rag_metric_mark", 0):]
        elif transaction.parent is None:
            session.info.pop(_KEY, None)
