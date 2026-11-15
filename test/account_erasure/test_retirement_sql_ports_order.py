"""SQL port composition preserves preflight, unlink and deletion ordering."""
from contextlib import ExitStack
from scr.stores.access import retirement_sql_finalizer as finalizer
from unittest.mock import patch
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture
from scr.DB.crud.retirement_absence_conversation import ConversationAbsence
from scr.DB.crud.retirement_absence_retrieval import RetrievalAbsence
from scr.DB.crud.retirement_sql_answering import AnsweringSQL
from scr.DB.crud.retirement_sql_browser import BrowserSQL
from scr.DB.crud.retirement_sql_conversation import ConversationSQL
from scr.DB.crud.retirement_sql_library import LibrarySQL


class SQLPortsOrderTest(SyntheticSQLFinalizerFixture):
    def test_adapters_share_transaction_and_preserve_original_effect_order(self):
        methods = [(AnsweringSQL, 'lock_images'), (LibrarySQL, 'lock_uploads'),
            (ConversationSQL, 'lock_checkpoints'), (AnsweringSQL, 'verify_images'),
            (LibrarySQL, 'preflight_resources'), (None, 'verify_checkpoint_receipts'),
            (BrowserSQL, 'remove'), (ConversationSQL, 'remove_approved_facts'),
            (None, 'erase_current_job_images'), (None, 'remove_attributed_memory_state'),
            (RetrievalAbsence, 'remove_evidence'), (ConversationAbsence, 'remove_evidence'),
            (AnsweringSQL, 'remove_turns'), (AnsweringSQL, 'remove_jobs'),
            (LibrarySQL, 'remove_resources'), (ConversationSQL, 'remove_checkpoints'),
            (LibrarySQL, 'remove_uploads'), (AnsweringSQL, 'remove_image_reservations')]
        calls = []
        with ExitStack() as stack:
            for cls, name in methods:
                target = finalizer if cls is None else cls
                original = getattr(target, name)
                label = (cls.__name__ if cls else 'access', name)
                if cls is None:
                    def wrapped(session, *args, _name=label, _original=original, **kwargs):
                        calls.append((_name, session))
                        return _original(session, *args, **kwargs)
                else:
                    def wrapped(instance, *args, _name=label, _original=original, **kwargs):
                        calls.append((_name, None if _name[1] == 'verify_images' else args[0]))
                        return _original(instance, *args, **kwargs)
                stack.enter_context(patch.object(target, name, wrapped))
            self.run_final()
        assert [entry[0] for entry in calls] == [(cls.__name__ if cls else 'access', name) for cls, name in methods]
        sessions = [entry[1] for entry in calls if entry[1] is not None]
        assert sessions and all(session is sessions[0] for session in sessions)
