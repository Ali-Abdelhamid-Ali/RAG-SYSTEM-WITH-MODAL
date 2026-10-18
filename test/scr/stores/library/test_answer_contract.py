from __future__ import annotations

import json

import pytest

from scr.stores.library.answer_contract import (
    AnswerContractError,
    StructuredAnswerTextStreamDecoder,
    parse_structured_answer,
    structured_answer_json_schema,
)


def test_parse_structured_answer_accepts_only_sent_citations() -> None:
    result = parse_structured_answer(
        '{"kind":"answer","text":"The retina detects light.","citations":["S2","S1"]}',
        sent_source_labels=("S1", "S2"),
    )

    assert result.kind == "answer"
    assert result.text == "The retina detects light."
    assert result.citation_labels == ("S2", "S1")


@pytest.mark.parametrize(
    ("kind", "text"),
    (
        ("clarification", "Which structure do you mean?"),
        ("insufficient_sources", "The selected sources do not establish this."),
    ),
)
def test_parse_structured_answer_accepts_non_answer_terminal_outcomes(kind: str, text: str) -> None:
    result = parse_structured_answer(
        json.dumps({"kind": kind, "text": text, "citations": []}),
        sent_source_labels=("S1",),
    )

    assert result.kind == kind
    assert result.text == text
    assert result.citation_labels == ()


def test_visual_observation_requires_caller_verified_visual_only_permission() -> None:
    raw = json.dumps({
        "kind": "visual_observation",
        "text": "A circular optic-disc illustration is visible.",
        "citations": [],
    })

    with pytest.raises(AnswerContractError, match="kind is invalid"):
        parse_structured_answer(raw, sent_source_labels=())

    result = parse_structured_answer(
        raw,
        sent_source_labels=(),
        allow_visual_observation=True,
    )
    assert result.kind == "visual_observation"
    assert result.citation_labels == ()


def test_visual_observation_never_permits_textual_citations() -> None:
    with pytest.raises(AnswerContractError, match="non-answer outcome cannot cite"):
        parse_structured_answer(
            json.dumps({"kind": "visual_observation", "text": "A diagram is visible.", "citations": ["S1"]}),
            sent_source_labels=("S1",),
            allow_visual_observation=True,
        )


@pytest.mark.parametrize(
    "raw",
    (
        "",
        "not json",
        "[]",
        '{"kind":"answer","text":"x","citations":["S1"]} trailing',
        '{"kind":"answer","text":"x","citations":["S1"],"finish_reason":"stop"}',
        '{"kind":"answer","text":"","citations":["S1"]}',
        '{"kind":"answer","text":"x","citations":[]}',
        '{"kind":"clarification","text":"Which one?","citations":["S1"]}',
        '{"kind":"answer","text":"x","citations":["S1","S1"]}',
        '{"kind":"answer","kind":"clarification","text":"x","citations":[]}',
    ),
)
def test_parse_structured_answer_rejects_empty_incomplete_or_service_owned_output(raw: str) -> None:
    with pytest.raises(AnswerContractError):
        parse_structured_answer(raw, sent_source_labels=("S1",))


def test_parse_structured_answer_rejects_unknown_or_invalid_sent_labels() -> None:
    with pytest.raises(AnswerContractError, match="was not sent"):
        parse_structured_answer(
            '{"kind":"answer","text":"x","citations":["S2"]}', sent_source_labels=("S1",)
        )
    with pytest.raises(AnswerContractError, match="sent source labels"):
        parse_structured_answer(
            '{"kind":"answer","text":"x","citations":["S1"]}', sent_source_labels=("S1", "S1")
        )


def test_generated_schema_has_only_provider_generated_fields() -> None:
    schema = structured_answer_json_schema()
    encoded = json.dumps(schema, sort_keys=True)

    assert schema["required"] == ["kind", "text", "citations"]
    assert schema["additionalProperties"] is False
    for service_field in ("finish_reason", "tokens", "timing", "model", "run_id", "retrieval", "source_text"):
        assert service_field not in encoded
    assert "visual_observation" not in schema["properties"]["kind"]["enum"]


