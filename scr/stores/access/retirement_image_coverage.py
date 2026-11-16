"""Validate bounded image coverage before consuming a retirement SQL receipt.

This proves only candidate-key absence in the configured current file store.
It neither establishes ownership nor covers unknown historical storage roots.
"""
import json
import re
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.shared.retirement_contract import RetirementOperationConflict


def require_job_image_coverage(counts):
    if not isinstance(counts, dict):
        raise RetirementOperationConflict('retirement image coverage unavailable')
    count = counts.get('unclassified_job_origin_count')
    if type(count) is not int or count < 0:
        raise RetirementOperationConflict('retirement image coverage unavailable')
    if count == 0:
        return
    checked = counts.get('unclassified_image_keys_checked')
    root = counts.get('unclassified_image_root_fingerprint')
    if (type(checked) is not int or checked != count * MAX_QUESTION_IMAGES
            or not isinstance(root, str) or re.fullmatch(r'[0-9a-f]{64}', root) is None):
        raise RetirementOperationConflict('unclassified job image coverage unresolved')


def checked_image_counts(receipt):
    try:
        counts = json.loads(receipt.counts_json)
    except (TypeError, ValueError):
        raise RetirementOperationConflict('retirement image coverage unavailable') from None
    require_job_image_coverage(counts)
    return counts
