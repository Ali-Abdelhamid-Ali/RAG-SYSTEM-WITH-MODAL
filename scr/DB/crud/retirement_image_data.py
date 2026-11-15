"""Answering-owned image reservation reads and storage primitives."""
from sqlalchemy import select
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence, erase_and_verify_file_images


def reservation_states(session, binding):
    return tuple(session.execute(select(QuestionImageReservation.id, QuestionImageReservation.state).where(
        QuestionImageReservation.site == binding.site, QuestionImageReservation.owner_user_id == binding.owner_user_id,
        QuestionImageReservation.identity_epoch == binding.identity_epoch).order_by(QuestionImageReservation.id)))


def owned_reservations(session, binding):
    rows = session.scalars(select(QuestionImageReservation).where(
        QuestionImageReservation.site == binding.site, QuestionImageReservation.owner_user_id == binding.owner_user_id,
        QuestionImageReservation.identity_epoch == binding.identity_epoch).with_for_update())
    return tuple((r.channel_id, r.message_id, r.image_index) for r in rows)


def reservations_for_key(session, channel, message, index=None):
    query = select(QuestionImageReservation).where(QuestionImageReservation.channel_id == channel,
        QuestionImageReservation.message_id == message)
    if index is not None:
        query = query.where(QuestionImageReservation.image_index == index)
    return tuple((r.site, r.owner_user_id, r.identity_epoch) for r in session.scalars(query.with_for_update()))


def jobs_for_key(session, channel, message):
    rows = session.scalars(select(RagChatJob).where(RagChatJob.channel_id == channel,
        RagChatJob.question_message_id == message).with_for_update())
    return tuple((r.id, r.site, r.owner_user_id, r.owner_identity_epoch) for r in rows)


def erase_reserved(factory, *, root, store, reservation_id, reference):
    from scr.integrations.assistant_mobile.question_image_reservation import erase_reserved_image
    return erase_reserved_image(factory, root=root, store=store, reservation_id=reservation_id, reference=reference)


def erase_verified(store, root, evidence):
    return erase_and_verify_file_images(store, root, tuple(QuestionImageEvidence(*item) for item in evidence))
