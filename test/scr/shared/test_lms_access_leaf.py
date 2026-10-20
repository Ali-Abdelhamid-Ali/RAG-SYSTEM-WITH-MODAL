"""The shared leaf mirrors wire names and stable hashes without runtime imports."""
from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter

from scr.integrations.lms_contract import LmsName
from scr.shared.lms_access import lms_groups_from_sources, native_lms_name
from scr.stores.library.contracts import canonical_lms_course_ref


@pytest.mark.parametrize("value", [
    "native", "a", "Native course / العربية", "course%20name?#", "a b", "a" * 140,
    "ا" * 140, "中" * 140, "a\n", " a", "a ", "\ta", "", "a" * 141,
    None, True, 14, b"name", "a\x00b", "a\x7fb", "a\x9fb", "a\u00adb",
    "a\u200bb", "a\u200fb", "a\u202ab", "a\u202eb", "a\u2060b", "a\u2064b",
    "a\u2066b", "a\u2069b", "a\ufeffb", "\u00a0a", "a\u00a0",
])
def test_leaf_native_name_acceptance_equals_existing_lms_name_contract(value):
    def accepted(operation):
        try:
            operation()
            return True
        except (ValueError, TypeError):
            return False
    assert accepted(lambda: native_lms_name(value)) == accepted(lambda: TypeAdapter(LmsName).validate_python(value, strict=True))


@pytest.mark.parametrize("course", ["Native course", "Native / العربية", "course%20name?#", "中" * 140])
def test_leaf_course_binding_matches_existing_canonical_hash_recipe(course):
    source = SimpleNamespace(scope="public", course_ref=canonical_lms_course_ref(course),
        native_lms_course_id=course, native_lms_lesson_id="native lesson")
    assert lms_groups_from_sources((source,))[0].course == course
    source.course_ref = canonical_lms_course_ref(course + "x")
    with pytest.raises(ValueError, match="provenance conflicts"):
        lms_groups_from_sources((source,))


def test_leaf_primitive_pattern_and_length_are_exactly_the_published_wire_schema():
    import scr.shared.lms_access as leaf
    schema = TypeAdapter(LmsName).json_schema()
    assert leaf._TEXT_PATTERN == schema["pattern"]
    assert leaf._LMS_NAME_LIMIT == schema["maxLength"] == 140
