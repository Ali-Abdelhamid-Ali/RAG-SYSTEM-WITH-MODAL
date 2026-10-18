"""Tell the API that LMS content changed (M13, T13).

What it does
------------
``doc_events`` on ``LMS Course``, ``Course Chapter`` and ``Course Lesson``
(``after_insert``/``on_update``/``on_trash``) and on ``File``
(``after_insert``/``on_update``/``on_trash``, only for a file attached to a
``Course Lesson``) queue one background job per change.  The job posts one
``LmsSyncNotice`` (``scr/integrations/lms_contract.py``):
``{"doctype", "name", "event", "modified"}`` -- names only, never a body,
title or file byte -- to ``POST /v1/admin/lms-sync/notify``.  The notice is a
hint: the API re-reads through the signed ``lms_read`` methods and never
trusts it for content, and the requester behind the route merges notices
that arrive close together.

Rules this module does not bend
-------------------------------
1. **It never fails the university's save or delete.**  Every hook body is
   wrapped; a failure is logged with the doctype and event only, and nothing
   is raised.  The worst outcome is a missed notice, which the API's periodic
   reconciliation covers -- reordering lessons/chapters and the LMS
   ``delete_chapter`` path write the database without any ``doc_events``
   (``.cache/m13/research/R1-frappe-lms.md`` §1.4, §3.1), so a notice was never
   the only signal.
2. **No I/O inside the hook.**  The hook only reads ``frappe.conf`` and the
   document in hand and adds one callback to ``frappe.db.after_commit`` (an
   in-memory list): a rolled-back save queues nothing, because Frappe clears
   that list on rollback.  The callback runs inside ``frappe.db.commit()``,
   after the data is committed, and does short Redis I/O there (Frappe's
   ``deduplicate`` lookup and the ``enqueue`` itself).  It is wrapped like the
   hook: a Redis failure at commit time is logged as ``not_queued`` and never
   escapes into ``commit()``, so neither the university's request nor the
   other ``after_commit`` callbacks Frappe runs after ours are affected.
   (``enqueue(..., enqueue_after_commit=True)`` was not used for exactly that
   reason: Frappe registers its own unguarded ``enqueue_call`` then.)
3. **Off unless deliberately configured.**  ``raven_chat_bridge_enabled`` must
   be exactly ``true``, ``raven_chat_bridge_lms_sync_principal`` must be a
   well-formed ``<label>@service.invalid`` principal, and
   ``raven_chat_service_url`` must be a valid API URL; otherwise the hook
   returns without queueing anything.
4. **Bulk work does not notify.**  Install, migrate, patch, uninstall and data
   import (``frappe.flags.in_*``) queue nothing; reconciliation covers them.

Where the request goes
----------------------
There is no new site key for the URL.  The notice goes to
``raven_chat_service_url`` + ``LMS_SYNC_NOTIFY_PATH``, through the same
``events._service_url`` the chat handoff uses, so the HTTPS/private-HTTP rule
has one definition and the signer's ``api_authority`` check applies as it
does to every other outbound call.  A second URL key would be a second place
that could point somewhere the signing authority does not.

How it is signed
----------------
Purpose ``library-admin`` (the library keyring; no new purpose), owner-only
claim = the LMS sync principal, no channel claim (decision ق-R).  The API
routes the path to that purpose before its ``/v1/admin/`` catch-all, requires
the owner claim and refuses any owner other than its own
``RAVEN_LMS_SYNC_PRINCIPAL``.

Deduplication
-------------
Each job has ``job_id`` = a digest of ``doctype`` + ``name`` + ``event`` +
``modified`` and ``deduplicate=True`` (Frappe 16 ``utils/background_jobs.enqueue``),
checked when the callback runs, i.e. at commit.  The same change reported
twice collapses into one job.  A *different* change to the same document
always gets its own job: a per-document id would drop a change committed
while the previous job was already ``STARTED`` (Frappe skips a duplicate id in
``QUEUED`` *or* ``STARTED``), and that job may have posted before the new
commit.  Bursts are merged by the API's requester, not here.  ``on_update``
during an insert (Frappe runs it right after ``after_insert``) is skipped
through ``doc.flags.in_insert``.  Anything still missed (a Redis outage at
commit, a failed job) is covered by the periodic reconciliation.

How the job receives the notice
-------------------------------
As one keyword, ``notice={...}``.  Never spread as ``**notice``: ``event`` is a
named parameter of ``frappe.enqueue`` itself (``enqueue(method, queue,
timeout, event=None, ...)``), so Frappe would keep it in ``queue_args`` and
the job would be called without it.  ``notice`` is not one of ``enqueue``'s
parameters (``_ENQUEUE_PARAMETERS`` lists them; a test pins the set).
"""

