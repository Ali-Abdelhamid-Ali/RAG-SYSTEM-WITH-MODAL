"""Small LMS-only entry point that opens the student's native Raven DM."""

from __future__ import annotations

import frappe

from .provisioning import has_configured_student_role


_BUTTON = """<button id="raven-student-assistant" type="button" aria-label="Open my study assistant">My study assistant</button>
<span id="raven-student-assistant-status" role="status" aria-live="polite"></span>
<script>
(() => {
  const button = document.getElementById("raven-student-assistant");
  const status = document.getElementById("raven-student-assistant-status");
  if (!button) return;
  button.style.cssText = "position:fixed;z-index:1000;bottom:1rem;left:1rem;padding:.7rem 1rem;border:0;border-radius:.5rem;background:#1f6feb;color:#fff;cursor:pointer";
  status.style.cssText = "position:fixed;z-index:1000;bottom:4.25rem;left:1rem;color:#b42318";
  button.addEventListener("click", async () => {
    if (button.dataset.busy) return;
    button.dataset.busy = "1";
    button.disabled = true;
    try {
      const response = await fetch("/api/method/raven_chat_bridge.provisioning.ensure_assistant", {
        method: "POST", credentials: "same-origin",
        headers: {"X-Frappe-CSRF-Token": window.csrf_token || (window.frappe && window.frappe.boot && window.frappe.boot.csrf_token) || ""},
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
    response.set_data(body.replace("</body>", f"{_BUTTON}</body>", 1))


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
