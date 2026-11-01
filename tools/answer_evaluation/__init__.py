"""The answer evaluation set and its local evaluator (plan item MVP-2.4, M9.1).

A reviewed evaluation set (``answer-evaluation-set/1``) lists questions with
their expected behaviour and expected library sources.  ``export`` splits it
into question files the student simulation harness (``tools.student_simulation``)
can run, each one a short run;
``score`` reads the text-free reports those runs wrote and computes the MVP-2
answer gates per language.  Nothing here makes a network call, starts a
process or reaches a paid model: running the shards is the simulation
harness's job.

Imports, stated precisely: the scoring modules (``evalset``, ``runs``,
``metrics``) import only ``tools.student_simulation.questions`` and
``.reports`` from the harness, and load no other harness module even
transitively; so does ``export`` (and so the CLI).  ``questions`` and
``reports`` themselves reach ``scr`` modules that import ``httpx`` and
``subprocess``.
"""
