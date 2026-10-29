"""The synthetic model must ground its prose in the exact selected prompt excerpt."""
import json

from ._fakes import ChatScript, FakeGateway


def _gateway():
    gateway = object.__new__(FakeGateway)
    gateway.script = ChatScript()
    return gateway


def _payload():
    return {"response_format": {"type": "json_object"}, "messages": [{"role": "user", "content":
        '<source_data_json>\n[S1] book one\n"The verified label is ALPHA."\n</source_data_json>\n'
        '<source_data_json>\n[S2] book two\n"The verified label is BRAVO."\n</source_data_json>\n'
        'CURRENT QUESTION (answer only this request):\nIs the invented label OMEGA-999?'}]}


def test_grounded_fake_uses_selected_excerpt_not_question_literals():
    gateway = _gateway()
    gateway.script.cite = "last"
    result = json.loads(gateway._answer_text(_payload()))
    assert result == {"kind": "answer", "text": "The verified label is BRAVO. [S2]", "citations": ["S2"]}
    assert "OMEGA" not in result["text"] and "ALPHA" not in result["text"]


def test_grounded_fake_retains_explicit_unsent_citation_failure():
    gateway = _gateway()
    gateway.script.mode = "cite_unsent"
    assert json.loads(gateway._answer_text(_payload()))["citations"] == ["S99"]
