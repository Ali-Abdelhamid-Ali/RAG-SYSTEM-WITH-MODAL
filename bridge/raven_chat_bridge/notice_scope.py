"""Opt-in metadata invalidation capability, separate from student content access.

The manifest is operator-authored server configuration, not a client claim.
Only hook-created stamps reach the internal queue. Nothing here reads content,
opens a URL, provisions users, grants LMS access, or invokes a chat callback.
"""
import frappe

from . import notice_manifest, pilot_scope

ENABLED = "raven_chat_bridge_pilot_notice_enabled"
MANIFEST = "raven_chat_bridge_pilot_notice_manifest"
_FIELDS = {
    "LMS Course": ["name"],
    "Course Chapter": ["name", "course", "is_scorm_package"],
    "Course Lesson": ["name", "course", "chapter", "is_scorm_package"],
    "File": ["name", "attached_to_doctype", "attached_to_name", "attached_to_field", "file_name", "file_url"],
}


def snapshot():
    if not pilot_scope.enabled():
        return None
    if not pilot_scope.config_bool("raven_chat_bridge_enabled") or frappe.conf.get(ENABLED, False) is not True:
        raise PermissionError("notice_scope_disabled")
    site = frappe.conf.get("raven_chat_bridge_pilot_site")
    course = frappe.conf.get("raven_chat_bridge_pilot_course")
    if (site != getattr(getattr(frappe, "local", None), "site", None)
            or frappe.conf.get("raven_chat_bridge_pilot_phase") != "bound"):
        raise PermissionError("notice_scope_denied")
    return notice_manifest.parse_manifest(frappe.conf.get(MANIFEST), site=site, course=course)


def _field(doc, name):
    return doc.get(name) if isinstance(doc, dict) else getattr(doc, name, None)


def _metadata(kind, name):
    rows = frappe.get_all(kind, filters={"name": name}, fields=_FIELDS[kind], limit=2)
    if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("name") != name:
        raise PermissionError("notice_metadata_denied")
    return rows[0]


def _matches(doc, expected, current):
    """Prove exact native parent chain, ignoring publication/enrollment for hints."""
    kind, name = expected["doctype"], expected["name"]
    if _field(doc, "name") != name:
        raise PermissionError("notice_metadata_denied")
    if kind == "LMS Course":
        if name != current["manifest"]["course"]:
            raise PermissionError("notice_metadata_denied")
    elif kind in {"Course Chapter", "Course Lesson"}:
        if _field(doc, "course") != current["manifest"]["course"] or _field(doc, "is_scorm_package") not in (None, 0, False):
            raise PermissionError("notice_metadata_denied")
        if kind == "Course Lesson":
            refs = frappe.get_all("Lesson Reference", filters={"lesson": name, "parenttype": "Course Chapter", "parentfield": "lessons"}, fields=["parent", "lesson"], limit=2)
            if len(refs) != 1 or refs[0].get("lesson") != name or refs[0].get("parent") != expected["parent"]:
                raise PermissionError("notice_metadata_denied")
        parent = current["targets"][(expected["parent_doctype"], expected["parent"])]
        _matches(_metadata(parent["doctype"], parent["name"]), parent, current)
    else:
        for field, value in {"attached_to_doctype": "Course Lesson", "attached_to_name": expected["parent"], "attached_to_field": expected["field"], "file_name": expected["file_name"], "file_url": expected["file_url"]}.items():
            if _field(doc, field) != value:
                raise PermissionError("notice_student_pdf_denied")
        parent = current["targets"][("Course Lesson", expected["parent"])]
        _matches(_metadata("Course Lesson", expected["parent"]), parent, current)


def capture(doc, notice):
    """Called only by the native hook; no stamp is accepted from document fields."""
    current = snapshot()
    if current is None:
        return None
    expected = notice_manifest.target(current, doctype=notice["doctype"], name=notice["name"], event=notice["event"])
    if _field(doc, "doctype") != notice["doctype"]:
        raise PermissionError("notice_document_kind_denied")
    _matches(doc, expected, current)
    return {"version": 1, "principal": frappe.conf.get("raven_chat_bridge_lms_sync_principal"), "scope_sha256": current["sha256"], "target": dict(expected), "notice_sha256": notice_manifest.digest(notice), "tombstone": notice["event"] == "delete"}


def check(notice, stamp, *, recheck_metadata=False):
    """Revalidate queued capability; delete uses the pre-trash native tombstone."""
    current = snapshot()
    if current is None:
        if stamp is not None:
            raise PermissionError("old_pilot_notice_denied")
        return None
    expected = notice_manifest.target(current, doctype=notice["doctype"], name=notice["name"], event=notice["event"])
    if (not isinstance(stamp, dict) or set(stamp) != {"version", "principal", "scope_sha256", "target", "notice_sha256", "tombstone"}
            or type(stamp["version"]) is not int or stamp["version"] != 1
            or stamp["principal"] != frappe.conf.get("raven_chat_bridge_lms_sync_principal")
            or stamp["scope_sha256"] != current["sha256"] or stamp["target"] != expected
            or stamp["notice_sha256"] != notice_manifest.digest(notice)
            or type(stamp["tombstone"]) is not bool or stamp["tombstone"] != (notice["event"] == "delete")):
        raise PermissionError("notice_stamp_denied")
    if recheck_metadata and not stamp["tombstone"]:
        _matches(_metadata(notice["doctype"], notice["name"]), expected, current)
    return current


def check_receipt(response, notice, current):
    """202 is durable queued acceptance, never completed sync/index evidence."""
    mode = frappe.conf.get("raven_chat_bridge_notice_simulation_enabled", False)
    if type(mode) is not bool:
        raise PermissionError("notice_receipt_mode_denied")
    receipt = response.json()
    if not mode:
        if response.status_code != 202 or type(receipt) is not dict or set(receipt) != {"accepted"} or receipt["accepted"] is not True:
            raise PermissionError("notice_receipt_denied")
        return
    site = getattr(getattr(frappe, "local", None), "site", "")
    if (not pilot_scope.enabled() or current is None or not isinstance(site, str)
            or not (site == "localhost" or site.endswith((".localhost", ".test", ".invalid")))):
        raise PermissionError("notice_simulation_scope_denied")
    expected_id = notice_manifest.digest({"scope_sha256": current["sha256"], "notice": notice})
    if (response.status_code != 202 or not isinstance(receipt, dict)
            or set(receipt) != {"accepted", "test_only", "notice_id", "scope_sha256", "status", "duplicate"}
            or receipt["accepted"] is not True or receipt["test_only"] is not True
            or receipt["notice_id"] != expected_id or receipt["scope_sha256"] != current["sha256"]
            or receipt["status"] != "accepted" or type(receipt["duplicate"]) is not bool):
        raise PermissionError("notice_receipt_denied")