from __future__ import annotations

from . import pilot_scope, notice_scope

import functools
import hashlib
import json
import logging
from datetime import UTC, datetime

import frappe
import requests

from .events import _service_url
from .lms_read import LMS_SYNC_PRINCIPAL_CONF, _is_name, _is_principal, _rfc3339, _utc
from .service_auth import BridgeServiceAuthError, json_bytes, service_purpose, signed_headers
from .transport_tls import bridge_tls_verify

# Frozen with the API (``scr/integrations/lms_sync_api.LMS_SYNC_NOTIFY_PATH``):
# an RFC 9421 signature covers the request target.
LMS_SYNC_NOTIFY_PATH = "/v1/admin/lms-sync/notify"
LMS_CONTENT_DOCTYPES = frozenset({"LMS Course", "Course Chapter", "Course Lesson"})
LMS_FILE_PARENT_DOCTYPE = "Course Lesson"
_EVENTS = {"after_insert": "insert", "on_update": "update", "on_trash": "delete"}
_QUEUE = "short"
_JOB_TIMEOUT_SECONDS = 60
_REQUEST_TIMEOUT_SECONDS = (5, 15)
_JOB_ID_PREFIX = "raven-lms-sync-notify"
_BULK_FLAGS = ("in_install", "in_migrate", "in_patch", "in_uninstall", "in_import", "in_install_app")
_LOGGER_NAME = "raven_chat_bridge.lms_sync_notify"
_JOB_METHOD = "raven_chat_bridge.lms_sync_notify.post_lms_sync_notice"
# The job's keyword.  It must not be a parameter ``frappe.enqueue`` keeps for
# itself (Frappe 16 ``utils/background_jobs.enqueue``), or the job never sees it.
_JOB_KWARG = "notice"
_ENQUEUE_PARAMETERS = frozenset({
    "method", "queue", "timeout", "event", "is_async", "async", "job_name", "now",
    "enqueue_after_commit", "on_success", "on_failure", "at_front", "job_id",
    "deduplicate", "at_front_when_starved",
})


# --- hooks (registered in hooks.py) ----------------------------------------


def enqueue_lms_content_notice(doc, method=None) -> None:
    """``after_insert``/``on_update``/``on_trash`` on the three LMS doctypes."""

    _hook(doc, method, file=False)


def enqueue_lms_file_notice(doc, method=None) -> None:
    """``after_insert``/``on_update``/``on_trash`` on lesson-attached ``File``."""

    _hook(doc, method, file=True)


def enqueue_lms_reference_notice(doc, method=None) -> None:
    """Translate a real child document event to an existing parent-update notice."""
    try:
        if method not in _EVENTS or not lms_sync_notify_enabled() or _bulk_operation():
            return
        kinds = {"Chapter Reference": ("LMS Course", "chapters"), "Lesson Reference": ("Course Chapter", "lessons")}
        expected = kinds.get(_field(doc, "doctype"))
        if expected is None or _field(doc, "parenttype") != expected[0] or _field(doc, "parentfield") != expected[1]:
            return
        parent = _field(doc, "parent")
        if not _is_name(parent):
            return
        fields = ["name"] if expected[0] == "LMS Course" else ["name", "course", "is_scorm_package"]
        rows = frappe.get_all(expected[0], filters={"name": parent}, fields=fields, limit=2)
        if len(rows) != 1 or rows[0].get("name") != parent:
            return
        metadata = dict(rows[0], doctype=expected[0], modified=None)
        # Child raw index changes do not advance parent.modified. A fresh hint
        # stamp avoids deduplicating distinct commits under the old parent stamp.
        _hook(metadata, "on_update", file=False)
    except Exception:
        _record(doctype=None, event="update", outcome="not_queued")


