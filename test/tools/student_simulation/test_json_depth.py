import pytest

from tools.student_simulation.json_depth import require_json_depth
from tools.student_simulation.questions import QuestionFileError, parse_strict_document


def test_depth_boundary_counts_containers_not_strings_or_width():
    require_json_depth({"a": [{"b": "[" * 5000}], "wide": [0] * 10000}, 3)
    with pytest.raises(ValueError, match="nesting"):
        require_json_depth({"a": [{"b": []}]}, 3)
    require_json_depth("[" * 10000, 1)


def test_parser_refuses_over_limit_without_leaking_input(monkeypatch):
    monkeypatch.setattr("tools.student_simulation.questions.sys.getrecursionlimit", lambda: 3)
    assert parse_strict_document(b'{"a":[{}]}', ".json", max_bytes=100) == {"a": [{}]}
    with pytest.raises(QuestionFileError) as caught:
        parse_strict_document(b'{"secret":[{"a":[]}]}', ".json", max_bytes=100)
    assert caught.value.reasons == ("question_file: unparseable",)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize(("suffix", "parser"), [(".json", "json.loads"), (".yaml", "yaml.load")])
def test_parser_recursion_error_is_sanitized(monkeypatch, suffix, parser):
    def fail(*args, **kwargs):
        raise RecursionError("secret")

    monkeypatch.setattr(f"tools.student_simulation.questions.{parser}", fail)
    with pytest.raises(QuestionFileError) as caught:
        parse_strict_document(b"[]", suffix, max_bytes=100)
    assert caught.value.reasons == ("question_file: unparseable",)
    assert "secret" not in str(caught.value)
