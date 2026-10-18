"""Stable signed service facade. No browser Bearer or provisioning authority."""
import frappe
from .browser_auth import _native_browser_context
from . import browser_submit, browser_library

@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_context(*, owner_user_id: str) -> dict:
    return _native_browser_context(owner_user_id)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_submit_envelope(*, owner_user_id, channel_id, question_message_id, source_revision):
    return browser_submit.submit_envelope(owner_user_id=owner_user_id, channel_id=channel_id,
        question_message_id=question_message_id, source_revision=source_revision)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_pending_handoffs(*, owner_user_id, channel_id, cursor=None):
    return browser_submit.pending_handoffs(owner_user_id=owner_user_id, channel_id=channel_id, cursor=cursor)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def acknowledge_browser_acceptance(*, owner_user_id, channel_id, question_message_id, source_revision, job_id):
    return browser_submit.acknowledge_acceptance(owner_user_id=owner_user_id, channel_id=channel_id,
        question_message_id=question_message_id, source_revision=source_revision, job_id=job_id)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def save_browser_library_selection(*, owner_user_id, channel_id, courses):
    return browser_library.save_selection(owner_user_id=owner_user_id, channel_id=channel_id, courses=courses)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_pdf_attachments(*, owner_user_id, channel_id, cursor=None):
    return browser_library.attachments(owner_user_id=owner_user_id, channel_id=channel_id, cursor=cursor)

@frappe.whitelist(allow_guest=True, methods=["POST"])
def read_browser_private_pdf(*, owner_user_id, channel_id, source_message_id):
    return browser_library.read_pdf(owner_user_id=owner_user_id, channel_id=channel_id, source_message_id=source_message_id)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_browser_library_preference(*, owner_user_id, channel_id):
    return browser_library.preference(owner_user_id=owner_user_id, channel_id=channel_id)
