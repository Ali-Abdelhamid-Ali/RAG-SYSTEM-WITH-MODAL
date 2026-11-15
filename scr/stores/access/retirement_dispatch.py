"""Page through active retirements and invoke the existing scoped cleanup worker."""
from dataclasses import dataclass
import logging
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.stores.access.retirement_library_worker import run_retirement_cleanup_batch


logger = logging.getLogger("rag.identity.retirement")


@dataclass(frozen=True, slots=True)
class RetirementDispatchPage:
    next_after: str
    processed: int
    pending: int
    failed: int


def run_retirement_page(session_factory, *, worker_arguments, after='', page_size=50):
    """Run one bounded page; the cursor wraps after the last page for retries."""
    if not isinstance(after, str) or type(page_size) is not int or not 1 <= page_size <= 200:
        raise ValueError('retirement dispatch bounds invalid')
    with session_factory() as session:
        references = tuple(session.scalars(select(IdentityRetirementOperation.reference).join(
            IdentityRetirementSubject,
            (IdentityRetirementSubject.site == IdentityRetirementOperation.site)
            & (IdentityRetirementSubject.owner_user_id == IdentityRetirementOperation.owner_user_id)
            & (IdentityRetirementSubject.active_reference == IdentityRetirementOperation.reference),
        ).where(IdentityRetirementOperation.reference > after,
                IdentityRetirementOperation.state.not_in(('complete', 'sql_pass_completed')))
          .order_by(IdentityRetirementOperation.reference).limit(page_size)))
    pending = failed = 0
    for reference in references:
        try:
            result = run_retirement_cleanup_batch(session_factory, reference=reference, **worker_arguments)
            if result.state != 'complete': pending += 1
        except Exception:  # One failed operation must not starve later subjects.
            logger.warning("retirement_dispatch_operation_unavailable")
            failed += 1
    return RetirementDispatchPage(references[-1] if len(references) == page_size else '',
                                  len(references), pending, failed)


def run_retirement_loop(session_factory, *, worker_arguments, stop_event, poll_seconds=30, page_size=50):
    """Retry active pages until stopped; external process setup owns dependencies."""
    if isinstance(poll_seconds, bool) or not isinstance(poll_seconds, (int, float)) or not 1 <= poll_seconds <= 3600:
        raise ValueError('retirement poll interval invalid')
    cursor = ''
    while not stop_event.is_set():
        try:
            page = run_retirement_page(session_factory, worker_arguments=worker_arguments, after=cursor, page_size=page_size)
        except Exception:  # Retry infrastructure outages without echoing data.
            logger.warning("retirement_dispatch_page_unavailable")
            stop_event.wait(poll_seconds)
            continue
        cursor = page.next_after
        if not cursor:
            stop_event.wait(poll_seconds)
