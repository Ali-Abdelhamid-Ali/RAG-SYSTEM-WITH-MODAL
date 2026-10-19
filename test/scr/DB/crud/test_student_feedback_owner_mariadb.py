"""New R2 SELECT-only port, actual owned MariaDB, no SDK/network/model call."""
import pytest
from sqlalchemy.orm import Session
from scr.DB.crud.answer_read_model import AnswerReadModel,DeliveredAnswerNotFound
from scr.DB.models import RagChatJob
from .test_student_feedback_events import seed

@pytest.mark.non_rag_mariadb
def test_actual_mariadb_feedback_owner_port_reads_only_current_delivered_binding(migrated_native_schema):
    job,source=seed(migrated_native_schema)
    with Session(migrated_native_schema)as session:
        assert AnswerReadModel(session).student_feedback_trace_owner(job)==source.owner_user_id
        session.rollback()
    with Session(migrated_native_schema)as session:
        with session.begin():session.get(RagChatJob,job).state='failed'
    with Session(migrated_native_schema)as session:
        with pytest.raises(DeliveredAnswerNotFound):AnswerReadModel(session).student_feedback_trace_owner(job)