def test_visual_only_schema_is_a_separate_opt_in_contract() -> None:
    schema = structured_answer_json_schema(allow_visual_observation=True)

    assert "visual_observation" in schema["properties"]["kind"]["enum"]


def test_stream_decoder_emits_only_decoded_text_across_json_and_unicode_boundaries() -> None:
    decoder = StructuredAnswerTextStreamDecoder()
    chunks = (
        '{"kind":"answer","text":"Ret',
        'ina \\u063',
        '9\\u0631\\u0628\\u064a ',
        '\\uD83D',
        '\\uDE00",',
        '"citations":["S1"]}',
    )

    emitted = "".join(part for chunk in chunks for part in decoder.feed(chunk))
    decoder.finish()

    assert emitted == "Retina عربي 😀"
    assert "S1" not in emitted and "kind" not in emitted and "{" not in emitted


def test_stream_decoder_matches_terminal_text_for_every_chunk_boundary_and_nested_text_injection() -> None:
    raw = (
        '{"kind":"answer","text":"  escaped \\u0639\\u0631\\u0628\\u064a \\uD83D\\uDE00 \\\"quote\\\"  ",'
        '"citations":["S1"]}'
    )
    expected = parse_structured_answer(raw, sent_source_labels=("S1",)).text

    for boundary in range(1, len(raw)):
        decoder = StructuredAnswerTextStreamDecoder()
        emitted = "".join((*decoder.feed(raw[:boundary]), *decoder.feed(raw[boundary:])))
        decoder.finish()
        assert emitted == expected

    # The stream decoder never treats a nested key as the root response text.
    injected = '{"kind":"answer","metadata":{"text":"never-visible"},' + raw[1:]
    decoder = StructuredAnswerTextStreamDecoder()
    assert "never-visible" not in "".join(decoder.feed(injected))
    with pytest.raises(AnswerContractError):
        parse_structured_answer(injected, sent_source_labels=("S1",))


def test_stream_decoder_rejects_an_incomplete_text_after_every_possible_cut() -> None:
    raw = '{"kind":"answer","text":"  escaped \\u0639\\u0631\\u0628\\u064a \\uD83D\\uDE00 ","citations":["S1"]}'
    for boundary in range(1, len(raw)):
        decoder = StructuredAnswerTextStreamDecoder()
        decoder.feed(raw[:boundary])
        with pytest.raises(AnswerContractError):
            parse_structured_answer(raw[:boundary], sent_source_labels=("S1",))


@pytest.mark.parametrize(
    "chunks",
    (
        ('{"kind":"answer","text":"partial',),
        ('{"kind":"answer","text":"bad\\u12x',),
        ('["text"]',),
        ('{"kind":"answer","text":"x"} trailing',),
    ),
)
def test_stream_decoder_rejects_malformed_or_truncated_json_without_raw_output(chunks: tuple[str, ...]) -> None:
    decoder = StructuredAnswerTextStreamDecoder()
    with pytest.raises(AnswerContractError):
        for chunk in chunks:
            decoder.feed(chunk)
        decoder.finish()


@pytest.mark.parametrize('kind', [[], {}, 1, None])
def test_structured_kind_wrong_type_is_contract_failure(kind):
    with pytest.raises(AnswerContractError):
        parse_structured_answer(json.dumps({'kind': kind, 'text': 'x', 'citations': ['S1']}), sent_source_labels=('S1',))


@pytest.mark.parametrize('text', ['\ud800', '\udfff'])
def test_lone_surrogate_is_contract_failure_in_terminal_and_stream(text):
    raw = json.dumps({'kind': 'answer', 'text': text, 'citations': ['S1']})
    with pytest.raises(AnswerContractError):
        parse_structured_answer(raw, sent_source_labels=('S1',))
    decoder = StructuredAnswerTextStreamDecoder()
    with pytest.raises(AnswerContractError):
        decoder.feed('{"text":"' + text)


