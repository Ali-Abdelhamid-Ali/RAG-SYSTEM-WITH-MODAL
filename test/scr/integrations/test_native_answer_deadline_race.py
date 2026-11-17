"""The answer's first deadline checkpoint never ends the dispatcher (cold burst 2026-11-10).

The claim checked the 480 s acceptance deadline; under the burst the deadline
passed before ``_generate_answer``'s own first checkpoint, whose
``NativeLibraryDeadlineExceeded`` was outside the handler's ``try``.  It reached
the claim loop's task group and exited the dispatcher with every in-flight job.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import scr.integrations.raven_job_service as jobs


def test_a_deadline_that_passes_after_the_claim_fails_the_job_quietly() -> None:
    calls: list[str] = []
    previews: list[tuple[str, str | None]] = []

    async def native_call(method: str, **_kwargs):
        calls.append(method)
        return False  # nothing to reconcile

    async def remaining_or_fail(_job):
        calls.append("deadline_checkpoint")
        raise jobs.NativeLibraryDeadlineExceeded("native library end-to-end deadline elapsed")

    handler = SimpleNamespace(
        _native_call=native_call,
        _native_library_remaining_or_fail=remaining_or_fail,
        _preview=lambda _job, event_type, *, state=None, **_kw: previews.append((event_type, state)),
    )
    job = SimpleNamespace(
        id=uuid4(), owner_identity_epoch="a" * 64, owner_user_id="s00001@load-test.invalid", lease_fence=3, chat_id=None, kind="answer",
        question="What is myopia?", question_digest="d" * 64, site="mobile", channel_id="mobile:c",
    )

    # Returns instead of raising: the claim loop's task group never sees it.
    asyncio.run(jobs.NativeRavenJobGenerationHandler._generate_answer(handler, job))

    assert calls == ["reconcile_native_persisted_answer", "deadline_checkpoint"]
    assert previews == [("failed", "failed")]
