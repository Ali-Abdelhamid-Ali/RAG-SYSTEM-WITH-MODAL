"""Small LMS-only entry point that opens the student's native Raven DM.

M13 T16: opened from an LMS course page, the DM opens with that course
chosen.  The button posts the course name to :func:`open_assistant`, which
opens the DM exactly as ``provisioning.ensure_assistant`` always has and then,
for a course the session's student is enrolled in, asks the API to make it the
DM's chosen course (``PUT /v1/chats/{chat}/library-selection``).  From any
other page -- no course, a malformed name, a course the student is not
enrolled in or the API will not offer -- it asks the API to forget the DM's
earlier choice (``DELETE`` on the same path), so new AI threads stop
inheriting a course the student has left.  Both are best-effort and bounded
by a short timeout: whatever happens to them, the DM opens.

The course step lives here rather than inside ``ensure_assistant`` because it
needs ``events`` (the signed chat client) and ``lms_read`` (enrolments), and
both import ``provisioning``: called from there they would be function-body
imports around a cycle.  Nothing imports this module, so it imports them at
the top.
"""

from __future__ import annotations

import json

import frappe

from . import pilot_scope
from .browser_auth import assistant_auth_path

from .events import RavenChatServiceRejected, _canonical_chat_json
from .lms_read import _is_name as _is_lms_name
from .lms_read import enrolled_live_lms_courses
from .provisioning import ensure_assistant, has_configured_student_role

#: ``LmsName`` (``scr/integrations/lms_contract.py``): an LMS Course name is at
#: most 140 characters, with no surrounding whitespace and no control or
#: invisible format character (``lms_read._is_name``, the same rule).
MAX_LMS_COURSE_NAME_LENGTH = 140
#: The identity bound ``native_reader.library_identity`` reads enrolments with.
_MAX_ENROLMENTS = 512
#: (connect, read) seconds for the course calls.  They run inside the
#: student's click, on a Frappe web worker: never the 20-60 s acceptance
#: budget of ``events._acceptance_timeout``.
PRESELECTION_TIMEOUT = (2, 3)
#: The API's expected refusals of a course the student cannot pick yet (no
#: grant for it in the library, or nothing indexed): a normal outcome, not an
#: error to log.
_NOT_SELECTABLE_STATUSES = frozenset({403, 409})


@frappe.whitelist(methods=["POST"])
def open_assistant(course: str | None = None) -> dict[str, str]:
    """Open the student's assistant DM; from a course page, with that course chosen.

    Returns ``ensure_assistant``'s result plus ``library_selection``:
    ``selected``; ``cleared`` (no course was sent, so the DM's earlier
    choice is forgotten); ``invalid`` (the name is no LMS Course name);
    ``not_enrolled`` (the student holds no live ``LMS Enrollment`` in it, so
    it is never sent); ``not_selectable`` (the API refused it as not offered
    yet); or ``unavailable`` (the LMS or the API could not be read; logged).
    In every case but ``selected`` the DM's earlier choice is cleared when
    the API is reachable.  The DM opens whatever the outcome.
    """

    if pilot_scope.enabled():
        pilot_scope.require_identity(frappe.session.user, bootstrap=True)
        if course != pilot_scope.scope()["course"]:
            raise frappe.PermissionError("Raven pilot scope is not authorized")
    auth_path = assistant_auth_path()
    lms_course = _requested_lms_course(course)
    result = ensure_assistant()
    if pilot_scope.enabled() and pilot_scope.scope()["phase"] == "bootstrap":
        result["library_selection"] = "pilot_bootstrap"
        return result
    user, channel = frappe.session.user, result["parent_channel_id"]
    if lms_course is None:
        outcome = "cleared" if course is None or course == "" else "invalid"
    else:
        outcome = _preselect_lms_course(user, channel, lms_course)
    if outcome != "selected" and outcome != "unreachable":
        _clear_lms_course(user, channel)
    result["library_selection"] = "unavailable" if outcome == "unreachable" else outcome
    if auth_path is not None:
        result["assistant_auth_path"] = auth_path
    return result


def _requested_lms_course(course: object) -> str | None:
    """The course name the button sent, or ``None`` for none or a malformed one.

    A malformed name (from the browser's address) never stops the DM from
    opening: it is simply no course.
    """

    if course is None or course == "" or not _is_lms_name(course):
        return None
    return course


def _preselect_lms_course(user: str, parent_channel_id: str, lms_course: str) -> str:
    """Ask the API to choose ``lms_course`` for the DM; never fail the DM.

    Enrolment is checked from the session student's own ``LMS Enrollment``
    rows (live courses only -- the list the library identity reports), so a
    course from a page the student is not enrolled in is never sent.  The API
    checks it again against the student's fresh grants and indexed content.
    The request is signed for the session's student and the DM ``ensure_assistant``
    just returned: no owner or channel comes from the browser.  Returns
    ``unreachable`` when the API could not be reached at all (nothing more is
    sent to it then).
    """

    try:
        # ``(names, dropped)`` since B1b: a membership test on the tuple itself
        # was always false, so every course came back not_enrolled (T17).
        enrolled, _dropped = enrolled_live_lms_courses(user, limit=_MAX_ENROLMENTS)
        if lms_course not in enrolled:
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
            timeout=PRESELECTION_TIMEOUT,
        )
    except RavenChatServiceRejected as error:
        if error.status_code in _NOT_SELECTABLE_STATUSES:
            # Enrolled in the LMS but not offered by the library yet (not
            # imported, or nothing indexed): expected, not an operator error.
            return "not_selectable"
        _log_error("Raven assistant course preselection failed")
        return "unavailable"
    except Exception:  # noqa: BLE001 - the DM opens with no course chosen
        _log_error("Raven assistant course preselection failed")
        return "unreachable"
    return "selected"


def _clear_lms_course(user: str, parent_channel_id: str) -> None:
    """Forget the DM's chosen course; best-effort, bounded, never fails the DM."""

    try:
        _canonical_chat_json(
            "delete",
            user=user,
            channel_id=parent_channel_id,
            suffix="/library-selection",
            timeout=PRESELECTION_TIMEOUT,
        )
    except Exception:  # noqa: BLE001 - the DM still opens; a stale choice is re-authorized per question
        _log_error("Raven assistant course preselection clear failed")


def _log_error(title: str) -> None:
    # The title names no course and no student.
    try:
        frappe.log_error(title=title)
    except Exception:  # noqa: BLE001 - logging must never be the failure
        pass


# On a course page (``<lms>/courses/<course>[/...]``) the click also sends that
# course's name, read from the address the student is on *when they click*
# (the LMS is a single-page app, so the served path can be an earlier page).
_BUTTON = r"""<button id="raven-student-assistant" type="button" aria-label="Open my study assistant">My study assistant</button>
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
      const message = payload && payload.message;
      const hasAuth = message && Object.prototype.hasOwnProperty.call(message, "assistant_auth_path");
      const path = message && (hasAuth ? message.assistant_auth_path : message.raven_path);
      const valid = typeof path === "string" && (hasAuth ? /^\/[a-z0-9][a-z0-9-]{0,47}\/auth\/start$/.test(path) : path.startsWith("/raven/dm-channel/"));
      if (!response.ok || !valid) throw new Error("assistant unavailable");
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
    try:
        pilot_scope.require_identity(user, bootstrap=True)
    except frappe.PermissionError:
        return False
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
