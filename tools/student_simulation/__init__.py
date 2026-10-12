"""Opt-in GPU student simulation harness (plan item 1.3, M3.4).

One synthetic student asks a reviewed question file through the isolated
Raven stack exactly as the Raven composer would, and the harness writes a cost
receipt, a quality report and a latency report that carry identifiers, counts
and timings only -- never question, answer or source text.

``python -m tools.student_simulation plan`` is offline.  ``preflight`` and
``run`` refuse unless ``RAVEN_LIVE_STUDENT_E2E`` is exactly ``1`` and an
approved serving-ledger envelope is named and confirmed.  The harness reads
that envelope; it never creates, edits or tops one up, it never deploys
anything to Modal, and every ``run`` that passed preflight ends by stopping the
live Modal app and confirming the stop with ``tools/check_modal_runtime_cost.py``.
"""
