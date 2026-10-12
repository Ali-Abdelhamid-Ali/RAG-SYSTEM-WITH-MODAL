"""Small LMS-only entry point that opens the student's native Raven DM.

M13 T16: opened from an LMS course page, the DM opens with that course
chosen.  The button posts the course name to :func:`open_assistant`, which
opens the DM exactly as ``provisioning.ensure_assistant`` always has and then,
for a course the session's student is enrolled in, asks the API to make it the
DM's chosen course (``PUT /v1/chats/{chat}/library-selection``).  The choice
is best-effort: whatever happens to it, the DM opens.

The course step lives here rather than inside ``ensure_assistant`` because it
needs ``events`` (the signed chat client) and ``lms_read`` (enrolments), and
both import ``provisioning``: called from there they would be function-body
imports around a cycle.  Nothing imports this module, so it imports them at
the top.
"""

from __future__ import annotations

import json

import frappe

from .events import _canonical_chat_json
from .lms_read import enrolled_live_lms_courses
from .provisioning import ensure_assistant, has_configured_student_role

#: ``LmsName`` (``scr/integrations/lms_contract.py``): an LMS Course name is at
#: most 140 characters.  Anything longer is refused before any lookup.
MAX_LMS_COURSE_NAME_LENGTH = 140
#: The identity bound ``native_reader.library_identity`` reads enrolments with.
_MAX_ENROLMENTS = 512


@frappe.whitelist(methods=["POST"])
def open_assistant(course: str | None = None) -> dict[str, str]:
    """Open the student's assistant DM; from a course page, with that course chosen.

    Returns ``ensure_assistant``'s result.  With a ``course``, it also carries
    ``library_selection``: ``selected``, ``not_enrolled`` (the student holds no
    live ``LMS Enrollment`` in it, so nothing is sent), or ``unavailable`` (the
    LMS could not be read or the API refused or failed; logged, the DM still
    opens with no course chosen).
    """

    lms_course = _requested_lms_course(course)
    result = ensure_assistant()
    if lms_course is not None:
        result["library_selection"] = _preselect_lms_course(
            frappe.session.user, result["parent_channel_id"], lms_course
        )
    return result


def _requested_lms_course(course: object) -> str | None:
    """The course name the button sent, bounded; refused before the DM is touched."""

    if course is None or course == "":
        return None
    if (
        not isinstance(course, str)
        or len(course) > MAX_LMS_COURSE_NAME_LENGTH
        or course != course.strip()
        or any(ord(character) < 32 or 127 <= ord(character) < 160 for character in course)
    ):
        raise frappe.ValidationError("The LMS course is invalid")
    return course


def _preselect_lms_course(user: str, parent_channel_id: str, lms_course: str) -> str:
    """Ask the API to choose ``lms_course`` for the DM; never fail the DM.

    Enrolment is checked from the session student's own ``LMS Enrollment``
    rows (live courses only -- the list the library identity reports), so a
    course from a page the student is not enrolled in is never sent.  The API
    checks it again against the student's fresh grants and indexed content.
    The request is signed for the session's student and the DM ``ensure_assistant``
    just returned: no owner or channel comes from the browser.
    """

    try:
        if lms_course not in enrolled_live_lms_courses(user, limit=_MAX_ENROLMENTS):
            return "not_enrolled"
    except Exception:  # noqa: BLE001 - an unreadable LMS chooses nothing; the DM still opens
        _log_error("Raven assistant LMS course check failed")
        return "unavailable"
    try:
        _canonical_chat_json(
            "put",
            user=user,
            channel_id=parent_channel_id,
            suffix="/library-selection",
            payload={"lms_course": lms_course},
        )
    except Exception:  # noqa: BLE001 - the DM opens with no course chosen
        _log_error("Raven assistant course preselection failed")
        return "unavailable"
    return "selected"


def _log_error(title: str) -> None:
    # The title names no course and no student.
    try:
        frappe.log_error(title=title)
    except Exception:  # noqa: BLE001 - logging must never be the failure
        pass


