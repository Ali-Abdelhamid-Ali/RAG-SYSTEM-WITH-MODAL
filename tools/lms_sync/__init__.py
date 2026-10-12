"""Operator tool for the LMS sync (M13, T14): ``python -m tools.lms_sync``.

``plan`` reads the LMS through the signed bridge reader and estimates what a
full sync would index, with no database, no GPU and no write to the LMS;
``run --yes`` queues one full ``lms_sync`` job for the library worker (which
spends GPU seconds on embedding); ``status`` and ``report`` read the library's
own tables.  Every report goes to one private directory (0700, files
0600): ``--report-dir``, else ``RAVEN_LMS_SYNC_REPORT_DIR``, else
``<repo>/.cache/lms-sync``.  Chunk text is written only to a sample file
there, never to stdout or a log (decision ق-K, human review of tolerant extraction).
"""
