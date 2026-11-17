"""Erase image keys derived only from verified current mobile jobs."""
from hashlib import sha256
import os
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import RetirementBinding, require_job_data, require_image_data


def erase_current_job_images(session, operation, *, image_data, job_data, store=None, root=None, preflight=False):
    """Check all shared bindings before any unlink; caller owns transaction and barrier."""
    require_image_data(image_data)
    require_job_data(job_data)
    binding = RetirementBinding(operation.reference, operation.site, operation.owner_user_id, operation.identity_epoch)
    jobs = job_data.current_jobs(session, binding)
    verified, candidates = [], []
    for job in jobs:
        origin = job_data.origin(session, job)
        manifest = None if preflight else session.get(RetirementRavenManifest, (operation.reference, str(job.id)), with_for_update=True)
        if not preflight and (manifest is None or manifest.source_kind != origin):
            raise RetirementOperationConflict('mobile image manifest binding unavailable')
        if origin == 'mobile_verified':
            if not preflight and (manifest.channel_id, manifest.question_message_id) != (job.channel_id, job.question_message_id):
                raise RetirementOperationConflict('mobile image manifest binding changed')
            verified.append(job)
        else:
            candidates.extend((job.channel_id, job.question_message_id, index)
                              for index in range(MAX_QUESTION_IMAGES))
    if candidates:
        try:
            image_data.check_candidates_absent(store, root, tuple(candidates))
        except (ValueError, OSError) as error:
            raise RetirementOperationConflict('unclassified job image coverage unresolved') from error
    coverage = {} if not candidates else {
        'unclassified_image_keys_checked': len(candidates),
        'unclassified_image_root_fingerprint': sha256(os.path.realpath(root).encode()).hexdigest()}
    ids = {job.id for job in verified}
    owned_reservations = image_data.owned_reservations(session, binding)
    expected = (operation.site, operation.owner_user_id, operation.identity_epoch)
    for channel, message, index in owned_reservations:
        matches = image_data.reservations_for_key(session, channel, message, index)
        if any(other != expected for other in matches):
            raise RetirementOperationConflict('mobile image reservation binding is shared')
        jobs_for_key = image_data.jobs_for_key(session, channel, message)
        if any(other[1:] != expected for other in jobs_for_key):
            raise RetirementOperationConflict('mobile image job binding is shared')
    if not verified:
        return {} if preflight else {'unclassified_job_origin_count': len(jobs), 'image_proof_scope': 'known_current_jobs_only',
                                    'known_mobile_image_jobs': 0, 'known_mobile_image_keys': 0, **coverage}
    evidence = []
    for job in verified:
        others = image_data.jobs_for_key(session, job.channel_id, job.question_message_id)
        if any(other[0] not in ids for other in others):
            raise RetirementOperationConflict('mobile image job binding is shared')
        reservations = image_data.reservations_for_key(session, job.channel_id, job.question_message_id)
        if any(row != expected for row in reservations):
            raise RetirementOperationConflict('mobile image reservation binding is shared')
        evidence.extend((job.channel_id, job.question_message_id, index)
                        for index in range(MAX_QUESTION_IMAGES))
    if preflight:
        return {}
    try:
        image_data.erase_verified(store, root, tuple(evidence))
    except (ValueError, OSError) as error:
        raise RetirementOperationConflict('mobile image verification failed') from error
    return {'unclassified_job_origin_count': len(jobs) - len(verified), 'image_proof_scope': 'known_current_jobs_only',
            **coverage,
            'known_mobile_image_jobs': len(verified), 'known_mobile_image_keys': len(evidence),
            'known_mobile_image_root_fingerprint': sha256(os.path.realpath(root).encode()).hexdigest()}