# On a course page (``<lms>/courses/<course>[/...]``) the click also sends that
# course's name, read from the address the student is on *when they click*
# (the LMS is a single-page app, so the served path can be an earlier page).
_BUTTON = """<button id="raven-student-assistant" type="button" aria-label="Open my study assistant">My study assistant</button>
<span id="raven-student-assistant-status" role="status" aria-live="polite"></span>
<script>
(() => {
  const button = document.getElementById("raven-student-assistant");
  const status = document.getElementById("raven-student-assistant-status");
  if (!button) return;
  const coursesPrefix = __LMS_PATH__ + "/courses/";
  const currentCourse = () => {
    const path = window.location.pathname;
    if (!path.startsWith(coursesPrefix)) return "";
    const segment = path.slice(coursesPrefix.length).split("/")[0];
    try {
      const name = decodeURIComponent(segment);
      return name.length > 0 && name.length <= 140 && name === name.trim() ? name : "";
    } catch (_) {
      return "";
    }
  };
  button.style.cssText = "position:fixed;z-index:1000;bottom:1rem;left:1rem;padding:.7rem 1rem;border:0;border-radius:.5rem;background:#1f6feb;color:#fff;cursor:pointer";
  status.style.cssText = "position:fixed;z-index:1000;bottom:4.25rem;left:1rem;color:#b42318";
  button.addEventListener("click", async () => {
    if (button.dataset.busy) return;
    button.dataset.busy = "1";
    button.disabled = true;
    try {
      const form = new URLSearchParams();
      const course = currentCourse();
      if (course) form.set("course", course);
      const response = await fetch("/api/method/raven_chat_bridge.lms_entry.open_assistant", {
        method: "POST", credentials: "same-origin",
        headers: {
          "X-Frappe-CSRF-Token": window.csrf_token || (window.frappe && window.frappe.boot && window.frappe.boot.csrf_token) || "",
          "Content-Type": "application/x-www-form-urlencoded",
        },
        body: form,
      });
      const payload = await response.json();
      const path = payload && payload.message && payload.message.raven_path;
      if (!response.ok || typeof path !== "string" || !path.startsWith("/raven/dm-channel/")) throw new Error("assistant unavailable");
      window.location.assign(path);
    } catch (_) {
      button.disabled = false;
      button.dataset.busy = "";
      status.textContent = "The study assistant is unavailable. Please try again.";
    }
  });
})();
</script>"""


def inject_lms_assistant_button(response, request) -> None:
    """Inject one session-only button into LMS HTML, never other website routes."""

    if not _eligible_lms_request(request, response):
        return
    body = response.get_data(as_text=True)
    if "raven-student-assistant" in body or "</body>" not in body:
        return
    response.set_data(body.replace("</body>", f"{_button_html(_lms_path())}</body>", 1))


def _button_html(lms_path: str) -> str:
    """The button, with the configured LMS prefix as a script-safe JSON literal.

    ``<``, ``>`` and ``&`` are escaped so a configured path can never close the
    script element or start markup.
    """

    literal = json.dumps(lms_path).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return _BUTTON.replace("__LMS_PATH__", literal, 1)


def _eligible_lms_request(request, response) -> bool:
    path = getattr(request, "path", "")
    lms_path = _lms_path()
    user = getattr(getattr(frappe, "session", None), "user", None)
    return bool(
        isinstance(path, str)
        and (path == lms_path or path.startswith(f"{lms_path}/"))
        and getattr(response, "mimetype", "") == "text/html"
        and isinstance(user, str)
        and user not in {"", "Guest", "Administrator"}
        and has_configured_student_role(user)
        and frappe.conf.get("raven_chat_bridge_enabled")
    )


def _lms_path() -> str:
    value = frappe.conf.get("lms_path", "lms")
    return f"/{value.strip('/')}" if isinstance(value, str) and value.strip("/") else "/lms"
