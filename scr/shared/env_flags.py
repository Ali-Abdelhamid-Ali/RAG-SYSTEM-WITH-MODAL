"""One strict coercion seam for deployment boolean flags.

Why strict, and why only ``true``/``false``
-------------------------------------------
``RAVEN_LIBRARY_HYBRID_ENABLED`` and ``RAG_LIBRARY_ENABLED`` select *which
index family answers a student's question*.  A tolerant parser that silently
reads an unrecognised spelling as "off" changes retrieval correctness with no
operator-visible signal, so refusing to start is the correct failure mode for
this class of flag: a typo must be loud, not quietly dense-only.

The accepted value set is deliberately narrow — ``true`` or ``false``,
case-insensitive and surrounding whitespace stripped, with absent/empty
meaning the caller's default.  ``1``/``0``/``yes``/``no``/``on``/``off`` are
rejected.  That narrowing was verified against every place this repository
actually sets these variables before being chosen:

* ``infrastructure/raven_isolated/api.compose.yml``,
  ``evaluation.compose.yml``, ``library.activate.compose.yml``,
  ``query.hybrid.policy.activate.compose.yml`` and
  ``query.evaluation.activate.compose.yml`` set only the literals ``"true"``
  and ``"false"`` (``library.activate.compose.yml`` via the default
  ``${RAVEN_LIBRARY_HYBRID_ENABLED:-false}``).
* ``.env.chat.example`` sets ``RAG_LIBRARY_ENABLED=false`` and
  ``RAVEN_LIBRARY_HYBRID_ENABLED=false``.
* ``docs/env-contract.md`` already documents ``RAG_LIBRARY_ENABLED`` as
  "exactly ``true`` or ``false``".
* ``MANUAL_TEST_GUIDE.md`` only tells the operator not to enable hybrid yet;
  it names no value.

No deployment artefact, example file or CI workflow in the tree uses a
non-canonical spelling, so no current deployment is broken by refusing them.
Had one been in use, the right call would have been to accept that documented
value set everywhere instead — the invariant that matters is that *every*
process agrees byte-for-byte on the accepted input and fails the same way.

This module holds no module-level environment state: it is a pure coercion
seam.  Processes read it once at their entry point and pass the resulting
frozen values down, rather than letting domain modules reach for ``os.getenv``.
Integer coercion is not duplicated here; ``scr.helper._integer`` remains the
canonical one.
"""

from __future__ import annotations

import os

#: The complete accepted input set, after ``strip().lower()``.
TRUE_VALUES = frozenset({"true"})
FALSE_VALUES = frozenset({"false"})


def strict_boolean(name: str, raw: str | None, *, default: bool = False) -> bool:
    """Coerce one already-read value, or raise the one shared failure.

    ``None`` and an all-whitespace value mean "unset" and yield ``default``.
    """

    if raw is None:
        return default
    normalized = raw.strip().lower()
    if not normalized:
        return default
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    raise RuntimeError(f"{name} must be true or false")


def strict_environment_boolean(name: str, *, default: bool = False) -> bool:
    """Read one deployment flag from the environment through the strict seam."""

    return strict_boolean(name, os.getenv(name), default=default)


def library_hybrid_enabled_from_environment() -> bool:
    """The server-owned hybrid index-profile gate.

    Every process that can route a library query — the mountable API, the
    ingestion worker and both job-service composition paths — must answer this
    question identically.  A split decision would let one half index or answer
    from the hybrid collections while the other half refuses to start.
    """

    return strict_environment_boolean("RAVEN_LIBRARY_HYBRID_ENABLED", default=False)


def library_runtime_enabled_from_environment() -> bool:
    """The library mount gate, shared by the API and the dispatcher.

    This answers only whether the library runtime was requested.  The caller
    still has to pass
    ``scr.integrations.library_access.require_library_deployment_environment()``
    separately (``isolated``, or ``production`` with signed service auth and
    HTTPS bridge calls).
    """

    return strict_environment_boolean("RAG_LIBRARY_ENABLED", default=False)


#: The manual-upload fallback switch (M13, the owner's decision of 2026-10-13:
#: «خلي الأساسي هو المزامنة من الـLMS مش إن حد يرفع»).
LIBRARY_MANUAL_UPLOAD_VARIABLE = "RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED"


def library_manual_upload_enabled_from_environment() -> bool:
    """Whether the manual library uploads are open (the LMS sync is the primary source).

    ``false`` closes every route that stages a new file or URL by hand, or
    re-indexes one by hand: a moderator's academic upload, web resource and
    reindex, and a student's private upload
    (``scr/integrations/library_api.py`` ``ManualUploadGateMiddleware``).
    Reading, publication and deletion stay open, and the LMS sync never goes
    through those routes (it stages inside the library worker), so it is not
    affected.

    The code default is ``true`` so a deployment that never names the switch
    keeps the behaviour it had; ``infrastructure/production/compose.yml``
    sets it ``false`` by default, and the isolated stack ``true``.  Parsed
    strictly like every flag here: a typo refuses startup instead of quietly
    opening or closing uploads.
    """

    return strict_environment_boolean(LIBRARY_MANUAL_UPLOAD_VARIABLE, default=True)
