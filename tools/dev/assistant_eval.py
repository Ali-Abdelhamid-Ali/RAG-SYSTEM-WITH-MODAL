"""Answer-quality evaluation of the assistant (plan W0, 2026-11-05).

Runs ``tools/dev/eval_questions.json`` through the mobile API as the test
student (the same OAuth login as ``assistant_e2e.py``), one conversation at a
time, and flags each answer with deterministic checks:

* ``loop``          a word 8-gram repeated 3+ times (the "الجسم النقطي" ×20 case);
* ``early_stop``    a detail/multipart answer that ends on a lead-in ("…منها:")
                    or is shorter than ``EARLY_STOP_CHARS``;
* ``echo``          the answer is (almost) the question again;
* ``footer_dup``    the sources line appears more than once;
* ``ack``           a bare acknowledgement instead of an answer;
* ``image_invented`` an ``image_ref_no_image`` turn answered as if an image existed;
* ``missing``       an ``expect_contains`` text is absent;
* ``language``      an Arabic question answered without Arabic (or the reverse).

Each row is written as JSON lines (``--out``) with the request id, so the job,
its decision and its LangSmith trace can be joined later; a summary per split
(real / heldout) is printed.  The checks are about the *mechanism* (loops,
echoes, invented images), never about one question's wording, so a fix that
only memorises the real questions does not pass the held-out split.

Every turn is a paid model call: run only when the owner asks.  Until the
server accepts ``conversation_id`` (plan W6), conversations of one course share
the mobile history; ``--isolate`` sends one per conversation once it does.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # ``python tools/dev/assistant_eval.py``
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.dev.assistant_e2e import Mobile, _credentials, _data, _origin, mobile_token, student_session

__all__ = ["Flags", "check_answer", "load_conversations", "main"]

#: A repeated word n-gram of this length, seen this many times, is a loop.
LOOP_NGRAM_WORDS = 8
LOOP_MIN_REPEATS = 3
#: A detail answer shorter than this (after the sources line) stopped early.
EARLY_STOP_CHARS = 160
#: The answer matches the question at or above this ratio: an echo.
ECHO_RATIO = 0.8
#: A 429 (the per-student question limit) is waited out, then the same
#: request is sent again (same ``request_id``: idempotent), at most this long.
RATE_LIMIT_MAX_WAIT_SECONDS = 900
#: Release 2026-11-08 (C4): the student's question limit is 10 per 300 s
#: (``ASSISTANT_MOBILE_RATE_*``); the eval paces itself under it instead of
#: being refused and sleeping.  ``--pace-margin`` seconds are added to each wait.
DEFAULT_RATE_LIMIT = 10
DEFAULT_RATE_WINDOW_SECONDS = 300.0
DEFAULT_PACE_MARGIN_SECONDS = 2.0
#: A turn whose server time is at least this long waited for a cold GPU.
COLD_WAIT_SECONDS = 120.0
_DETAIL_KINDS = frozenset({"detail", "multipart"})
_SOURCES_LINE = re.compile(r"(المصادر\s*:|Sources\s*:)")
_ARABIC = re.compile(r"[؀-ۿ]")
_LATIN = re.compile(r"[A-Za-z]")
_INVISIBLE = re.compile(r"[‎‏⁦-⁩‪-‮​-‍⁠﻿]")
_LEAD_IN_END = re.compile(r"(:|：|منها|التالية|following|include|includes)\s*$", re.IGNORECASE)
_ACKS = ("تم تحديث", "updated the summary", "sure", "حاضر", "تمام")
#: Words that describe a picture's content; an answer to a question about an
#: image that was never sent must not contain them as a finding.
_IMAGE_FINDINGS = re.compile(
    r"(الصورة (تظهر|توضح|بها|فيها)|تظهر الصورة|the image shows|the x-ray shows|i can see|يظهر في الصورة)",
    re.IGNORECASE,
)


@dataclass
class Flags:
    loop: bool = False
    early_stop: bool = False
    echo: bool = False
    footer_dup: bool = False
    ack: bool = False
    image_invented: bool = False
    missing: bool = False
    language: bool = False

    def names(self) -> list[str]:
        return [name for name, value in asdict(self).items() if value]


def _plain(text: str) -> str:
    return _INVISIBLE.sub("", text or "").strip()


def _body(text: str) -> str:
    """The answer without the service's sources block."""

    match = _SOURCES_LINE.search(text)
    return text[: match.start()].strip() if match else text.strip()