@pytest.mark.parametrize('kind,text,declared', [
    ('answer', 'A claim [S9].', ['S1']),
    ('answer', 'A claim [S2].', ['S1']),
    ('clarification', 'Which source [S1]?', []),
    ('answer', 'A claim [S0].', ['S1']),
    ('answer', 'A claim [S01].', ['S1']),
])
def test_inline_source_markers_must_be_valid_declared_sent_labels(kind, text, declared):
    with pytest.raises(AnswerContractError):
        parse_structured_answer(json.dumps({'kind': kind, 'text': text, 'citations': declared}), sent_source_labels=('S1','S2'))


def test_literal_brackets_and_declared_inline_citations_remain_exact():
    text = 'Range [8–12], [see notes], [Source], [s1], and source [S1].'
    assert parse_structured_answer(json.dumps({'kind': 'answer', 'text': text, 'citations':['S1']}), sent_source_labels=('S1',)).text == text


@pytest.mark.parametrize('text,declared', [
    # A grouped marker naming a label that was never sent.
    ('A claim [S1, S7].', ['S1']),
    ('A claim [S1, S9].', ['S1']),
    # A grouped marker naming a sent label that was not declared.
    ('A claim [S1, S2].', ['S1']),
    ('A claim [S1-S3].', ['S1']),
    ('A claim [S1-S2].', ['S1']),
    ('A claim [ S2 ].', ['S1']),
    # A reversed range, a zero or leading-zero label, and an overwide range.
    ('A claim [S3-S1].', ['S1', 'S2', 'S3']),
    ('A claim [S0, S1].', ['S1']),
    ('A claim [S01, S1].', ['S1']),
    ('A claim [S1-S21].', ['S1']),
])
def test_grouped_inline_markers_must_name_only_declared_sent_labels(text, declared):
    with pytest.raises(AnswerContractError, match='inline citation'):
        parse_structured_answer(
            json.dumps({'kind': 'answer', 'text': text, 'citations': declared}),
            sent_source_labels=('S1', 'S2', 'S3'),
        )


def test_a_non_answer_outcome_cannot_mark_a_grouped_citation():
    with pytest.raises(AnswerContractError):
        parse_structured_answer(
            json.dumps({'kind': 'clarification', 'text': 'Which one [S1, S2]?', 'citations': []}),
            sent_source_labels=('S1', 'S2'),
        )


@pytest.mark.parametrize('text,declared,inline', [
    ('Light [S2, S1].', ['S1', 'S2'], ('S2', 'S1')),
    ('Light [S1-S2] and [S2].', ['S1', 'S2'], ('S1', 'S2')),
    ('Light [S2] and [S1، S2].', ['S1', 'S2'], ('S2', 'S1')),
    ('Light [S1].', ['S1', 'S2'], ('S1',)),
    ('Light without markers.', ['S1', 'S2'], ()),
])
def test_declared_grouped_markers_are_accepted_and_read_without_rewriting(text, declared, inline):
    result = parse_structured_answer(
        json.dumps({'kind': 'answer', 'text': text, 'citations': declared}), sent_source_labels=('S1', 'S2'),
    )
    assert result.text == text
    assert result.citation_labels == tuple(declared)
    assert result.inline_citation_labels == inline


def test_display_canonicalization_reuses_validated_structured_range_without_mutating_raw():
    from scr.stores.library.answer_contract import canonicalize_validated_citation_markers
    raw='Evidence [S1-S3] and [ S2، S1 ].'
    assert canonicalize_validated_citation_markers(raw,cited_labels=('S1','S2','S3'))=='Evidence [S1][S2][S3] and [S2][S1].'
    assert raw=='Evidence [S1-S3] and [ S2، S1 ].'
    for text in ('[S1-S999]', '[S1,S999]', '[S3-S1]'):
        with pytest.raises(AnswerContractError):canonicalize_validated_citation_markers(text,cited_labels=('S1','S2','S3'))


