"""``python -m tools.answer_evaluation.prompt_preview`` -- render answer prompts offline (M13 F2).

Builds the source-grounded prompt only -- the system and user messages of
``build_source_grounded_prompt``, without the worker's additional system
instructions (the structured-answer contract and the verified-image
instruction of ``_native_library_additional_instruction``), memory, prior
messages or image tokens -- for each question of a
``citation-prompt-fixture/1`` file (default:
``tools/answer_evaluation/sets/citation-prompt-fixture.json``, synthetic LMS
fixture content arranged as the top-3 sources T17 retrieved) and prints, per
question, how big it is and whether every sent label is visible to the model
as a ``[S#]`` line.  It calls ``build_source_grounded_prompt`` itself, so what
it prints is the current prompt contract, not a copy of it.  No model, network,
database, environment file or subprocess is used; it costs nothing.

Columns: ``system_bytes``/``user_bytes`` are UTF-8 bytes of the two messages;
``envelope`` is ``prompt_envelope_tokens`` of those two messages under the
conservative UTF-8 counter (an upper bound on their real MedMo token count,
not on the whole request); ``headroom`` is what is left of
``--max-total-tokens`` after that envelope and ``--max-answer-tokens``.  It is
therefore an upper bound on the real headroom: the worker's additional system
instructions, memory, prior messages and any image take more, so a positive
figure here does not prove a question fits in production;
``visible_labels`` lists the labels that open a line of the user message.

``--show ID`` also prints that question's rendered messages (fixture text only).
``--image`` renders the verified-image wording of the source prompt only: neither
``_NATIVE_IMAGE_INSTRUCTION`` nor the image's tokens are reserved here
(``test_retrieval_context.py`` covers the image reserve).

The paid comparison (v6 against v7 on MedMo) is not run from here: it needs a
stack built from each revision and an approved GPU run of the evaluation shard
``tools/answer_evaluation/sets/citation-v7.seed.yaml`` (see that file's header
for the exact commands).

The prompt is never trimmed (owner, 2026-11-02): every fixture source is sent
whole.  A negative ``headroom`` is a byte-bound estimate only and does not stop
rendering; only an invalid input raises.

Exit codes: 0 every prompt rendered; 1 a question was refused
(``LibraryConflict``); 2 the fixture file was refused.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Sequence, TextIO
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from scr.prompt_budget import (
    CONSERVATIVE_TOKEN_COUNTER,
    MAX_ANSWER_TOKENS,
    SERVING_CONTEXT_TOKENS,
    TEMPLATE_OVERHEAD_TOKENS,
    prompt_envelope_tokens,
)
from scr.stores.library.contracts import LibraryConflict
from scr.stores.library.retrieval_context import (
    LibrarySelection,
    LibrarySource,
    RetrievalDecision,
    build_source_grounded_prompt,
    source_grounded_prompt_contract_evidence,
)

SCHEMA_ID = "citation-prompt-fixture/1"
DEFAULT_FIXTURE = Path(__file__).resolve().parent / "sets" / "citation-prompt-fixture.json"
MAX_FIXTURE_BYTES = 256 * 1024
#: The serving window and answer cap the API runs with (``scr.prompt_budget``).
DEFAULT_MAX_TOTAL_TOKENS = SERVING_CONTEXT_TOKENS
DEFAULT_MAX_ANSWER_TOKENS = MAX_ANSWER_TOKENS
EXIT_OK = 0
EXIT_DOES_NOT_FIT = 1
EXIT_REFUSED = 2
_VISIBLE_LABEL = re.compile(r"^\[(S[1-9][0-9]*)\]", re.MULTILINE)


class FixtureRefused(ValueError):
    """The fixture file is refused; the message names a reason code, never a value."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class FixtureSource(_Strict):
    book: str | None = Field(default=None, min_length=1, max_length=512)
    file: str | None = Field(default=None, min_length=1, max_length=512)
    lesson: str | None = Field(default=None, min_length=1, max_length=512)
    component: Literal["notes", "slides", "document", "video_transcript"] | None = None
    #: 1-based, as the student reads them; the payload stores them 0-based.
    pages: list[int] = Field(default_factory=list, max_length=16)
    text: str = Field(min_length=1, max_length=20_000)


class FixtureQuestion(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,40}$")
    language: Literal["ar", "en"]
    expect: Literal["cite", "outside"]
    text: str = Field(min_length=1, max_length=2_000)
    sources: list[FixtureSource] = Field(min_length=1, max_length=20)


class PromptFixture(_Strict):
    schema_id: Literal["citation-prompt-fixture/1"] = Field(alias="schema")
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    basis: str = Field(min_length=1, max_length=2_000)
    questions: list[FixtureQuestion] = Field(min_length=1, max_length=50)


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _value in pairs]
    if len(set(keys)) != len(keys):
        raise FixtureRefused("duplicate_key")
    return dict(pairs)


def load_fixture(path: Path) -> PromptFixture:
    """Load a fixture strictly: a symlink, an oversized file, an unknown key or a duplicate id is refused."""

    if path.is_symlink() or not path.is_file():
        raise FixtureRefused("fixture_not_a_regular_file")
    raw = path.read_bytes()
    if len(raw) > MAX_FIXTURE_BYTES:
        raise FixtureRefused("fixture_too_large")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
        fixture = PromptFixture.model_validate(document)
    except FixtureRefused:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise FixtureRefused("fixture_not_json") from None
    except ValidationError as error:
        codes = sorted({".".join(str(part) for part in item["loc"]) + ":" + item["type"] for item in error.errors()})
        raise FixtureRefused("fixture_invalid " + ",".join(codes)) from None
    identifiers = [question.id for question in fixture.questions]
    if len(set(identifiers)) != len(identifiers):
        raise FixtureRefused("duplicate_question_id")
    return fixture


