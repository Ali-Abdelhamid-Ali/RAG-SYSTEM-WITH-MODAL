"""Phase 2 of the 2026-11-19 evening plan: the per-file cap and the chunk-shape filter."""
from __future__ import annotations

import pytest

from scr.stores.library.source_filters import SourceFilterSettings, cap_per_resource, classify_chunk_text

ON = SourceFilterSettings(classify_chunks=True)


def _cap(items, cap, floor=0.1):
    return cap_per_resource(items, resource_of=lambda x: x[0], relevance_of=lambda x: x[1],
                            max_per_resource=cap, min_relevance=floor)


def test_one_file_takes_at_most_its_cap_while_others_above_the_floor_wait() -> None:
    items = [("a", .9), ("a", .8), ("a", .7), ("b", .5), ("a", .3), ("c", .05)]
    assert _cap(items, 2) == (("a", .9), ("a", .8), ("b", .5), ("a", .7), ("a", .3), ("c", .05))


def test_a_one_file_selection_keeps_every_hit_in_order_and_off_changes_nothing() -> None:
    one_file = [("a", .9), ("a", .8), ("a", .7), ("a", .2)]
    assert _cap(one_file, 2) == tuple(one_file)
    mixed = [("a", .9), ("a", .8), ("b", .5)]
    assert _cap(mixed, None) == tuple(mixed)


def test_a_deferred_hit_never_passes_a_hit_below_the_floor_order() -> None:
    # The hit under the floor stays last: the cap never lifts anything above the floor line.
    items = [("a", .9), ("a", .8), ("b", .05)]
    assert _cap(items, 1) == (("a", .9), ("a", .8), ("b", .05))


def test_a_reference_list_is_classified_by_layout_and_body_text_is_not() -> None:
    refs = ("[1] Smith J, Doe A. Myopia progression. Ophthalmology. 2019;126(3):1-9.\n"
            "[2] Lee K. (2018) Axial length. J Optom.\n"
            "Brown, T., Green, P. Visual acuity. doi:10.1016/j.visres.2017.01.002")
    body = ("Myopia is a refractive error.\nLight focuses in front of the retina (Smith 2019).\n"
            "It usually starts between ages 6 and 14.")
    arabic = "قصر النظر خطأ انكساري.\nيتجمع الضوء أمام الشبكية.\nيبدأ عادة بين 6 و14 سنة."
    assert classify_chunk_text(refs, source_component=None, settings=ON) == "references"
    assert classify_chunk_text(body, source_component=None, settings=ON) is None
    assert classify_chunk_text(arabic, source_component=None, settings=ON) is None


def test_a_title_only_lms_note_is_classified_and_a_short_slide_is_not() -> None:
    titles = ("Lesson 3: Myopia", "Refraction")
    assert classify_chunk_text("Lesson 3: Myopia", source_component="notes", settings=ON, titles=titles) == "title_only"
    assert classify_chunk_text("Lesson 3: Myopia", source_component="slides", settings=ON, titles=titles) is None
    # A short note that says something of its own (the canary code) is content, not a title.
    code = "ASSISTANT-CANARY-ed49c1"
    assert classify_chunk_text(code, source_component="notes", settings=ON,
                               titles=("1816 Assistant Canary Lesson", "Assistant Canary")) is None
    assert classify_chunk_text("Lesson 3: Myopia", source_component="notes", settings=ON) is None  # no titles known
    long_note = "Myopia " + "is a common refractive error " * 3
    assert classify_chunk_text(long_note, source_component="notes", settings=ON) is None


def test_the_classifier_is_off_by_default_and_the_settings_are_strict() -> None:
    assert classify_chunk_text("Lesson 3", source_component="notes", settings=SourceFilterSettings(),
                               titles=("Lesson 3",)) is None
    assert SourceFilterSettings.from_environment({}) == SourceFilterSettings()
    assert SourceFilterSettings.from_environment({"RAVEN_LIBRARY_MAX_SOURCES_PER_RESOURCE": "off"}).max_per_resource is None
    parsed = SourceFilterSettings.from_environment({"RAVEN_LIBRARY_MAX_SOURCES_PER_RESOURCE": "3",
                                                    "RAVEN_LIBRARY_CHUNK_KIND_CLASSIFIER": "on"})
    assert parsed.max_per_resource == 3 and parsed.classify_chunks
    assert SourceFilterSettings().evidence() == {}
    for bad in ({"RAVEN_LIBRARY_MAX_SOURCES_PER_RESOURCE": "3.0"}, {"RAVEN_LIBRARY_MAX_SOURCES_PER_RESOURCE": "21"},
                {"RAVEN_LIBRARY_CHUNK_KIND_CLASSIFIER": "yes"}, {"RAVEN_LIBRARY_REFERENCE_MIN_SHARE": "2"}):
        with pytest.raises(ValueError):
            SourceFilterSettings.from_environment(bad)
