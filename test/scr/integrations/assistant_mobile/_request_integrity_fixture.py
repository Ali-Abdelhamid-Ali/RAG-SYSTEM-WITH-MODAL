"""Real SQLite turn/reservation store and guarded temporary image writer."""
from io import BytesIO
from uuid import uuid4

from PIL import Image
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.integrations.assistant_mobile.question_image_reservation import GuardedQuestionImageStager
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, MobileImageStager
from scr.integrations.assistant_mobile.store import MobileTurnStore
from scr.shared.mobile_channel import mobile_message_id
from test.scr.integrations.assistant_mobile.test_service import SITE, _service

EPOCH = 'a' * 64


def png(color):
    result = BytesIO()
    Image.new('RGB', (3, 3), color).save(result, format='PNG')
    return result.getvalue()


def build(tmp_path):
    engine = create_engine('sqlite:///' + str(tmp_path / 'test.sqlite'))

    @event.listens_for(engine, 'connect')
    def collation(connection, _):
        connection.create_collation('utf8mb4_unicode_ci', lambda a, b: (a > b) - (a < b))

    for model in (MobileAssistantTurn, RagChatJob, IdentityRetirementSubject, IdentityRetirementOperation,
                  RetirementCompletion, QuestionImageReservation):
        model.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    store = MobileTurnStore(factory)
    service, _, _ = _service(store=store)
    file_store = FileMobileImageStore(tmp_path, min_free_bytes=0, sweep_seconds=60)
    service.image_stager = GuardedQuestionImageStager(
        stager=MobileImageStager(file_store, ttl_seconds=3600), session_factory=factory,
        site=SITE, identity_epoch_resolver=lambda _: EPOCH)
    service.request_scope_factory = service.image_stager.request_scope
    return service, store, factory, engine


def insert_job(factory, record):
    with factory.begin() as session:
        session.add(RagChatJob(id=record.job_id, job_key=uuid4().hex, kind='answer',
            owner_user_id=record.owner_user_id, site=record.site, channel_id=record.channel_id,
            question_message_id=mobile_message_id(record.request_id), source_revision=0,
            question='synthetic', question_digest='a' * 64, state='pending', accepted_at=record.created_at))


def image_paths(root):
    return sorted(path for path in root.iterdir() if path.is_file() and len(path.name) == 64)
