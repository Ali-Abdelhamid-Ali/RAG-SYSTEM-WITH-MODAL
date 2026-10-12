"""Operator tool for stuck chat answers (M13, F4): ``python -m tools.chat_jobs``.

An answer whose model call ended ambiguously is quarantined as ``uncertain``
and never retried, and every later question in the same Raven thread waits
behind it (``claim_next_generation``'s barrier).  ``list-uncertain`` shows
those jobs with no student text; ``resolve-uncertain <job_id> --yes`` fails
one of them through a fenced transition so the student gets the existing
Arabic failure notice and the thread moves again (or, when the job already
holds an intact durable answer, releases that answer for delivery).
"""