def _hook(doc, method, *, file: bool) -> None:
    doctype = None
    event = None
    try:
        event = _EVENTS.get(method) if isinstance(method, str) else None
        if event is None or not lms_sync_notify_enabled() or _bulk_operation():
            return
        if file:
            if _field(doc, "attached_to_doctype") != LMS_FILE_PARENT_DOCTYPE:
                return
            doctype = "File"
        else:
            doctype = _field(doc, "doctype")
            if doctype not in LMS_CONTENT_DOCTYPES:
                return
        if event == "update" and _in_insert(doc):
            # Frappe runs ``on_update`` right after ``after_insert`` on an
            # insert; one notice per insert is enough.
            return
        notice = build_notice(doctype=doctype, name=_field(doc, "name"), event=event, modified=_field(doc, "modified"))
        # The commit barrier: Frappe clears ``after_commit`` on rollback, so a
        # rolled-back save or delete queues nothing.  In memory; no I/O here.
        # Resolve only approved metadata before trash; never take a stamp from doc.
        stamp = notice_scope.capture(doc, notice)
        frappe.db.after_commit.add(functools.partial(_enqueue_notice, notice, scope_stamp=stamp))
    except Exception:
        # Rule 1: the university's save completes regardless.
        _record(doctype=doctype, event=event, outcome="not_queued")


def _enqueue_notice(notice: dict[str, str], *, scope_stamp=None) -> None:
    """Runs inside ``frappe.db.commit()``, after the data is committed; never raises."""

    try:
        notice_scope.check(notice, scope_stamp)
        kwargs = {_JOB_KWARG: dict(notice)}
        if scope_stamp is not None:
            kwargs["scope_stamp"] = scope_stamp
        frappe.enqueue(
            _JOB_METHOD,
            queue=_QUEUE,
            timeout=_JOB_TIMEOUT_SECONDS,
            job_id=notice_job_id(notice),
            deduplicate=True,
            **kwargs,
        )
    except Exception:
        # Rule 1 again: an exception here would escape from ``commit()`` after
        # the data is written and skip every later ``after_commit`` callback.
        _record(doctype=notice.get("doctype"), event=notice.get("event"), outcome="not_queued")


# --- the background job ------------------------------------------------------


def post_lms_sync_notice(*, notice: dict, scope_stamp=None) -> None:
    """Post one ``library-admin``-signed notice; log the outcome and never raise."""

    doctype = event = None
    try:
        if not lms_sync_notify_enabled():
            return
        if not isinstance(notice, dict) or set(notice) != {"doctype", "name", "event", "modified"}:
            raise frappe.ValidationError("Raven LMS notice is invalid")
        doctype, name, event, modified = notice["doctype"], notice["name"], notice["event"], notice["modified"]
        current = notice_scope.check(notice, scope_stamp, recheck_metadata=True)
        principal = frappe.conf.get(LMS_SYNC_PRINCIPAL_CONF)
        body = json_bytes(_checked_notice(doctype=doctype, name=name, event=event, modified=modified))
        url = f"{_service_url()}{LMS_SYNC_NOTIFY_PATH}"
    except Exception:
        _record(doctype=None, event=None, outcome="invalid")
        return
    try:
        headers = signed_headers(
            method="POST",
            url=url,
            purpose=service_purpose("library-admin"),
            site=_site(),
            # Owner-only: the service principal, never a student and never a
            # channel (decision ق-R).
            owner_user_id=principal,
            channel_id=None,
            body=body,
        )
    except BridgeServiceAuthError:
        _record(doctype=doctype, event=event, outcome="unsigned")
        return
    except Exception:
        _record(doctype=doctype, event=event, outcome="unsigned")
        return
    headers["content-type"] = "application/json"
    try:
        response = requests.post(
            url, headers=headers, data=body, timeout=_REQUEST_TIMEOUT_SECONDS, allow_redirects=False, verify=bridge_tls_verify()
        )
    except requests.RequestException:
        # Not retried: a missed notice is covered by the periodic reconciliation.
        _record(doctype=doctype, event=event, outcome="unreachable")
        return
    except Exception:
        _record(doctype=doctype, event=event, outcome="unreachable")
        return
    try:
        notice_scope.check_receipt(response, notice, current)
    except Exception:
        _record(doctype=doctype, event=event, outcome="invalid_receipt")
        return
    try:
        _record(doctype=doctype, event=event, outcome=f"http_{int(response.status_code)}")
    except Exception:
        return


