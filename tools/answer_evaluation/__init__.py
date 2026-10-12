"""The answer evaluation set and its local evaluator (plan item MVP-2.4, M9.1).

A reviewed evaluation set (``answer-evaluation-set/1``) lists questions with
their expected behaviour and expected library sources.  ``export`` splits it
into question files the student simulation harness (``tools.student_simulation``)
can run, each one small enough for a single approvable serving envelope;
``score`` reads the text-free reports those runs wrote and computes the MVP-2
answer gates per language.  Nothing here makes a network call, starts a
process or reaches a paid model: running the shards is the simulation
harness's job, under an envelope the user approves.  ``compare`` (M4.10,
MVP-2.5) pairs two such run sets that differ in one tunable value -- the answer
cap or the reranker window -- and recommends one arm by a fixed decision
table; the recommendation is applied only by a reviewed manual change and
always needs GPU validation.

Imports, stated precisely: the scoring modules (``evalset``, ``runs``,
``metrics``, ``compare``) import only ``tools.student_simulation.questions`` and
``.reports`` from the harness, and load no other harness module even
transitively; ``compare`` uses ``runs`` and ``metrics`` plus
``reports.summarize`` and ``reports.SLO_SEND_TO_DELIVERED_P95_MS``, with no new
harness import.  ``export`` -- and so the CLI -- also imports
``tools.student_simulation.guard``, the one place the plan arithmetic
(``plan_refusals``, ``planned_paid_calls``, ``minimum_envelope``) lives, so
every shard is sized by the code that will admit it; that loads the guard's
module closure (``httpx``, ``subprocess``, ``stream``, the probes) without
calling any of it.  ``questions`` and ``reports`` themselves reach ``scr``
modules that import ``httpx`` and ``subprocess``.
"""