def fixture_decision(question: FixtureQuestion, *, fixture_id: str) -> RetrievalDecision:
    """The retrieval decision the worker would hold for ``question``: its sources, in order."""

    course_ref = "course/" + fixture_id
    sources = []
    for index, item in enumerate(question.sources):
        identity = uuid5(NAMESPACE_URL, f"{fixture_id}/{question.id}/{index}")
        pages = tuple(page - 1 for page in item.pages)
        sources.append(LibrarySource(
            label=f"S{index + 1}", resource_id=identity, version_id=identity, course_ref=course_ref,
            chapter_ref="chapter/fixture", scope="public", owner_user_id=None, point_id=identity,
            collection_name="university_materials_hybrid_v1", chunk_index=0,
            page=pages[0] if len(pages) == 1 else None, pages=pages, score=None, text=item.text,
            source_name=item.file, resource_title=item.book, lesson_title=item.lesson, component=item.component,
        ))
    return RetrievalDecision(
        selection=LibrarySelection(course_ref, frozenset({"chapter/fixture"})),
        sources=tuple(sources), threshold_status="fixture", no_context=False,
    )


@dataclass(frozen=True, slots=True)
class RenderedQuestion:
    id: str
    language: str
    expect: str
    sent: int
    offered: int
    system_bytes: int
    user_bytes: int
    envelope_tokens: int
    headroom: int
    visible_labels: tuple[str, ...]
    messages: tuple[tuple[str, str], ...]

    @property
    def every_label_visible(self) -> bool:
        return self.visible_labels == tuple(f"S{index}" for index in range(1, self.sent + 1))


def render_question(
    question: FixtureQuestion, *, fixture_id: str, max_total_tokens: int, max_answer_tokens: int, has_image: bool,
) -> RenderedQuestion:
    prompt = build_source_grounded_prompt(
        question=question.text, decision=fixture_decision(question, fixture_id=fixture_id),
        max_answer_tokens=max_answer_tokens, serving_context_tokens=max_total_tokens, has_image=has_image,
    )
    system = prompt.messages[0][1]
    user = prompt.messages[-1][1]
    envelope = prompt_envelope_tokens(prompt.messages, CONSERVATIVE_TOKEN_COUNTER, TEMPLATE_OVERHEAD_TOKENS)
    return RenderedQuestion(
        id=question.id, language=question.language, expect=question.expect,
        sent=len(prompt.sources), offered=len(question.sources),
        system_bytes=len(system.encode("utf-8")), user_bytes=len(user.encode("utf-8")),
        envelope_tokens=envelope, headroom=max_total_tokens - max_answer_tokens - envelope,
        visible_labels=tuple(_VISIBLE_LABEL.findall(user)), messages=prompt.messages,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.answer_evaluation.prompt_preview", description=__doc__.split("\n\n")[0],
    )
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--max-total-tokens", type=int, default=DEFAULT_MAX_TOTAL_TOKENS)
    parser.add_argument("--max-answer-tokens", type=int, default=DEFAULT_MAX_ANSWER_TOKENS)
    parser.add_argument(
        "--image", action="store_true",
        help="render the RC2 educational-image source prompt (worker schema/header and image tokens are excluded)",
    )
    parser.add_argument("--show", metavar="ID", default=None, help="also print this question's rendered messages")
    return parser


def run(argv: Sequence[str] | None, out: TextIO) -> int:
    args = build_parser().parse_args(argv)
    try:
        fixture = load_fixture(args.fixture)
    except (FixtureRefused, OSError) as error:
        print(f"REFUSED {error if isinstance(error, FixtureRefused) else 'fixture_unreadable'}", file=out)
        return EXIT_REFUSED
    evidence = source_grounded_prompt_contract_evidence()
    version = "raven-native-image-interpretation-mixed-v3" if args.image else evidence['prompt_version']
    profile = "rc2-image-interpretation-source-v3" if args.image else "source-v9"
    print(f"prompt_version={version} contract_sha256={evidence['prompt_contract_sha256']} preview_profile={profile}", file=out)
    print(f"fixture={fixture.id} questions={len(fixture.questions)} max_total_tokens={args.max_total_tokens}"
          f" max_answer_tokens={args.max_answer_tokens} image={str(args.image).lower()}"
          " scope=source_prompt_only headroom=upper_bound", file=out)
    status = EXIT_OK
    shown = None
    for question in fixture.questions:
        try:
            rendered = render_question(
                question, fixture_id=fixture.id, max_total_tokens=args.max_total_tokens,
                max_answer_tokens=args.max_answer_tokens, has_image=args.image,
            )
        except LibraryConflict as error:
            print(f"{question.id} {question.language} DOES_NOT_FIT {error}", file=out)
            status = EXIT_DOES_NOT_FIT
            continue
        print(
            f"{rendered.id} {rendered.language} expect={rendered.expect} sources={rendered.sent}/{rendered.offered}"
            f" system_bytes={rendered.system_bytes} user_bytes={rendered.user_bytes}"
            f" envelope={rendered.envelope_tokens} headroom={rendered.headroom}"
            f" visible_labels={','.join(rendered.visible_labels) or '-'}"
            f" all_visible={str(rendered.every_label_visible).lower()}",
            file=out,
        )
        if args.show == rendered.id:
            shown = rendered
    if shown is not None:
        for role, content in shown.messages:
            print(f"----- {role} -----", file=out)
            print(content, file=out)
    return status


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv, sys.stdout)


if __name__ == "__main__":  # pragma: no cover - exercised through ``main``
    raise SystemExit(main())
