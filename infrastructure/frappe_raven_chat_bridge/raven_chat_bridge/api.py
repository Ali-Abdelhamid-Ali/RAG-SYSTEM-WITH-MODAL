"""Stable signed service facade. No browser Bearer or provisioning authority."""
import frappe
from .browser_auth import _native_browser_context

@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_context(*, owner_user_id: str) -> dict:
    return _native_browser_context(owner_user_id)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_submit_envelope(*, owner_user_id, channel_id, question_message_id, source_revision):
    from .browser_submit import submit_envelope
    return submit_envelope(owner_user_id=owner_user_id, channel_id=channel_id,
        question_message_id=question_message_id, source_revision=source_revision)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_pending_handoffs(*, owner_user_id, channel_id, cursor=None):
    from .browser_submit import pending_handoffs
    return pending_handoffs(owner_user_id=owner_user_id, channel_id=channel_id, cursor=cursor)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def acknowledge_browser_acceptance(*, owner_user_id, channel_id, question_message_id, source_revision, job_id):
    from .browser_submit import acknowledge_acceptance
    return acknowledge_acceptance(owner_user_id=owner_user_id, channel_id=channel_id,
        question_message_id=question_message_id, source_revision=source_revision, job_id=job_id)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def save_browser_library_selection(*, owner_user_id, channel_id, courses):
    from .browser_library import save_selection
    return save_selection(owner_user_id=owner_user_id, channel_id=channel_id, courses=courses)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_pdf_attachments(*, owner_user_id, channel_id, cursor=None):
    from .browser_library import attachments
    return attachments(owner_user_id=owner_user_id, channel_id=channel_id, cursor=cursor)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def read_browser_private_pdf(*, owner_user_id, channel_id, source_message_id):
    from .browser_library import read_pdf
    return read_pdf(owner_user_id=owner_user_id, channel_id=channel_id, source_message_id=source_message_id)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_library_preference(*, owner_user_id, channel_id):
    from .browser_library import preference
    return preference(owner_user_id=owner_user_id, channel_id=channel_id)