def test_image_only_v1_schema_is_singleton_without_any_wire_shape_change():
    image = structured_answer_json_schema(image_only=True)
    base = structured_answer_json_schema()
    assert image['required'] == base['required'] == ['kind','text','citations']
    assert image['properties']['kind']['enum'] == ['insufficient_sources']
    assert image['properties']['citations']['maxItems'] == 0
    assert base['properties']['kind']['enum'] == ['answer','clarification','insufficient_sources']
    assert base['properties']['citations']['maxItems'] == 20
    with pytest.raises(ValueError):
        structured_answer_json_schema(image_only=True,allow_visual_observation=True)


def test_actual_correct_red_circle_but_illegal_answer_kind_stays_terminally_invalid():
    raw = '{"kind":"answer","text":"The visible shape is a circle and the color is red. The material selected is not relevant to the image observations.","citations":[]}'
    for kwargs in ({}, {'image_only':True}):
        with pytest.raises(AnswerContractError):
            parse_structured_answer(raw,sent_source_labels=(),**kwargs)
    # No historical reinterpretation; the raw object has not been repaired.
    assert json.loads(raw)['kind'] == 'answer'
    legal = '{"kind":"insufficient_sources","text":"A red circle is visible; its meaning is uncertain.","citations":[]}'
    parsed = parse_structured_answer(legal,sent_source_labels=(),image_only=True)
    assert parsed.text == json.loads(legal)['text']
    assert parsed.kind == 'insufficient_sources' and parsed.citation_labels == ()
    with pytest.raises(AnswerContractError):
        parse_structured_answer('{"kind":"clarification","text":"Please provide a clearer image.","citations":[]}',
            sent_source_labels=(),image_only=True)

@pytest.mark.parametrize('kind', ['image_interpretation', 'clarification'])
def test_v3_image_outcomes_are_explicit_and_never_reinterpret_historical_contracts(kind):
    raw = json.dumps({'kind':kind, 'text':'A red circular lesion may represent inflammation; the red boundary is visible, but diagnosis is uncertain.' if kind == 'image_interpretation' else 'Please provide a clearer image.', 'citations':[]})
    parsed = parse_structured_answer(raw, sent_source_labels=(), image_only=True, educational_image_v3=True)
    assert parsed.kind == kind and parsed.text == json.loads(raw)['text']
    if kind == 'image_interpretation':
        for flags in ({}, {'image_only':True}, {'allow_visual_observation':True}):
            with pytest.raises(AnswerContractError):
                parse_structured_answer(raw, sent_source_labels=(), **flags)
    with pytest.raises(AnswerContractError):
        parse_structured_answer('{"kind":"answer","text":"A red circle.","citations":[]}',
            sent_source_labels=(), image_only=True, educational_image_v3=True)


@pytest.mark.parametrize('text,citations', [
    ('A red circle [S1].', ['S1']), ('A red circle S1.', []),
    ('Educational interpretation of the image\nRed.\nWhat the selected material supports\nUnsupported.', []),
])
def test_v3_uncited_image_cannot_borrow_material_labels_or_sections(text,citations):
    from scr.stores.library.answer_contract import educational_image_material_section
    with pytest.raises(AnswerContractError):
        result = parse_structured_answer(json.dumps({'kind':'image_interpretation','text':text,'citations':citations}),
            sent_source_labels=('S1',), educational_image_v3=True)
        educational_image_material_section(result, language='en', has_sources=True)


def test_v3_schema_retains_wire_shape_and_old_schema_bytes():
    for only, kinds in [(True,['clarification','image_interpretation']), (False,['answer','clarification','image_interpretation'])]:
        schema = structured_answer_json_schema(image_only=only, educational_image_v3=True)
        assert schema['required'] == ['kind','text','citations']
        assert schema['additionalProperties'] is False
        assert schema['properties']['kind']['enum'] == kinds
        assert schema['properties']['citations']['maxItems'] == (0 if only else 20)
    assert structured_answer_json_schema(image_only=True)['properties']['kind']['enum'] == ['insufficient_sources']
    assert 'image_interpretation' not in structured_answer_json_schema(allow_visual_observation=True)['properties']['kind']['enum']
