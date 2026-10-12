"""Operator tool for the LMS sync (M13, T14): ``python -m tools.lms_sync``.

``plan`` reads the LMS through the signed bridge reader and estimates what a
full sync would index, with no database, no GPU and no write to the LMS;
``run --yes`` queues one full ``lms_sync`` job for the library worker (which
spends GPU seconds on embedding); ``status`` and ``report`` read the library's
own tables.  Every report goes to ``<repo>/.cache/lms-sync`` (0700 directory,
0600 files); chunk text is written only to a sample file there, never to
stdout or a log (decision ق-K, human review of tolerant extraction).
"""