# --- pieces --------------------------------------------------------------------


def lms_sync_notify_enabled() -> bool:
    """True only for an explicitly enabled bridge with a valid principal and API URL."""

    try:
        if pilot_scope.enabled():
            notice_scope.snapshot()
        if not pilot_scope.config_bool("raven_chat_bridge_enabled"):
            return False
        if not _is_principal(frappe.conf.get(LMS_SYNC_PRINCIPAL_CONF)):
            return False
        _service_url()
    except Exception:
        return False
    return True


def build_notice(*, doctype, name, event: str, modified) -> dict[str, str]:
    """The ``LmsSyncNotice`` wire body; a delete is stamped with the time it happened."""

    stamp = datetime.now(UTC)
    if event != "delete" and modified not in (None, ""):
        try:
            stamp = _utc(modified)
        except Exception:
            # A hint, not a record: an unconvertible ``modified`` (e.g. no
            # ``raven_chat_bridge_timezone``) is stamped now rather than dropped.
            stamp = datetime.now(UTC)
    return _checked_notice(doctype=doctype, name=name, event=event, modified=_rfc3339(stamp))


def notice_job_id(notice: dict[str, str]) -> str:
    """One job id per change (document + event + ``modified``), revealing no name."""

    key = "\x00".join(notice[field] for field in ("doctype", "name", "event", "modified"))
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return f"{_JOB_ID_PREFIX}:{digest}"


def _checked_notice(*, doctype, name, event, modified) -> dict[str, str]:
    if doctype not in LMS_CONTENT_DOCTYPES | {"File"}:
        raise frappe.ValidationError("Raven LMS notice doctype is invalid")
    if event not in set(_EVENTS.values()):
        raise frappe.ValidationError("Raven LMS notice event is invalid")
    if not _is_name(name):
        # The value never reaches the message.
        raise frappe.ValidationError("Raven LMS notice name is invalid")
    if not isinstance(modified, str) or not modified.endswith("Z"):
        raise frappe.ValidationError("Raven LMS notice timestamp is invalid")
    return {"doctype": doctype, "name": name, "event": event, "modified": modified}


def _field(doc, name: str):
    if isinstance(doc, dict):
        return doc.get(name)
    return getattr(doc, name, None)


def _in_insert(doc) -> bool:
    flags = _field(doc, "flags")
    value = flags.get("in_insert") if isinstance(flags, dict) else getattr(flags, "in_insert", None)
    return bool(value)


def _bulk_operation() -> bool:
    flags = getattr(frappe, "flags", None)
    if flags is None:
        return False
    for flag in _BULK_FLAGS:
        value = flags.get(flag) if isinstance(flags, dict) else getattr(flags, flag, None)
        if value:
            return True
    return False


def _site() -> str:
    value = getattr(getattr(frappe, "local", None), "site", None)
    if not isinstance(value, str) or not value:
        raise frappe.ValidationError("Raven site identity is unavailable")
    return value


def _logger() -> logging.Logger:
    logger = logging.getLogger(_LOGGER_NAME)
    if not any(getattr(handler, "_raven_bridge_lms_sync", False) for handler in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler._raven_bridge_lms_sync = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _record(*, doctype, event, outcome: str) -> None:
    """One audit line: the doctype, the event and the outcome; never a name."""

    try:
        payload = {"outcome": outcome}
        if doctype in LMS_CONTENT_DOCTYPES | {"File"}:
            payload["doctype"] = doctype
        if event in set(_EVENTS.values()):
            payload["event"] = event
        _logger().info(
            "raven_bridge_lms_sync_notice %s",
            json.dumps(payload, separators=(",", ":"), sort_keys=True),
        )
    except Exception:
        return