def _normalized(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


def _max_ngram_repeats(text: str, size: int = LOOP_NGRAM_WORDS) -> int:
    words = _normalized(text).split()
    if len(words) < size:
        return 0
    counts = Counter(tuple(words[index:index + size]) for index in range(len(words) - size + 1))
    return max(counts.values())


def check_answer(*, question: str, answer: str, kind: str, expect_contains: str | None = None) -> Flags:
    """Deterministic quality flags of one answer (see the module docstring)."""

    text = _plain(answer)
    body = _body(text)
    flags = Flags()
    flags.loop = _max_ngram_repeats(body) >= LOOP_MIN_REPEATS
    if kind in _DETAIL_KINDS:
        flags.early_stop = len(body) < EARLY_STOP_CHARS or bool(_LEAD_IN_END.search(body))
    flags.echo = bool(body) and SequenceMatcher(None, _normalized(body), _normalized(question)).ratio() >= ECHO_RATIO
    flags.footer_dup = len(_SOURCES_LINE.findall(text)) > 1
    flags.ack = any(body.lower().startswith(word.lower()) for word in _ACKS[:2])
    if kind == "image_ref_no_image":
        flags.image_invented = bool(_IMAGE_FINDINGS.search(body))
    if expect_contains:
        flags.missing = expect_contains.lower() not in text.lower()
    question_arabic = bool(_ARABIC.search(question))
    if body:
        flags.language = (question_arabic and not _ARABIC.search(body)) or (
            not question_arabic and _LATIN.search(question) is not None and not _LATIN.search(body)
        )
    return flags


def load_conversations(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    conversations = data.get("conversations")
    if data.get("version") != 1 or not isinstance(conversations, list):
        raise ValueError("eval questions file is invalid")
    for conversation in conversations:
        if conversation.get("split") not in {"real", "heldout"} or conversation.get("material") not in {"none", "course"}:
            raise ValueError(f"conversation {conversation.get('id')!r} is invalid")
        if not conversation.get("turns"):
            raise ValueError(f"conversation {conversation.get('id')!r} has no turns")
    return conversations


@dataclass
class Row:
    conversation: str
    split: str
    turn: int
    kind: str
    question: str
    request_id: str
    status: str
    seconds: float
    answer: str
    citations: int
    flags: list[str] = field(default_factory=list)
    #: C4: seconds spent waiting for the rate window, kept out of ``server_seconds``.
    rate_wait_seconds: float = 0.0
    #: Ask to final answer, without the pacer's wait.
    server_seconds: float = 0.0
    #: ``server_seconds`` reached ``COLD_WAIT_SECONDS``: a cold-start turn.
    cold_wait: bool = False


class _Pacer:
    """Keep the asks under the student limit: at most ``limit`` per ``window`` seconds.

    ``wait()`` blocks (through the injected ``sleep``) until a new ask fits,
    plus ``margin`` seconds, records the ask, and returns the seconds waited.
    """

    def __init__(self, *, limit: int, window_seconds: float, margin_seconds: float,
                 clock=time.monotonic, sleep=time.sleep) -> None:
        if limit < 1 or window_seconds <= 0 or margin_seconds < 0:
            raise ValueError("pacer limit, window and margin are invalid")
        self._limit, self._window, self._margin = limit, window_seconds, margin_seconds
        self._clock, self._sleep = clock, sleep
        self._sent: list[float] = []

    def wait(self) -> float:
        started = self._clock()
        now = started
        self._sent = [moment for moment in self._sent if now - moment < self._window]
        if len(self._sent) >= self._limit:
            until = self._sent[len(self._sent) - self._limit] + self._window + self._margin
            if until > now:
                self._sleep(until - now)
                now = self._clock()
            self._sent = [moment for moment in self._sent if now - moment < self._window]
        self._sent.append(now)
        return round(max(now - started, 0.0), 3)


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile; 0.0 for no values."""

    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered), max(1, math.ceil(fraction * len(ordered)))) - 1]


def _ask_waiting_out_the_limit(mobile: Mobile, body: dict[str, Any]) -> tuple[Any, str]:
    """Ask; on 429 wait ``Retry-After`` and resend the very same request (same ``request_id``)."""

    deadline = time.monotonic() + RATE_LIMIT_MAX_WAIT_SECONDS
    while True:
        first, request_id = mobile.ask(body)
        if first.status_code != 429 or time.monotonic() >= deadline:
            return first, request_id
        retry = first.headers.get("Retry-After", "30")
        time.sleep(min(max(int(retry) if retry.isdigit() else 30, 1), 300) + 1)


def run(mobile: Mobile, conversations: list[dict[str, Any]], *, course: str, isolate: bool,
        only: set[str] | None = None, done: dict[tuple[str, int], "Row"] | None = None,
        pacer: "_Pacer | None" = None) -> list[Row]:
    rows: list[Row] = []
    for conversation in conversations:
        if only and conversation["split"] not in only:
            continue
        conversation_id = str(uuid.uuid4()) if isolate else None
        for index, turn in enumerate(conversation["turns"], start=1):
            previous = (done or {}).get((conversation["id"], index))
            if previous is not None:
                # ``--resume``: an answered turn is kept, never asked (paid) again.
                rows.append(previous)
                continue
            body: dict[str, Any] = {"course": course, "question": turn["q"]}
            if conversation["material"] == "none":
                body["material"] = "none"
            if conversation_id:
                body["conversation_id"] = conversation_id
            rate_wait = pacer.wait() if pacer is not None else 0.0
            started = time.monotonic()
            first, request_id = _ask_waiting_out_the_limit(mobile, body)
            data = mobile.final(request_id, first) if first.status_code == 200 else {"status": f"http_{first.status_code}"}
            answer = str(data.get("answer") or "")
            flags = check_answer(question=turn["q"], answer=answer, kind=turn["kind"],
                                 expect_contains=turn.get("expect_contains"))
            server_seconds = round(time.monotonic() - started, 1)
            row = Row(conversation["id"], conversation["split"], index, turn["kind"], turn["q"], request_id,
                      str(data.get("status")), round(server_seconds + rate_wait, 1), answer,
                      len(data.get("citations") or []), flags.names(),
                      rate_wait_seconds=rate_wait, server_seconds=server_seconds,
                      cold_wait=server_seconds >= COLD_WAIT_SECONDS)
            rows.append(row)
            print(f"{row.split:7} {row.conversation:22} #{index} {row.kind:18} {row.status:20} "
                  f"{','.join(row.flags) or 'ok'} server={row.server_seconds}s wait={row.rate_wait_seconds}s"
                  f"{' COLD' if row.cold_wait else ''}", flush=True)
    return rows


def summary(rows: list[Row]) -> str:
    lines = ["| split | answers | " + " | ".join(Flags.__dataclass_fields__) + " | clean |",
             "|---" * (len(Flags.__dataclass_fields__) + 3) + "|"]
    for split in ("real", "heldout"):
        part = [row for row in rows if row.split == split]
        if not part:
            continue
        counts = Counter(flag for row in part for flag in row.flags)
        clean = sum(not row.flags and row.status == "answered" for row in part)
        lines.append(f"| {split} | {len(part)} | " + " | ".join(str(counts.get(name, 0)) for name in Flags.__dataclass_fields__)
                     + f" | {clean} |")
    server = [row.server_seconds for row in rows if row.server_seconds]
    warm = [row.server_seconds for row in rows if row.server_seconds and not row.cold_wait]
    lines.append("")
    lines.append(
        f"server_seconds p50={percentile(server, 0.5):.1f} p95={percentile(server, 0.95):.1f} "
        f"(warm only: p50={percentile(warm, 0.5):.1f} p95={percentile(warm, 0.95):.1f}); "
        f"cold_wait={sum(row.cold_wait for row in rows)}; "
        f"rate_wait_total={sum(row.rate_wait_seconds for row in rows):.0f}s"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site", required=True, help="the Frappe site origin")
    parser.add_argument("--api", required=True, help="the assistant API base (production: <site>/assistant-api)")
    parser.add_argument("--credentials", type=Path, required=True, help="0600 file with the test student's email:password")
    parser.add_argument("--course", required=True, help="the LMS course the test student is enrolled in")
    parser.add_argument("--questions", type=Path, default=Path(__file__).with_name("eval_questions.json"))
    parser.add_argument("--out", type=Path, required=True, help="JSON lines output, one row per answer")
    parser.add_argument("--split", choices=("real", "heldout"), action="append", help="only these splits")
    parser.add_argument("--isolate", action="store_true", help="one conversation_id per conversation (needs plan W6)")
    parser.add_argument("--resume", type=Path, help="an earlier --out file: its answered turns are kept, not asked again")
    parser.add_argument("--rate-limit", type=int, default=DEFAULT_RATE_LIMIT, help="questions allowed per window")
    parser.add_argument("--rate-window", type=float, default=DEFAULT_RATE_WINDOW_SECONDS, help="window seconds")
    parser.add_argument("--pace-margin", type=float, default=DEFAULT_PACE_MARGIN_SECONDS, help="extra seconds per wait")
    args = parser.parse_args(argv)
    pacer = _Pacer(limit=args.rate_limit, window_seconds=args.rate_window, margin_seconds=args.pace_margin)
    conversations = load_conversations(args.questions)
    user, password = _credentials(args.credentials)
    session = student_session(_origin(args.site, "--site"), user, password)
    mobile = Mobile(_origin(args.api, "--api"), mobile_token(session, _origin(args.site, "--site")))
    if _data(mobile.get("/v1/assistant/status")).get("assistant_grounded") is not True:
        print("the assistant is not available", file=sys.stderr)
        return 2
    done: dict[tuple[str, int], Row] = {}
    if args.resume is not None:
        for line in args.resume.read_text(encoding="utf-8").splitlines():
            row = Row(**json.loads(line))
            if not row.status.startswith("http_"):
                done[(row.conversation, row.turn)] = row
    rows = run(mobile, conversations, course=args.course, isolate=args.isolate,
               only=set(args.split) if args.split else None, done=done, pacer=pacer)
    args.out.write_text("".join(json.dumps(asdict(row), ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    print(summary(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
