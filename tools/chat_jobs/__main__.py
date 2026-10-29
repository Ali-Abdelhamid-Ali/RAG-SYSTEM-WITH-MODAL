"""``python -m tools.chat_jobs {list-uncertain,resolve-uncertain}`` -- stuck answers (M13, F4).

* ``list-uncertain``  read-only.  Every ``uncertain`` native answer, oldest
  first: the job id, the thread as a pseudonym, the recorded failure kind,
  how long it has been uncertain, how many later questions of the same thread
  wait behind it, and whether it is old enough to resolve.  Never the
  question, the owner, the channel name or any answer text.  The pseudonym is
  an HMAC under a key made fresh for each run and never shown, so it groups
  the jobs of one thread inside one listing and means nothing outside it.
  At most ``--limit`` jobs (default 100, at most 500) are shown; a longer
  list says so (``"truncated": true`` and an Arabic line).
* ``resolve-uncertain <job_id> --yes``  acts on that one job
  (``RagChatJobRepository.resolve_uncertain_answer_by_operator``: row lock,
  still ``uncertain``, uncertain for at least ``--min-age-minutes`` -- never
  below 10).  Normally it moves the job to ``failed``, keeping the recorded
  failure kind; the dispatcher then delivers the existing Arabic failure
  notice (``failure_notice_text``) through the signed callback, and the next
  question of the thread is claimed.  If the job already holds an intact
  durable answer, that answer is released for delivery instead (``answered``)
  -- no worker would ever deliver it otherwise.  No model call is made and
  nothing is regenerated.  Without ``--yes`` it refuses and writes nothing.

Order is not guaranteed: once the job is failed, the thread's next question
is claimed at once while the notice waits for the delivery loop, which
serves persisted answers first.  The failure notice usually arrives while
the next answer is still being generated, but it can arrive after the reply
to the next question.

Exit codes: 0 done; 2 refused (usage, missing ``--yes``, configuration, or
the job is not eligible -- nothing written); 3 the database failed before
anything was committed -- nothing written; 4 the commit itself failed, so
whether the change was written is unknown (run ``list-uncertain`` to see).
Run it where the dispatcher's database settings are.  The isolated stack::

    docker compose -f infrastructure/raven_isolated/api.compose.yml \
        exec rag-chat-native-dispatcher python -m tools.chat_jobs list-uncertain

Production (``infrastructure/production/RUNBOOK.md`` §12)::

    dc exec dispatcher python -m tools.chat_jobs list-uncertain
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import secrets
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, TextIO
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from scr.DB.config import DatabaseSettings
from scr.DB.crud.jobs import OPERATOR_UNCERTAIN_MIN_AGE_SECONDS, RagChatJobRepository
from scr.DB.database import create_session_factory

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_FAILED = 3
EXIT_UNKNOWN = 4

MIN_AGE_MINUTES = OPERATOR_UNCERTAIN_MIN_AGE_SECONDS // 60
#: Thirty days, the repository's own upper bound.
MAX_AGE_MINUTES = 30 * 24 * 60
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500

RESOLVE_WARNING_AR = (
    "تحذير: resolve-uncertain بيقفل الـjob ده نهائيًا كـfailed (إلا لو ليه إجابة متسجلة سليمة، فبتتسلّم هي). "
    "الطالب هياخد رسالة الفشل العربية، والسؤال مش هيتعاد توليده، والأسئلة اللي بعده في نفس الـthread هتتشغّل. "
    "شغّل list-uncertain الأول."
)

#: The outcomes that wrote something and therefore need a commit.
WRITING_OUTCOMES = frozenset({"resolved", "answer_recovered"})

REFUSALS_AR = {
    "not_found": "مرفوض: مفيش answer job native بالـid ده. ما اتغيرش حاجة.",
    "not_uncertain": "مرفوض: الـjob مش uncertain دلوقتي (اتحل أو اتغير). ما اتغيرش حاجة.",
    "too_recent": "مرفوض: الـjob uncertain من أقل من الحد ({minutes} دقيقة)، فممكن يكون worker لسه شغال عليه. ما اتغيرش حاجة.",
}

ORDER_NOTE_AR = (
    "- الترتيب مش مضمون: السؤال اللي بعده في الـthread بيتشغّل فورًا، فرسالة الفشل ممكن توصل بعد رد السؤال اللي بعده."
)

COMMIT_UNKNOWN_AR = (
    "النتيجة مش مؤكدة: الاتصال بقاعدة البيانات وقع وقت الـcommit ({error})، فممكن يكون الـjob اتغير فعلًا. "
    "ما تعيدش الأمر على طول؛ شغّل list-uncertain تتأكد إذا كان لسه uncertain."
)


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # noqa: D401 - argparse hook
        raise _UsageError(message)


def _minutes(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number of minutes") from None
    if not MIN_AGE_MINUTES <= value <= MAX_AGE_MINUTES:
        raise argparse.ArgumentTypeError(f"must be between {MIN_AGE_MINUTES} and {MAX_AGE_MINUTES}")
    return value


def _limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number") from None
    if not 1 <= value <= MAX_LIST_LIMIT:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_LIST_LIMIT}")
    return value


def _job_id(raw: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a job UUID") from None


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m tools.chat_jobs", description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list-uncertain", help="read-only: uncertain answers, no student text")
    listing.add_argument("--min-age-minutes", type=_minutes, default=MIN_AGE_MINUTES,
                         help=f"the age shown as resolvable (default and minimum {MIN_AGE_MINUTES})")
    listing.add_argument("--limit", type=_limit, default=DEFAULT_LIST_LIMIT,
                         help=f"show at most this many, oldest first (default {DEFAULT_LIST_LIMIT}, at most {MAX_LIST_LIMIT})")
    listing.add_argument("--json", action="store_true", help="print the JSON listing only")
    resolve = commands.add_parser("resolve-uncertain", help="fail one stale uncertain answer (needs --yes)")
    resolve.add_argument("job_id", type=_job_id)
    resolve.add_argument("--min-age-minutes", type=_minutes, default=MIN_AGE_MINUTES,
                         help=f"refuse a job uncertain for less than this (default and minimum {MIN_AGE_MINUTES})")
    resolve.add_argument("--yes", action="store_true", help="confirm the terminal failure")
    return parser


def _default_session_factory() -> Callable[[], Any]:
    return create_session_factory(DatabaseSettings.from_environment())


def thread_pseudonym(key: bytes, site: str, channel_id: str) -> str:
    """A per-run pseudonym of one thread: never the channel name itself."""

    message = json.dumps([site, channel_id], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "thread-" + hmac.new(key, message, hashlib.sha256).hexdigest()[:12]


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _list(
    session_factory: Callable[[], Any], *, now: datetime, min_age_minutes: int, key: bytes, limit: int,
) -> dict:
    with session_factory() as session:
        # One more than shown, so a cut list is never presented as complete.
        jobs = RagChatJobRepository(session).list_uncertain_answers(limit=limit + 1)
    truncated = len(jobs) > limit
    jobs = jobs[:limit]
    rows = []
    for job in jobs:
        age_seconds = max(0, int((now - job.uncertain_since).total_seconds()))
        rows.append({
            "job_id": str(job.job_id),
            "thread": thread_pseudonym(key, job.site, job.channel_id),
            "failure_kind": job.failure_kind,
            "uncertain_minutes": age_seconds // 60,
            "accepted_minutes_ago": max(0, int((now - job.accepted_at).total_seconds())) // 60,
            "waiting_jobs": job.waiting_jobs,
            "resolvable": age_seconds >= min_age_minutes * 60,
        })
    return {"jobs": rows, "truncated": truncated, "limit": limit}


def _list_summary_ar(listing: dict, *, min_age_minutes: int) -> str:
    rows = listing["jobs"]
    if not rows:
        return "مفيش ولا answer job في حالة uncertain."
    count = f"أول {len(rows)} بس، وفيه أكتر" if listing["truncated"] else str(len(rows))
    lines = [f"answer jobs في حالة uncertain: {count} (الأقدم الأول؛ الحد للـresolve {min_age_minutes} دقيقة)"]
    for row in rows:
        flag = "ينفع resolve" if row["resolvable"] else "لسه بدري"
        lines.append(
            f"- {row['job_id']}  {row['thread']}  failure_kind={row['failure_kind']}  "
            f"uncertain من {row['uncertain_minutes']} دقيقة  واقف وراه {row['waiting_jobs']}  ({flag})"
        )
    if listing["truncated"]:
        lines.append(
            f"- القايمة متقصوصة عند {listing['limit']}: فيه jobs uncertain أكتر مش ظاهرة. "
            f"حل الأقدم الأول أو زوّد --limit (لحد {MAX_LIST_LIMIT})."
        )
    lines.append("- الـthread pseudonym بيتغير مع كل تشغيل؛ بيجمّع jobs نفس الـthread جوه القايمة دي بس.")
    return "\n".join(lines)


def main(
    argv: Sequence[str] | None = None,
    *,
    session_factory_factory: Callable[[], Callable[[], Any]] | None = None,
    now: Callable[[], datetime] | None = None,
    pseudonym_key: bytes | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    try:
        arguments = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except _UsageError as error:
        print(f"usage error: {error}", file=err)
        return EXIT_REFUSED
    clock = now or (lambda: datetime.now(UTC))
    make_sessions = session_factory_factory or _default_session_factory

    if arguments.command == "resolve-uncertain" and not arguments.yes:
        print(RESOLVE_WARNING_AR, file=err)
        print("مرفوض: resolve-uncertain محتاج --yes صريح. ما اتغيرش حاجة.", file=err)
        return EXIT_REFUSED

    commit_error: SQLAlchemyError | None = None
    try:
        sessions = make_sessions()
        if arguments.command == "list-uncertain":
            listing = _list(
                sessions, now=_utc(clock()), min_age_minutes=arguments.min_age_minutes,
                key=pseudonym_key or secrets.token_bytes(32), limit=arguments.limit,
            )
        else:
            current = _utc(clock())
            with sessions() as session:
                transaction = session.begin()
                try:
                    result = RagChatJobRepository(session).resolve_uncertain_answer_by_operator(
                        job_id=arguments.job_id,
                        min_age_seconds=arguments.min_age_minutes * 60,
                        # The ledger stores naive UTC (``utc_now``).
                        now=current.replace(tzinfo=None),
                    )
                except BaseException:
                    transaction.rollback()
                    raise
                if result.outcome in WRITING_OUTCOMES:
                    # Kept apart from the errors above: a commit that fails
                    # mid-way may or may not have been written.
                    try:
                        transaction.commit()
                    except SQLAlchemyError as error:
                        commit_error = error
                else:
                    transaction.rollback()
    except (RuntimeError, ValueError) as error:
        # Fixed texts from the settings loader name a variable, never its value.
        print(f"مرفوض: إعدادات قاعدة البيانات ناقصة أو غلط: {error}. ما اتغيرش حاجة.", file=err)
        return EXIT_REFUSED
    except SQLAlchemyError as error:
        print(f"فشل: قاعدة البيانات ({type(error).__name__}). ما اتغيرش حاجة.", file=err)
        return EXIT_FAILED

    if arguments.command == "list-uncertain":
        if not arguments.json:
            print(_list_summary_ar(listing, min_age_minutes=arguments.min_age_minutes), file=out)
        print(json.dumps(listing, ensure_ascii=False, sort_keys=True, indent=1), file=out)
        return EXIT_OK

    print(RESOLVE_WARNING_AR, file=err)
    if commit_error is not None:
        print(COMMIT_UNKNOWN_AR.format(error=type(commit_error).__name__), file=err)
        return EXIT_UNKNOWN
    if result.outcome not in WRITING_OUTCOMES:
        print(REFUSALS_AR[result.outcome].format(minutes=arguments.min_age_minutes), file=err)
        return EXIT_REFUSED
    if result.outcome == "answer_recovered":
        print(
            f"الـjob {result.job_id} كان ليه إجابة متسجلة سليمة، فاتنقل لـanswered "
            f"(failure_kind كان {result.failure_kind}).",
            file=out,
        )
        print("- الـdispatcher هيسلّم الإجابة المتسجلة نفسها (من غير توليد)، وبعد التسليم الـthread يتفك.", file=out)
        return EXIT_OK
    print(f"اتقفل الـjob {result.job_id} كـfailed (failure_kind={result.failure_kind}).", file=out)
    if result.notice_due:
        print("- الـthread اتفك، والـdispatcher هيبعت رسالة الفشل العربية للطالب في الساعة الجاية.", file=out)
        print(ORDER_NOTE_AR, file=out)
    else:
        print("- الـthread اتفك، بس الـjob ده مش هياخد رسالة فشل (مفيش failure_kind مؤهل أو رد متسجل).", file=out)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - command-line entry
    raise SystemExit(main())
