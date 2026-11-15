"""Erase image keys derived only from verified current mobile jobs."""
from hashlib import sha256
import os
from sqlalchemy import select
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence, erase_and_verify_file_images
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_raven_origin import classify_job_origin


def erase_current_job_images(session, operation, *, store=None, root=None, preflight=False):
    """Check all shared bindings before any unlink; caller owns transaction and barrier."""
    jobs = list(session.scalars(select(RagChatJob).where(
        RagChatJob.site == operation.site, RagChatJob.owner_user_id == operation.owner_user_id,
        RagChatJob.owner_identity_epoch == operation.identity_epoch).with_for_update()))
    verified = []
    for job in jobs:
        origin = classify_job_origin(session, job)
        manifest = None if preflight else session.get(RetirementRavenManifest, (operation.reference, str(job.id)), with_for_update=True)
        if not preflight and (manifest is None or manifest.source_kind != origin):
            raise RetirementOperationConflict('mobile image manifest binding unavailable')
        if origin == 'mobile_verified':
            if not preflight and (manifest.channel_id, manifest.question_message_id) != (job.channel_id, job.question_message_id):
                raise RetirementOperationConflict('mobile image manifest binding changed')
            verified.append(job)
    ids = {job.id for job in verified}
    owned_reservations = list(session.scalars(select(QuestionImageReservation).where(
        QuestionImageReservation.site == operation.site,
        QuestionImageReservation.owner_user_id == operation.owner_user_id,
        QuestionImageReservation.identity_epoch == operation.identity_epoch).with_for_update()))
    for row in owned_reservations:
        matches = session.scalars(select(QuestionImageReservation).where(
            QuestionImageReservation.channel_id == row.channel_id,
            QuestionImageReservation.message_id == row.message_id,
            QuestionImageReservation.image_index == row.image_index).with_for_update())
        if any((other.site, other.owner_user_id, other.identity_epoch) !=
               (operation.site, operation.owner_user_id, operation.identity_epoch) for other in matches):
            raise RetirementOperationConflict('mobile image reservation binding is shared')
        jobs_for_key = session.scalars(select(RagChatJob).where(
            RagChatJob.channel_id == row.channel_id,
            RagChatJob.question_message_id == row.message_id).with_for_update())
        if any((other.site, other.owner_user_id, other.owner_identity_epoch) !=
               (operation.site, operation.owner_user_id, operation.identity_epoch) for other in jobs_for_key):
            raise RetirementOperationConflict('mobile image job binding is shared')
    if not verified:
        return {} if preflight else {'unclassified_job_origin_count': len(jobs), 'image_proof_scope': 'known_current_jobs_only',
                                    'known_mobile_image_jobs': 0, 'known_mobile_image_keys': 0}
    evidence = []
    for job in verified:
        others = session.scalars(select(RagChatJob).where(
            RagChatJob.channel_id == job.channel_id,
            RagChatJob.question_message_id == job.question_message_id).with_for_update())
        if any(other.id not in ids for other in others):
            raise RetirementOperationConflict('mobile image job binding is shared')
        reservations = session.scalars(select(QuestionImageReservation).where(
            QuestionImageReservation.channel_id == job.channel_id,
            QuestionImageReservation.message_id == job.question_message_id).with_for_update())
        if any((row.site, row.owner_user_id, row.identity_epoch) !=
               (operation.site, operation.owner_user_id, operation.identity_epoch) for row in reservations):
            raise RetirementOperationConflict('mobile image reservation binding is shared')
        evidence.extend(QuestionImageEvidence(job.channel_id, job.question_message_id, index)
                        for index in range(MAX_QUESTION_IMAGES))
    if preflight:
        return {}
    try:
        erase_and_verify_file_images(store, root, tuple(evidence))
    except (ValueError, OSError) as error:
        raise RetirementOperationConflict('mobile image verification failed') from error
    return {'unclassified_job_origin_count': len(jobs) - len(verified), 'image_proof_scope': 'known_current_jobs_only',
            'known_mobile_image_jobs': len(verified), 'known_mobile_image_keys': len(evidence),
            'known_mobile_image_root_fingerprint': sha256(os.path.realpath(root).encode()).hexdigest()}
